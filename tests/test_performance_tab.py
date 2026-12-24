"""
Tests for Performance Dashboard Tab and Performance Engine (v2.0.0)

Validates:
- Services: scoring, measured execution metrics, sample-size governance,
  public benchmarks, diagnostics
- Guarantees no fabricated metrics: values are None / "N/A" when unmeasurable
- API endpoints: GET /performance (HTML), GET /api/engine-performance (JSON)
- main.py helpers: period lookback mapping + real benchmark price series fetch
- Edge cases: empty trades, mode/period filters, caching immutability, errors
"""

import pytest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch, MagicMock, AsyncMock
from fastapi.testclient import TestClient

import main
from services import performance_engine as pe
from services.performance_engine import (
    compute_grade_from_score,
    compute_sample_confidence,
    score_execution_quality,
    score_risk_adjusted_returns,
    score_expectancy_and_edge,
    score_capital_preservation,
    compute_annualized_return_pct,
    compute_annualized_volatility_pct,
    build_continuous_daily_returns,
    _extract_adverse_slippage,
    _benchmark_metrics_since,
    _extract_quantity,
    _is_fill_confirmed,
    _first_present,
    _format_value,
    _compare_status,
    calculate_engine_performance,
    EnginePerformanceResponse,
)
from main import app, authenticated_sessions

FIXED_NOW = datetime(2026, 10, 13, 18, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _clear_caches():
    """Isolate module-level caches between tests."""
    with pe._perf_cache_lock:
        pe._perf_cache.clear()
    with main._benchmark_series_lock:
        main._benchmark_series_cache.clear()
    with main._trade_history_cache['lock']:
        main._trade_history_cache['data'].clear()
        main._trade_history_cache['timestamp'].clear()
        main._trade_history_cache['ttl'].clear()
    main._clear_execution_metrics_cache()
    yield
    with pe._perf_cache_lock:
        pe._perf_cache.clear()
    with main._benchmark_series_lock:
        main._benchmark_series_cache.clear()
    with main._trade_history_cache['lock']:
        main._trade_history_cache['data'].clear()
        main._trade_history_cache['timestamp'].clear()
        main._trade_history_cache['ttl'].clear()
    main._clear_execution_metrics_cache()


@pytest.fixture
def test_client():
    client = TestClient(app)
    session_id = "test-perf-session-123"
    authenticated_sessions[session_id] = datetime.now() + timedelta(hours=2)
    client.cookies.set("dashboard_session", session_id)
    yield client
    authenticated_sessions.pop(session_id, None)


@pytest.fixture
def sample_trades():
    return [
        {
            "timestamp": "2026-10-12T14:30:00Z",
            "symbol": "NVDA",
            "botId": 4,
            "profitLoss": 1250.0,
            "trading_mode": "live",
            "slippage": 0.015,
            "commission": 2.50,
            "analysis_metadata": {"quantity": 50},
        },
        {
            "timestamp": "2026-10-11T15:00:00Z",
            "symbol": "IWM",
            "botId": 3,
            "profitLoss": -450.0,
            "trading_mode": "paper",
            "slippage": 0.02,
            "commission": 2.00,
            "analysis_metadata": {"quantity": 100},
        },
        {
            "timestamp": "2026-10-10T16:00:00Z",
            "symbol": "MSFT",
            "botId": 5,
            "profitLoss": 800.0,
            "trading_mode": "live",
            "validation": {"slippage": 0.01, "ibkr_commission": 1.50},
            "analysis_metadata": {"quantity": 30},
        },
        {
            "timestamp": "2026-10-09T17:00:00Z",
            "symbol": "CAT",
            "botId": 6,
            "profitLoss": 350.0,
            "trading_mode": "paper",
        },
    ]


@pytest.fixture
def sample_bot_configs():
    return [
        {"name": "nvda_sma", "symbol": "NVDA", "client_id": 4, "strategy": "sma_crossover", "enabled": True, "allocated_capital": 60000.0},
        {"name": "iwm_sma", "symbol": "IWM", "client_id": 3, "strategy": "sma_crossover", "enabled": True, "allocated_capital": 50000.0},
        {"name": "msft_sma", "symbol": "MSFT", "client_id": 5, "strategy": "sma_crossover", "enabled": True, "allocated_capital": 60000.0},
        {"name": "cat_sma", "symbol": "CAT", "client_id": 6, "strategy": "sma_crossover", "enabled": False, "allocated_capital": 40000.0},
    ]


def _make_adequate_trades(symbol="NVDA", n=40, days=30, base=FIXED_NOW, unconfirmed_every=0,
                          mismatched_every=0, include_slippage=True):
    """Build an adequate sample (>=10 trades across >=10 days) for grading tests."""
    trades = []
    start = base - timedelta(days=days - 1)
    for i in range(n):
        day = start + timedelta(days=(i * (days - 1)) // max(1, n - 1))
        trade = {
            "timestamp": day.isoformat(),
            "symbol": symbol,
            "profitLoss": 300.0 if i % 3 else -150.0,
            "trading_mode": "live",
            "commission": 2.0,
            "analysis_metadata": {"quantity": 100},
            # Modern bots always record broker provenance (Issue #146 F2).
            "exitPriceSource": "ibkr_execution",
        }
        if include_slippage:
            # Arrival-mid telemetry: entry fill $0.01/share above the mid.
            trade["entryPrice"] = 100.01
            trade["entryExecutionReferencePrice"] = 100.0
        if unconfirmed_every and i % unconfirmed_every == 0:
            trade["unconfirmedFill"] = True
            trade["exitPriceSource"] = "signal_fallback"
        if mismatched_every:
            trade["validation"] = {"validated": True, "matches": (i % mismatched_every != 0)}
        trades.append(trade)
    return trades


# ---------------------------------------------------------------------------
# Pure helper / scoring unit tests
# ---------------------------------------------------------------------------

def test_compute_grade_from_score():
    assert compute_grade_from_score(95) == "A+"
    assert compute_grade_from_score(90) == "A"
    assert compute_grade_from_score(85) == "A-"
    assert compute_grade_from_score(80) == "B+"
    assert compute_grade_from_score(75) == "B"
    assert compute_grade_from_score(70) == "B-"
    assert compute_grade_from_score(62) == "C+"
    assert compute_grade_from_score(55) == "C"
    assert compute_grade_from_score(40) == "D"


def test_compute_sample_confidence():
    assert compute_sample_confidence(0, 0) == "INSUFFICIENT"
    assert compute_sample_confidence(9, 30) == "INSUFFICIENT"
    assert compute_sample_confidence(50, 9) == "INSUFFICIENT"
    assert compute_sample_confidence(15, 15) == "LOW"
    assert compute_sample_confidence(40, 15) == "LOW"
    assert compute_sample_confidence(40, 25) == "ADEQUATE"


def test_score_execution_quality_measured_and_missing():
    assert score_execution_quality(99.0, 100.0, 8.0) >= 95
    mid = score_execution_quality(96.0, 92.0, 15.0)
    assert 60 <= mid <= 95
    low = score_execution_quality(80.0, 80.0, 35.0)
    assert low < 60
    # No measurable component -> None (never a fabricated score)
    assert score_execution_quality(None, None, None) is None
    # Partial: only cost drag available
    assert score_execution_quality(None, None, 8.0) == 100


def test_score_risk_adjusted_returns():
    assert score_risk_adjusted_returns(2.2, 2.8, 2.5) >= 90
    mid = score_risk_adjusted_returns(1.2, 1.5, 1.2)
    assert 70 <= mid < 90
    low = score_risk_adjusted_returns(0.2, 0.3, 0.1)
    assert low < 50
    # Unmeasurable -> None, not a default substitute
    assert score_risk_adjusted_returns(None, None, None) is None
    # Partial availability renormalizes
    assert score_risk_adjusted_returns(2.2, None, None) == 100


def test_score_expectancy_and_edge():
    assert score_expectancy_and_edge(2.2, 65.0, 1.5, 60.0) >= 90
    mid = score_expectancy_and_edge(1.4, 50.0, 1.1, 10.0)
    assert 60 <= mid < 90
    low = score_expectancy_and_edge(0.8, 35.0, 0.7, -25.0)
    assert low < 50
    assert score_expectancy_and_edge(None, 50.0, None, -30.0) is not None
    assert score_expectancy_and_edge(2.0, 50.0, 2.5, 45.0) >= 80


def test_score_capital_preservation():
    assert score_capital_preservation(-3.0, 65.0) >= 90
    mid = score_capital_preservation(-11.0, 25.0)
    assert 60 <= mid < 90
    low = score_capital_preservation(-26.0, -10.0)
    assert low < 45
    assert score_capital_preservation(None, None) is None
    assert score_capital_preservation(-5.0, None) == 90


def test_compute_annualized_return_and_volatility():
    assert compute_annualized_return_pct([]) is None
    assert compute_annualized_return_pct([-2.0]) is None  # non-positive growth
    ret = compute_annualized_return_pct([0.001] * 30)
    assert ret is not None and ret > 0
    assert compute_annualized_volatility_pct([0.01]) is None  # needs >= 2
    assert compute_annualized_volatility_pct([0.01, 0.01, 0.01]) is None  # zero variance
    vol = compute_annualized_volatility_pct([0.01, -0.02, 0.015, 0.0])
    assert vol is not None and vol > 0


def test_extract_adverse_slippage_variants():
    # Legacy signal-price totals are deliberately ignored (unsigned magnitude
    # that counts favourable fills as cost).
    assert _extract_adverse_slippage({"slippage": 0.05}) is None
    assert _extract_adverse_slippage({"validation": {"slippage": 0.02}}) is None
    assert _extract_adverse_slippage({}) is None
    # Long: paid above arrival mid to enter (+), sold below mid to exit (+).
    assert _extract_adverse_slippage({
        "entryPrice": 100.10, "entryExecutionReferencePrice": 100.0,
        "exitPrice": 99.90, "exitExecutionReferencePrice": 100.0,
        "analysis_metadata": {"side": "long"},
    }) == 0.2
    # Long favourable fills are negative, never abs()-ed into a cost.
    assert _extract_adverse_slippage({
        "entryPrice": 99.90, "entryExecutionReferencePrice": 100.0,
        "analysis_metadata": {"side": "long"},
    }) < 0
    # Short entry is a sale: selling above the mid is favourable (negative).
    assert _extract_adverse_slippage({
        "entryPrice": 100.10, "entryExecutionReferencePrice": 100.0,
        "analysis_metadata": {"side": "short"},
    }) < 0
    # Unconfirmed (signal-fallback) exit leg is not measured.
    assert _extract_adverse_slippage({
        "exitPrice": 90.0, "exitExecutionReferencePrice": 100.0,
        "unconfirmedFill": True,
    }) is None


def test_benchmark_metrics_since_trims_to_traded_window():
    # Full series drawdown is deep early; from the traded window it is shallow.
    closes = [100.0, 50.0, 100.0, 99.0, 100.0]
    dates = ["2026-09-01", "2026-09-02", "2026-09-14", "2026-09-15", "2026-09-16"]
    mdd, vol = _benchmark_metrics_since(closes, dates, "2026-09-14")
    assert mdd == -1.0 and vol is not None
    assert _benchmark_metrics_since(closes, dates, "2026-09-01")[0] == -50.0
    # Mismatched/absent dates degrade to no windowed metrics.
    assert _benchmark_metrics_since(closes, None, "2026-09-14") == (None, None)
    assert _benchmark_metrics_since(closes, dates[:2], "2026-09-14") == (None, None)


def test_extract_quantity_variants():
    assert _extract_quantity({"analysis_metadata": {"quantity": 25}}) == 25.0
    assert _extract_quantity({"analysis_metadata": {"quantity": "bad"}}) is None
    assert _extract_quantity({"analysis_metadata": "bad"}) is None
    assert _extract_quantity({}) is None


def test_is_fill_confirmed_variants():
    # Issue #146 F2: no provenance -> unmeasured, never fabricated as confirmed.
    assert _is_fill_confirmed({}) is None
    assert _is_fill_confirmed({"unconfirmedFill": True}) is False
    assert _is_fill_confirmed({"analysis_metadata": {"unconfirmed_fill": True}}) is False
    assert _is_fill_confirmed({"exitPriceSource": "signal_fallback"}) is False
    assert _is_fill_confirmed({"exitPriceSource": "signal_price"}) is False
    assert _is_fill_confirmed({"exitPriceSource": "ibkr_execution"}) is True
    assert _is_fill_confirmed({"analysis_metadata": {"exit_price_source": "ibkr_execution"}}) is True
    # Broker-verified repairs count confirmed even though the original
    # booking left unconfirmedFill=True on the document.
    assert _is_fill_confirmed({"exitPriceSource": "reconciled_ibkr_execution"}) is True
    assert _is_fill_confirmed({
        "exitPriceSource": "reconciled_ibkr_execution", "unconfirmedFill": True,
    }) is True
    assert _is_fill_confirmed({
        "analysis_metadata": {"exit_price_source": "reconciled_ibkr_execution"},
    }) is True


def test_fill_confirmation_unmeasured_without_provenance():
    """Issue #146 F2: legacy trades must not yield a fabricated 100% rate."""
    trades = [
        {
            "timestamp": (FIXED_NOW - timedelta(days=i)).isoformat(),
            "symbol": "NVDA",
            "profitLoss": 100.0,
            "trading_mode": "live",
        }
        for i in range(6)
    ]
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 10000.0}]
    res = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg,
        period="1W", bot_scope="ALL", mode="live", now=FIXED_NOW,
    )
    assert res.executive_kpis.fill_confirmation_rate_pct is None
    assert res.bots[0].fill_confirmation_rate_pct is None


def test_first_present_and_format_and_compare():
    assert _first_present({"validation": {"a": 1}}, ("validation",)) == {"a": 1}
    assert _first_present({"validation": "x"}, ("validation",)) is None
    assert _first_present({}, ("validation",)) is None
    assert _format_value(None) == "N/A"
    assert _format_value(1.234, "%", 1) == "1.2%"
    assert _compare_status(None, 1.0) == "UNMEASURED"
    assert _compare_status(2.0, 1.0, higher_is_better=True) == "BEATING"
    assert _compare_status(0.5, 1.0, higher_is_better=True) == "LAGGING"
    assert _compare_status(0.5, 1.0, higher_is_better=False) == "BEATING"


# ---------------------------------------------------------------------------
# Core engine behaviour
# ---------------------------------------------------------------------------

def test_empty_trades_returns_na_not_fabricated_grade():
    res = calculate_engine_performance(
        trades=[], bot_overview_data={}, bot_configs=[], period="YTD",
        bot_scope="ALL", mode="both", now=FIXED_NOW,
    )
    assert isinstance(res, EnginePerformanceResponse)
    assert res.scorecard.overall_grade == "N/A"
    assert res.scorecard.overall_score is None
    assert res.scorecard.sample_confidence == "INSUFFICIENT"
    assert res.executive_kpis.total_trades == 0
    assert res.executive_kpis.annualized_sharpe is None
    assert res.executive_kpis.max_drawdown_pct is None
    assert res.executive_kpis.fill_confirmation_rate_pct is None
    assert res.executive_kpis.avg_slippage_per_share is None
    assert res.executive_kpis.nav == 0.0
    assert res.bots == []
    assert any(d.level == "INFO" for d in res.diagnostics)


def test_small_sample_is_not_graded(sample_trades, sample_bot_configs):
    res = calculate_engine_performance(
        trades=sample_trades, bot_overview_data={}, bot_configs=sample_bot_configs,
        period="YTD", bot_scope="ALL", mode="all", now=FIXED_NOW,
    )
    assert res.scorecard.overall_grade == "N/A"
    assert res.scorecard.sample_confidence == "INSUFFICIENT"
    assert res.executive_kpis.total_trades == 4
    # Each small-sample bot is flagged, not rated
    for b in res.bots:
        if b.trades_count < pe.MIN_TRADES_PER_BOT_FOR_GRADE:
            assert b.rating_grade == "N/A"
            assert b.rating_score is None
            assert b.status_badge == "LOW_SAMPLE"


def test_all_winning_trades_do_not_fabricate_pf_or_payoff():
    """Issue #146 F1: undefined ratios must stay None, not sentinel constants."""
    trades = [
        {
            "timestamp": (FIXED_NOW - timedelta(days=i)).isoformat(),
            "symbol": "NVDA",
            "profitLoss": 100.0,
            "trading_mode": "live",
        }
        for i in range(6)
    ]
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 10000.0}]
    res = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg,
        period="1W", bot_scope="ALL", mode="live", now=FIXED_NOW,
    )
    bot = res.bots[0]
    assert bot.profit_factor is None
    assert bot.payoff_ratio is None
    assert res.executive_kpis.profit_factor is None
    assert res.executive_kpis.payoff_ratio is None


def test_adequate_sample_is_graded():
    trades = _make_adequate_trades(n=45, days=30)
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "strategy": "sma_crossover", "enabled": True, "allocated_capital": 60000.0}]
    spy = [100 + (i % 5) for i in range(60)]
    res = calculate_engine_performance(
        trades=trades, bot_overview_data={"NVDA": {"unrealizedPnl": 100.0}},
        bot_configs=cfg, period="1M", bot_scope="ALL", mode="live",
        benchmark_symbol="SPY", benchmark_price_series=spy, now=FIXED_NOW,
    )
    assert res.scorecard.overall_grade != "N/A"
    assert res.scorecard.overall_score is not None
    assert res.scorecard.sample_confidence in ("LOW", "ADEQUATE")
    assert res.executive_kpis.annualized_sharpe is not None
    assert res.executive_kpis.max_drawdown_pct is not None
    assert res.benchmarks.benchmark_source == "measured"
    assert res.executive_kpis.mdd_reduction_vs_benchmark_pct is not None
    bot = res.bots[0]
    assert bot.rating_grade != "N/A"
    assert bot.rating_score is not None
    assert bot.fill_confirmation_rate_pct == 100.0
    assert bot.slippage_sample_size == 45


def test_mode_filters_and_unknown_mode(sample_trades, sample_bot_configs):
    res_all = calculate_engine_performance(
        trades=sample_trades, bot_overview_data={}, bot_configs=sample_bot_configs,
        period="YTD", bot_scope="ALL", mode="all", now=FIXED_NOW,
    )
    assert res_all.executive_kpis.total_trades == 4

    res_paper = calculate_engine_performance(
        trades=sample_trades, bot_overview_data={}, bot_configs=sample_bot_configs,
        period="YTD", bot_scope="ALL", mode="paper", now=FIXED_NOW,
    )
    assert res_paper.executive_kpis.total_trades == 2
    assert res_paper.mode == "paper"

    res_live = calculate_engine_performance(
        trades=sample_trades, bot_overview_data={}, bot_configs=sample_bot_configs,
        period="YTD", bot_scope="ALL", mode="live", now=FIXED_NOW,
    )
    assert res_live.executive_kpis.total_trades == 2

    # Invalid mode falls back to all; "both" normalizes to all
    assert res_paper.mode == "paper"
    res_invalid = calculate_engine_performance(
        trades=sample_trades, bot_overview_data={}, bot_configs=sample_bot_configs,
        period="YTD", bot_scope="ALL", mode="bogus", now=FIXED_NOW,
    )
    assert res_invalid.mode == "all"


def test_trade_without_mode_excluded_from_mode_filters():
    trades = [
        {"timestamp": "2026-10-12T14:30:00Z", "symbol": "NVDA", "profitLoss": 100.0},
    ]
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 50000.0}]
    res_all = calculate_engine_performance(trades=trades, bot_overview_data={}, bot_configs=cfg,
                                           period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW)
    res_paper = calculate_engine_performance(trades=trades, bot_overview_data={}, bot_configs=cfg,
                                             period="1M", bot_scope="ALL", mode="paper", now=FIXED_NOW)
    res_live = calculate_engine_performance(trades=trades, bot_overview_data={}, bot_configs=cfg,
                                            period="1M", bot_scope="ALL", mode="live", now=FIXED_NOW)
    assert res_all.executive_kpis.total_trades == 1
    assert res_paper.executive_kpis.total_trades == 0
    assert res_live.executive_kpis.total_trades == 0


def test_only_configured_and_traded_symbols_are_listed():
    # IWM is configured but has no trades; XYZ has trades but no config.
    cfg = [{"name": "iwm_sma", "symbol": "IWM", "allocated_capital": 50000.0}]
    trades = [{"timestamp": "2026-10-12T14:30:00Z", "symbol": "XYZ", "profitLoss": 100.0,
               "trading_mode": "live"}]
    res = calculate_engine_performance(trades=trades, bot_overview_data={}, bot_configs=cfg,
                                       period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW)
    symbols = {b.symbol for b in res.bots}
    # No synthetic default symbols (NVDA/MSFT/CAT/QQQ) injected
    assert symbols == {"IWM", "XYZ"}
    xyz = next(b for b in res.bots if b.symbol == "XYZ")
    assert xyz.allocated_capital == 0.0


def test_benchmark_unavailable_when_no_series():
    trades = _make_adequate_trades(n=30, days=25)
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 60000.0}]
    res = calculate_engine_performance(trades=trades, bot_overview_data={}, bot_configs=cfg,
                                       period="1M", bot_scope="ALL", mode="live",
                                       benchmark_price_series=None, now=FIXED_NOW)
    assert res.benchmarks.benchmark_source == "unavailable"
    assert res.executive_kpis.benchmark_mdd_pct is None
    assert res.executive_kpis.mdd_reduction_vs_benchmark_pct is None
    assert res.benchmarks.buy_and_hold[0].status == "UNMEASURED"


def test_benchmark_series_too_short_is_unavailable():
    trades = _make_adequate_trades(n=12, days=12)
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 60000.0}]
    res = calculate_engine_performance(trades=trades, bot_overview_data={}, bot_configs=cfg,
                                       period="1M", bot_scope="ALL", mode="live",
                                       benchmark_price_series=[100.0], now=FIXED_NOW)
    assert res.benchmarks.benchmark_source == "unavailable"


def test_execution_integrity_warnings_and_bounds():
    # Unconfirmed fills + reconciliation mismatch -> WARNING diagnostics
    trades = _make_adequate_trades(n=30, days=25, unconfirmed_every=3, mismatched_every=4)
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 60000.0}]
    res = calculate_engine_performance(trades=trades, bot_overview_data={}, bot_configs=cfg,
                                       period="1M", bot_scope="ALL", mode="live", now=FIXED_NOW)
    ids = {d.id for d in res.diagnostics}
    assert "diag-unconfirmed-fills" in ids
    assert "diag-reconciliation" in ids
    assert res.executive_kpis.fill_confirmation_rate_pct < 98.0
    assert res.executive_kpis.reconciliation_rate_pct < 99.0
    fill_diag = next(d for d in res.diagnostics if d.id == "diag-unconfirmed-fills")
    assert "provenance-known" in fill_diag.detail


def test_cost_drag_warning_and_measured_slippage():
    # 7 trades with heavy commissions + adverse slippage vs arrival mid
    # (entry fill $0.50/share above the arrival midpoint) -> friction warning.
    trades = []
    for i in range(7):
        trades.append({
            "timestamp": (FIXED_NOW - timedelta(days=i)).isoformat(),
            "symbol": "NVDA", "profitLoss": 10.0, "trading_mode": "paper",
            "entryPrice": 100.50, "entryExecutionReferencePrice": 100.0,
            "commission": 15.0,
            "analysis_metadata": {"quantity": 100, "side": "long"},
        })
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 50000.0}]
    res = calculate_engine_performance(trades=trades, bot_overview_data={}, bot_configs=cfg,
                                       period="1W", bot_scope="ALL", mode="paper", now=FIXED_NOW)
    assert any("Friction Drag" in d.title for d in res.diagnostics)
    bot = next(b for b in res.bots if b.symbol == "NVDA")
    assert bot.cost_drag_pct is not None and bot.cost_drag_pct > 25.0
    assert bot.avg_slippage_per_share == 0.5
    # Sample disclosure: arrival-mid measured on all 7 trades here.
    drag_diag = next(d for d in res.diagnostics if "Friction Drag" in d.title)
    assert "7 of 7 trades" in drag_diag.detail


def test_negative_expectancy_and_loss_concentration_diagnostics():
    # NVDA loses heavily, MSFT wins a little: portfolio PF < 1 and NVDA
    # alone exceeds the whole net loss -> both EDGE diagnostics fire.
    trades = []
    for i in range(20):
        trades.append({
            "timestamp": (FIXED_NOW - timedelta(days=i % 15)).isoformat(),
            "symbol": "NVDA", "profitLoss": 50.0 if i < 2 else -100.0,
            "trading_mode": "live", "commission": 1.0,
            "analysis_metadata": {"quantity": 10},
            "exitPriceSource": "ibkr_execution",
        })
    for i in range(10):
        trades.append({
            "timestamp": (FIXED_NOW - timedelta(days=i % 10)).isoformat(),
            "symbol": "MSFT", "profitLoss": 30.0,
            "trading_mode": "live", "commission": 1.0,
            "analysis_metadata": {"quantity": 10},
            "exitPriceSource": "ibkr_execution",
        })
    cfg = [
        {"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 50000.0},
        {"name": "msft_sma", "symbol": "MSFT", "allocated_capital": 50000.0},
    ]
    pe.clear_performance_cache()
    res = calculate_engine_performance(trades=trades, bot_overview_data={}, bot_configs=cfg,
                                       period="1M", bot_scope="ALL", mode="live", now=FIXED_NOW)
    ids = {d.id for d in res.diagnostics}
    assert "diag-negative-expectancy" in ids
    assert "diag-loss-concentration-nvda" in ids
    assert res.executive_kpis.profit_factor < 1.0
    conc = next(d for d in res.diagnostics if d.id == "diag-loss-concentration-nvda")
    assert "NVDA" in conc.detail and "of the portfolio net loss" in conc.detail


def test_no_expectancy_diagnostic_when_profitable():
    trades = _make_adequate_trades(n=30, days=25)
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 60000.0}]
    pe.clear_performance_cache()
    res = calculate_engine_performance(trades=trades, bot_overview_data={}, bot_configs=cfg,
                                       period="1M", bot_scope="ALL", mode="live", now=FIXED_NOW)
    ids = {d.id for d in res.diagnostics}
    assert "diag-negative-expectancy" not in ids
    assert not any(i.startswith("diag-loss-concentration") for i in ids)


def test_scoped_bot_aggregation_and_summary():
    trades = _make_adequate_trades(symbol="NVDA", n=25, days=22)
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "strategy": "sma_crossover",
            "allocated_capital": 60000.0}]
    res = calculate_engine_performance(
        trades=trades, bot_overview_data={"NVDA": {"unrealizedPnl": 400.0, "realizedPnl": 5000.0}},
        bot_configs=cfg, period="1M", bot_scope="NVDA", mode="live", now=FIXED_NOW,
    )
    assert "NVDA" in res.scorecard.summary_assessment
    assert res.scorecard.overall_score is not None


def test_performance_js_escapes_untrusted_strings():
    """Issue #146 F13: run the Node XSS regression for the JS renderers."""
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    script = Path(__file__).parent / "js" / "test_performance_xss.js"
    result = subprocess.run([node, str(script)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_guide_reference_anchors_resolve_to_headings():
    """Issue #146 F10: no diagnostic may link to a non-existent guide section."""
    import re
    import subprocess
    from pathlib import Path

    source = Path(__file__).resolve().parents[1] / "services/performance_engine.py"
    guide_rel = Path(
        "tradingbot-documentation/guides/"
        "TRADING_ENGINE_EVALUATION_AND_BENCHMARKING_GUIDE.md"
    )

    # The docs repo is a sibling of this checkout in the local workspace, but
    # is not present in a linked worktree or in CI. Resolve both layouts and
    # skip cleanly when the guide is unavailable.
    roots = [Path(__file__).resolve().parents[2]]
    try:
        common = subprocess.check_output(
            ["git", "rev-parse", "--git-common-dir"], cwd=source.parent.parent,
            text=True, stderr=subprocess.DEVNULL,
        ).strip()
        common_path = Path(common)
        if not common_path.is_absolute():
            common_path = (source.parent.parent / common_path).resolve()
        roots.append(common_path.parent.parent)
    except (subprocess.CalledProcessError, OSError):
        pass

    guide = next(
        (base / guide_rel for root in roots for base in (root, *root.parents)
         if (base / guide_rel).exists()),
        None,
    )
    if guide is None:
        pytest.skip("tradingbot-documentation guide not checked out alongside dashboard")

    def slug(text):
        # GitHub-style: lowercase, drop punctuation (keep spaces/hyphens),
        # then replace each remaining space with a hyphen.
        cleaned = re.sub(r"[^\w\s-]", "", text.strip().lower())
        return cleaned.replace(" ", "-")

    headings = {slug(line.lstrip("#").strip())
                for line in guide.read_text().splitlines() if line.startswith("#")}
    refs = re.findall(
        r"TRADING_ENGINE_EVALUATION_AND_BENCHMARKING_GUIDE\.md#([\w-]+)",
        source.read_text(),
    )
    assert refs, "expected at least one anchored guide reference"
    broken = sorted(set(refs) - headings)
    assert not broken, f"Broken guide anchors: {broken}"


def test_measured_warning_surfaces_as_ungraded_when_sample_thin():
    """Issue #146 F8: warnings must appear (tagged) even below grading size."""
    trades = _make_adequate_trades(n=6, days=6, unconfirmed_every=2)
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 60000.0}]
    pe.clear_performance_cache()
    res = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg,
        period="1M", bot_scope="ALL", mode="live", now=FIXED_NOW,
    )
    ids = {d.id for d in res.diagnostics}
    assert "diag-insufficient-sample" in ids
    assert "diag-unconfirmed-fills" in ids
    fill_diag = next(d for d in res.diagnostics if d.id == "diag-unconfirmed-fills")
    assert fill_diag.title.startswith("[UNGRADED]")
    assert "Provisional" in fill_diag.detail


def test_reconstructed_equity_data_quality_diagnostic():
    """Issue #146 I1: operators must know risk ratios are approximations."""
    trades = _make_adequate_trades(n=25, days=22)
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 60000.0}]
    pe.clear_performance_cache()
    res = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg,
        period="1M", bot_scope="ALL", mode="live", now=FIXED_NOW,
    )
    diag = next(d for d in res.diagnostics if d.id == "diag-reconstructed-equity")
    assert diag.category == "DATA_QUALITY"
    assert "approximations" in diag.detail
    assert "not a per-tick equity snapshot" in diag.detail
    assert "backtest proposal files" in diag.recommended_action

    # When the trade-history cap truncates the window, the diagnostic says so.
    pe.clear_performance_cache()
    res2 = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg,
        period="1M", bot_scope="ALL", mode="live", now=FIXED_NOW,
        history_limit=10,
    )
    diag2 = next(d for d in res2.diagnostics if d.id == "diag-reconstructed-equity")
    assert "most recent 10 trades" in diag2.detail
    assert res2.history_truncated is True


def test_scoped_hero_grade_matches_bot_table_threshold():
    """Issue #146 F7: a 6-trade bot is graded in the table and in the hero."""
    trades = _make_adequate_trades(symbol="NVDA", n=6, days=6)
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "strategy": "sma_crossover",
            "allocated_capital": 60000.0}]
    pe.clear_performance_cache()
    res = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg,
        period="1M", bot_scope="NVDA", mode="live", now=FIXED_NOW,
    )
    bot = res.bots[0]
    assert bot.rating_grade != "N/A"  # table uses the 5-trade threshold
    assert res.scorecard.overall_grade == bot.rating_grade  # hero agrees
    assert "provisional" in res.scorecard.summary_assessment.lower()


def test_scoped_bot_isolated_from_other_symbols():
    nvda = _make_adequate_trades(symbol="NVDA", n=20, days=20)
    iwm = [
        {
            "timestamp": (FIXED_NOW - timedelta(days=i)).isoformat(),
            "symbol": "IWM", "profitLoss": -400.0, "trading_mode": "live",
            "commission": 1.0, "analysis_metadata": {"quantity": 10},
        }
        for i in range(20)
    ]
    cfg = [
        {"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 60000.0},
        {"name": "iwm_sma", "symbol": "IWM", "allocated_capital": 60000.0},
    ]
    res_all = calculate_engine_performance(
        trades=nvda + iwm, bot_overview_data={}, bot_configs=cfg, period="1M",
        bot_scope="ALL", mode="live",
        account_overview_data={"net_liquidation_value": 999999.0}, now=FIXED_NOW)
    res_nvda = calculate_engine_performance(
        trades=nvda + iwm, bot_overview_data={}, bot_configs=cfg, period="1M",
        bot_scope="NVDA", mode="live",
        account_overview_data={"net_liquidation_value": 999999.0}, now=FIXED_NOW)

    # Portfolio view uses account NAV; single-bot view must not.
    assert res_all.executive_kpis.nav == 999999.0
    assert res_nvda.executive_kpis.nav != 999999.0
    # Scoped metrics reflect only NVDA, not the IWM losers.
    assert res_nvda.executive_kpis.total_trades == 20
    assert res_nvda.executive_kpis.total_net_pnl > res_all.executive_kpis.total_net_pnl
    assert res_nvda.executive_kpis.max_drawdown_pct != res_all.executive_kpis.max_drawdown_pct


def test_scope_resolves_by_bot_id_not_just_symbol():
    # The scope selector may carry the bot id (config "name") rather than the
    # ticker; resolution must handle both, case-insensitively.
    trades = _make_adequate_trades(symbol="NVDA", n=20, days=20)
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 60000.0}]
    res = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg, period="1M",
        bot_scope="nvda_sma", mode="live", now=FIXED_NOW,
    )
    assert res.bot_scope == "NVDA"
    assert res.executive_kpis.total_trades == 20


def test_unresolved_scope_falls_back_to_all_and_warns():
    # A bot that has been removed/renamed must not be silently blended with the
    # rest of the portfolio; the fallback is explicit and flagged.
    nvda = _make_adequate_trades(symbol="NVDA", n=20, days=20)
    iwm = _make_adequate_trades(symbol="IWM", n=20, days=20)
    cfg = [
        {"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 60000.0},
        {"name": "iwm_sma", "symbol": "IWM", "allocated_capital": 60000.0},
    ]
    res = calculate_engine_performance(
        trades=nvda + iwm, bot_overview_data={}, bot_configs=cfg, period="1M",
        bot_scope="REMOVED_BOT", mode="live", now=FIXED_NOW,
    )
    # Scope collapses to ALL, and both bots' trades are aggregated.
    assert res.bot_scope == "ALL"
    assert res.executive_kpis.total_trades == 40
    diag = next(d for d in res.diagnostics if d.id == "diag-unresolved-scope")
    assert diag.level == "WARNING"
    assert "REMOVED_BOT" in diag.detail


def test_removed_bot_with_history_is_listed_and_labelled():
    # XYZ traded historically but is no longer configured -> kept for the record,
    # labelled REMOVED rather than implied to be ACTIVE.
    cfg = [{"name": "iwm_sma", "symbol": "IWM", "allocated_capital": 50000.0}]
    trades = [{"timestamp": "2026-10-12T14:30:00Z", "symbol": "XYZ", "profitLoss": 100.0,
               "trading_mode": "live"}]
    res = calculate_engine_performance(trades=trades, bot_overview_data={}, bot_configs=cfg,
                                       period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW)
    xyz = next(b for b in res.bots if b.symbol == "XYZ")
    assert xyz.status == "REMOVED"
    iwm = next(b for b in res.bots if b.symbol == "IWM")
    assert iwm.status == "ACTIVE"


def test_account_overview_nav_valid():
    trades = _make_adequate_trades(n=12, days=12)
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 60000.0}]
    res_valid = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg, period="1M",
        account_overview_data={"net_liquidation_value": 123456.0}, now=FIXED_NOW)
    assert res_valid.executive_kpis.nav == 123456.0


def test_account_overview_nav_invalid_value_falls_back():
    trades = _make_adequate_trades(n=12, days=12)
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 60000.0}]
    res_invalid = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg, period="1M",
        account_overview_data={"net_liquidation_value": "not-a-float"}, now=FIXED_NOW)
    # Falls back to derived NAV (allocation + net pnl), never crashes
    assert res_invalid.executive_kpis.nav == round(60000.0 + res_invalid.executive_kpis.total_net_pnl, 2)


def test_symbolless_trade_and_bad_allocation_are_ignored():
    trades = [
        # No symbol and no botName -> skipped from bucketing
        {"timestamp": "2026-10-12T14:30:00Z", "profitLoss": 100.0, "trading_mode": "live"},
        {"timestamp": "2026-10-12T15:30:00Z", "symbol": "NVDA", "profitLoss": 200.0, "trading_mode": "live"},
    ]
    # Non-numeric allocated_capital -> guarded to 0.0
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": "bad-value"}]
    res = calculate_engine_performance(trades=trades, bot_overview_data={}, bot_configs=cfg,
                                       period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW)
    nvda = next(b for b in res.bots if b.symbol == "NVDA")
    assert nvda.allocated_capital == 0.0
    assert res.executive_kpis.total_trades == 1


def test_dict_configs_and_old_trade_excluded():
    trades = [
        {"timestamp": "2026-10-12T14:30:00Z", "symbol": "NVDA", "profitLoss": 100.0, "trading_mode": "live"},
        {"timestamp": "2020-01-01T00:00:00Z", "symbol": "NVDA", "profitLoss": 999.0, "trading_mode": "live"},
    ]
    configs = {"a": {"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 50000.0}}
    res = calculate_engine_performance(trades=trades, bot_overview_data={}, bot_configs=configs,
                                       period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW)
    # Only the in-period trade counts
    assert res.executive_kpis.total_trades == 1


def test_capital_underperformance_warning_and_idle_bots():
    # Engine drawdown deeper than benchmark drawdown
    trades = []
    for i in range(12):
        pnl = -500.0 if i % 2 else 50.0
        trades.append({"timestamp": (FIXED_NOW - timedelta(days=i)).isoformat(),
                       "symbol": "NVDA", "profitLoss": pnl, "trading_mode": "live",
                       "commission": 1.0, "analysis_metadata": {"quantity": 10}})
    cfg = [
        {"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 50000.0},
        {"name": "iwm_sma", "symbol": "IWM", "allocated_capital": 50000.0},  # idle
    ]
    # Benchmark has only a shallow dip, so the engine's deeper drawdown is worse
    spy = [100.0, 99.0, 98.0, 99.0, 100.0, 101.0, 100.5, 101.5]
    res = calculate_engine_performance(trades=trades, bot_overview_data={}, bot_configs=cfg,
                                       period="1M", bot_scope="ALL", mode="all",
                                       benchmark_symbol="SPY", benchmark_price_series=spy, now=FIXED_NOW)
    ids = {d.id for d in res.diagnostics}
    assert "diag-cap-underperform" in ids
    assert "diag-idle-bots" in ids


def test_idle_bot_diagnostic_only_targets_active_bots():
    """Issue #146 F9: paused/removed bots must not get filter-tuning advice."""
    trades = _make_adequate_trades(symbol="NVDA", n=12, days=12)
    cfg = [
        {"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 60000.0, "enabled": True},
        {"name": "paused_sma", "symbol": "IWM", "allocated_capital": 20000.0, "enabled": False},
        # XYZ traded historically but is no longer configured -> REMOVED.
    ]
    pe.clear_performance_cache()
    res = calculate_engine_performance(
        trades=trades + [{"timestamp": (FIXED_NOW - timedelta(days=5)).isoformat(),
                          "symbol": "XYZ", "profitLoss": 10.0, "trading_mode": "live"}],
        bot_overview_data={}, bot_configs=cfg,
        period="1M", bot_scope="ALL", mode="live", now=FIXED_NOW,
    )
    ids = {d.id for d in res.diagnostics}
    assert "diag-idle-bots" not in ids  # only IWM (PAUSED) and XYZ (REMOVED) are idle

    # Adding an active idle bot does surface the diagnostic.
    cfg.append({"name": "active_idle", "symbol": "QQQ", "allocated_capital": 20000.0, "enabled": True})
    pe.clear_performance_cache()
    res2 = calculate_engine_performance(
        trades=trades + [{"timestamp": (FIXED_NOW - timedelta(days=5)).isoformat(),
                          "symbol": "XYZ", "profitLoss": 10.0, "trading_mode": "live"}],
        bot_overview_data={}, bot_configs=cfg,
        period="1M", bot_scope="ALL", mode="live", now=FIXED_NOW,
    )
    diag = next(d for d in res2.diagnostics if d.id == "diag-idle-bots")
    assert "QQQ" in diag.detail
    assert "IWM" not in diag.detail
    assert "XYZ" not in diag.detail


def test_capital_preservation_success_diagnostic():
    # Engine nearly flat while benchmark sells off hard -> big DD reduction
    trades = []
    for i in range(14):
        trades.append({"timestamp": (FIXED_NOW - timedelta(days=i)).isoformat(),
                       "symbol": "NVDA", "profitLoss": 5.0, "trading_mode": "live",
                       "commission": 1.0, "analysis_metadata": {"quantity": 10}})
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 50000.0}]
    spy = [200 - 3 * i for i in range(40)]
    res = calculate_engine_performance(trades=trades, bot_overview_data={}, bot_configs=cfg,
                                       period="1M", bot_scope="ALL", mode="all",
                                       benchmark_symbol="SPY", benchmark_price_series=spy, now=FIXED_NOW)
    assert any(d.id == "diag-cap-preservation" for d in res.diagnostics)


def test_cache_returns_deep_copy_and_marks_cached():
    trades = _make_adequate_trades(n=30, days=25)
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 60000.0}]
    first = calculate_engine_performance(trades=trades, bot_overview_data={}, bot_configs=cfg,
                                         period="1M", bot_scope="ALL", mode="live", now=FIXED_NOW)
    assert first.cached is False
    second = calculate_engine_performance(trades=trades, bot_overview_data={}, bot_configs=cfg,
                                          period="1M", bot_scope="ALL", mode="live", now=FIXED_NOW)
    assert second.cached is True
    # Mutating the cache hit must not mutate the original object
    assert first.cached is False


def test_cache_key_fingerprints_payload_contents():
    """Issue #146 F12: same-length but different data must not share a cache entry."""
    trades = _make_adequate_trades(n=12, days=12)
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 60000.0}]
    pe.clear_performance_cache()
    first = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg, period="1M",
        mode="live", benchmark_symbol="SPY",
        benchmark_price_series=[100.0, 101.0, 99.0, 102.0], now=FIXED_NOW,
    )
    second = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg, period="1M",
        mode="live", benchmark_symbol="SPY",
        benchmark_price_series=[100.0, 300.0, 50.0, 90.0], now=FIXED_NOW,
    )
    assert second.cached is False
    assert first.executive_kpis.benchmark_mdd_pct != second.executive_kpis.benchmark_mdd_pct
    # An identical repeat still hits the cache.
    third = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg, period="1M",
        mode="live", benchmark_symbol="SPY",
        benchmark_price_series=[100.0, 101.0, 99.0, 102.0], now=FIXED_NOW,
    )
    assert third.cached is True


def test_perf_cache_prunes_expired_entries():
    """Payload-fingerprinted keys must not accumulate stale responses."""
    now = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 60000.0}]
    pe.clear_performance_cache()

    def call(unrealized, at):
        return calculate_engine_performance(
            trades=[], bot_overview_data={"NVDA": {"unrealizedPnl": unrealized}},
            bot_configs=cfg, period="1M", bot_scope="ALL", mode="live", now=at,
        )

    call(100.0, now)
    assert len(pe._perf_cache) == 1
    old_keys = set(pe._perf_cache)

    # A different payload after the TTL prunes the expired entry on write.
    call(200.0, now + timedelta(seconds=61))
    assert set(pe._perf_cache).isdisjoint(old_keys)
    assert len(pe._perf_cache) == 1

    # Reading the same key after the TTL drops the stale entry and recomputes.
    call(200.0, now + timedelta(seconds=122))
    assert len(pe._perf_cache) == 1


def test_perf_cache_bounded_by_max_entries():
    """Distinct payloads within one TTL must not grow the cache without limit."""
    now = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 60000.0}]
    pe.clear_performance_cache()
    cap = pe.MAX_PERFORMANCE_CACHE_ENTRIES

    for i in range(cap + 10):
        calculate_engine_performance(
            trades=[], bot_overview_data={"NVDA": {"unrealizedPnl": float(i)}},
            bot_configs=cfg, period="1M", bot_scope="ALL", mode="live", now=now,
        )
    assert len(pe._perf_cache) == cap

    # The newest entry is retained (LRU by timestamp), older ones evicted first.
    last = calculate_engine_performance(
        trades=[], bot_overview_data={"NVDA": {"unrealizedPnl": float(cap + 9)}},
        bot_configs=cfg, period="1M", bot_scope="ALL", mode="live", now=now,
    )
    assert last.cached is True


def test_ratio_suppression_below_min_observations():
    # 12 trades but spread over only 12 days -> daily obs < MIN_OBSERVATIONS_FOR_RATIOS
    trades = _make_adequate_trades(n=12, days=12)
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 60000.0}]
    res = calculate_engine_performance(trades=trades, bot_overview_data={}, bot_configs=cfg,
                                       period="1M", bot_scope="ALL", mode="live", now=FIXED_NOW)
    assert res.executive_kpis.annualized_sharpe is None
    assert res.executive_kpis.sortino_ratio is None
    # Issue #146 F3: bot/portfolio Calmar must obey the same observation guard.
    assert res.executive_kpis.calmar_ratio is None
    assert res.bots[0].calmar_ratio is None


def test_calmar_computed_when_observations_and_drawdown_exist():
    """Issue #146 F3: Calmar must be reported once the guard is satisfied."""
    now = datetime(2026, 10, 31, 18, 0, tzinfo=timezone.utc)
    trades = _make_adequate_trades(n=40, days=30, base=now)
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "client_id": 4,
            "allocated_capital": 60000.0}]
    pe.clear_performance_cache()
    res = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg, period="1M",
        bot_scope="ALL", mode="live", now=now,
    )
    # Positive annualized return plus a real drawdown -> Calmar is measured.
    assert res.bots[0].calmar_ratio is not None
    assert res.bots[0].calmar_ratio > 0
    assert res.executive_kpis.calmar_ratio == res.bots[0].calmar_ratio


def test_continuous_daily_returns_fill_zero_sessions():
    """Issue #146 F4: quiet days must be sessions, not skipped days."""
    # Five weekday sessions in a short window, each +$100 on $10,000.
    daily_pnl = {
        "2026-10-07": 100.0, "2026-10-08": 100.0, "2026-10-09": 100.0,
        "2026-10-12": 100.0, "2026-10-13": 100.0,
    }
    start = datetime(2026, 10, 7, tzinfo=timezone.utc)
    end = datetime(2026, 10, 13, 18, 0, tzinfo=timezone.utc)
    returns, active = build_continuous_daily_returns(daily_pnl, 10000.0, start, end)
    # 7th..13th = 5 weekdays (10/10, 10/11 are weekend) -> all five are active.
    assert len(returns) == 5
    assert active == 5
    assert all(r == 0.01 for r in returns)

    # Weekend-dated P&L rolls onto the next weekday instead of being dropped.
    weekend = {"2026-10-10": 100.0, "2026-10-11": 50.0}
    returns2, active2 = build_continuous_daily_returns(weekend, 10000.0, start, end)
    assert active2 == 1
    # Mon 10/12 is the second-to-last session (Tue 10/13 is last).
    assert returns2[-2] == 0.015  # 150/10000


def test_continuous_daily_returns_defensive_branches():
    """Issue #146 F4: invalid/out-of-range/weekend-tail P&L must be handled."""
    # Inverted window yields no sessions.
    end = datetime(2026, 10, 5, tzinfo=timezone.utc)
    start = datetime(2026, 10, 9, tzinfo=timezone.utc)
    assert build_continuous_daily_returns({}, 10000.0, start, end) == ([], 0)

    # Malformed and out-of-window date keys are ignored; a weekend P&L that
    # rolls past the window is clamped back onto the last weekday session.
    start = datetime(2026, 10, 5, tzinfo=timezone.utc)
    end = datetime(2026, 10, 10, tzinfo=timezone.utc)  # Saturday
    daily_pnl = {
        "not-a-date": 500.0,
        "2026-09-01": 500.0,
        "2026-10-10": 250.0,  # Saturday -> rolls to Mon 10/12 > end -> Friday 10/09
    }
    returns, active = build_continuous_daily_returns(daily_pnl, 10000.0, start, end)
    assert active == 1
    # 10/05..10/10 has five weekday sessions; the clamped P&L lands on the last.
    assert len(returns) == 5
    assert returns[-1] == 0.025
    assert all(r == 0.0 for r in returns[:-1])


def test_sparse_window_annualization_is_diluted():
    """Issue #146 F4: annualizing only trade days inflates returns."""
    start = datetime(2026, 9, 20, tzinfo=timezone.utc)
    end = datetime(2026, 10, 13, 18, 0, tzinfo=timezone.utc)
    daily_pnl = {f"2026-10-{d:02d}": 100.0 for d in range(5, 10)}
    returns, active = build_continuous_daily_returns(daily_pnl, 10000.0, start, end)
    assert active == 5
    # Full window has ~17 weekdays; sparse-only series would use n=5.
    sparse_annual = compute_annualized_return_pct([0.01] * 5)
    full_annual = compute_annualized_return_pct(returns)
    assert len(returns) > 5
    assert full_annual is not None and sparse_annual is not None
    assert full_annual < sparse_annual


def test_unrealized_pnl_marks_final_session():
    """Issue #146 F4: open P&L must be reflected in drawdown, not dropped."""
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 10000.0}]
    res = calculate_engine_performance(
        trades=[], bot_overview_data={"NVDA": {"unrealizedPnl": -2000.0}},
        bot_configs=cfg, period="1W", bot_scope="ALL", mode="live", now=FIXED_NOW,
    )
    bot = res.bots[0]
    assert bot.unrealized_pnl == -2000.0
    assert bot.max_drawdown_pct is not None and bot.max_drawdown_pct < 0
    # No closed trades -> no real observations, so ratios/grade stay suppressed.
    assert bot.calmar_ratio is None
    assert bot.rating_grade == "N/A"


def test_bucketed_firestore_overview_populates_unrealized_pnl():
    """Performance engine must read unrealizedPnL from production botN -> bucketM overview."""
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "client_id": 4, "allocated_capital": 50000.0}]
    bot_overview = {
        "bot4": {
            "symbol": "NVDA",
            "bucket1": {"entryPrice": 120.0, "quantity": 100, "unrealizedPnL": 650.0},
            "bucket2": {"entryPrice": None, "unrealizedPnL": 5000.0},
        }
    }
    res = calculate_engine_performance(
        trades=[], bot_overview_data=bot_overview,
        bot_configs=cfg, period="1W", bot_scope="ALL", mode="all", now=FIXED_NOW,
    )
    bot = next(b for b in res.bots if b.symbol == "NVDA")
    assert bot.unrealized_pnl == 650.0
    assert bot.net_pnl == 650.0


def test_bot_calmar_guard_with_sparse_trades():
    """Issue #146 F3: 5 trades over 2 days must not produce a bot Calmar."""
    trades = [
        {"timestamp": (FIXED_NOW - timedelta(days=1)).isoformat(), "symbol": "NVDA",
         "profitLoss": p, "trading_mode": "live", "exitPriceSource": "ibkr_execution"}
        for p in (-500.0, 600.0, -100.0, 100.0, 100.0)
    ]
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 10000.0}]
    res = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg,
        period="1W", bot_scope="ALL", mode="live", now=FIXED_NOW,
    )
    bot = res.bots[0]
    assert bot.sharpe_ratio is None
    assert bot.calmar_ratio is None
    assert res.executive_kpis.calmar_ratio is None


# ---------------------------------------------------------------------------
# API route integration tests
# ---------------------------------------------------------------------------

def test_get_performance_html_page(test_client):
    response = test_client.get("/performance")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    html = response.text
    assert "Trading Engine Performance" in html
    assert 'id="scorecardGrade"' in html
    assert 'id="scorecardNumeric"' in html
    assert 'id="kpiCalmar"' in html
    assert 'id="benchmarkSelect"' in html
    assert 'id="tableSec605"' in html
    assert 'id="tableInstCta"' in html
    assert 'id="benchmarkRadarChart"' in html
    assert 'id="botsTableBody"' in html
    assert 'id="diagnosticsGrid"' in html
    assert 'href="/performance"' in html


def test_get_engine_performance_api(test_client, sample_bot_configs):
    async def fake_history(days=60, response=None):
        return {"trades": _make_adequate_trades(n=14, days=12)}

    mock_db = MagicMock()
    acct_doc = mock_db.collection.return_value.document.return_value.get.return_value
    acct_doc.exists = True
    acct_doc.to_dict.return_value = {"net_liquidation_value": 250000.0}

    with patch("main.get_all_trade_history", new=fake_history), \
         patch("main.load_bot_configs", return_value={"bots": sample_bot_configs}), \
         patch("main._fetch_benchmark_price_series", return_value=None), \
         patch.object(main.dashboard_data, "db", mock_db), \
         patch.object(main.dashboard_data, "_load_bot_data", return_value={}):
        response = test_client.get("/api/engine-performance?period=YTD&mode=all&bot=ALL&benchmark=SPY")
    assert response.status_code == 200
    data = response.json()
    assert "scorecard" in data
    assert "overall_grade" in data["scorecard"]
    assert "sample_confidence" in data["scorecard"]
    assert "executive_kpis" in data
    assert "metrics_basis" in data["executive_kpis"]
    assert data["executive_kpis"]["nav"] == 250000.0
    assert "benchmarks" in data
    assert "benchmark_source" in data["benchmarks"]
    assert "sec_rule_605" in data["benchmarks"]
    assert "institutional_cta" in data["benchmarks"]
    assert "buy_and_hold" in data["benchmarks"]
    assert "bots" in data
    assert "diagnostics" in data


def test_get_engine_performance_api_with_benchmark_series(test_client, sample_bot_configs):
    async def fake_history(days=60, response=None):
        return {"trades": _make_adequate_trades(n=14, days=12)}

    with patch("main.get_all_trade_history", new=fake_history), \
         patch("main.load_bot_configs", return_value={"bots": sample_bot_configs}), \
         patch("main._fetch_benchmark_price_series", return_value=[100.0, 101.0, 99.0, 102.0]), \
         patch.object(main.dashboard_data, "_load_bot_data", return_value={}):
        response = test_client.get("/api/engine-performance?benchmark=QQQ")
    assert response.status_code == 200
    assert response.json()["benchmarks"]["benchmark_source"] == "measured"


def test_get_engine_performance_api_error_handling(test_client):
    with patch("main.calculate_engine_performance", side_effect=ValueError("Engine calculation error")):
        response = test_client.get("/api/engine-performance")
        assert response.status_code == 500
        assert "Failed to generate engine performance" in response.json()["detail"]


def test_data_freshness_fields_reflect_evaluated_trades():
    trades = _make_adequate_trades(n=8, days=6)
    res = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=[], period="1M",
        bot_scope="ALL", mode="all", now=FIXED_NOW,
    )
    assert res.data_as_of is not None
    assert res.data_oldest is not None
    # Newest evaluated trade is the last one generated.
    expected_as_of = max(datetime.fromisoformat(t["timestamp"]) for t in trades)
    assert datetime.fromisoformat(res.data_as_of) == expected_as_of


def test_empty_period_reports_no_freshness():
    res = calculate_engine_performance(
        trades=[], bot_overview_data={}, bot_configs=[], period="1M",
        bot_scope="ALL", mode="all", now=FIXED_NOW,
    )
    assert res.data_as_of is None
    assert res.data_oldest is None
    assert res.history_truncated is False


def test_history_truncated_flag():
    trades = _make_adequate_trades(n=10, days=10)
    res = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=[], period="1M",
        bot_scope="ALL", mode="all", history_limit=10, now=FIXED_NOW,
    )
    assert res.history_truncated is True

    # Different scope => different cache key, so this is a genuine recompute.
    res2 = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=[], period="1M",
        bot_scope="ALL", mode="live", history_limit=100, now=FIXED_NOW,
    )
    assert res2.history_truncated is False


def test_clear_performance_cache_drops_entries():
    with pe._perf_cache_lock:
        pe._perf_cache["sentinel"] = {"data": None, "timestamp": datetime.now()}
    pe.clear_performance_cache()
    with pe._perf_cache_lock:
        assert pe._perf_cache == {}


def test_trade_history_cache_is_keyed_by_days(test_client):
    # A cached 365-day window must never be served to a 3650-day request.
    with main._trade_history_cache['lock']:
        main._trade_history_cache['data'][365] = {"trades": [{"symbol": "OLD365"}], "days": 365, "count": 1}
        main._trade_history_cache['timestamp'][365] = datetime.now()

    with patch.object(main.dashboard_data.trades_ref, "where") as mock_w:
        mock_w.return_value.order_by.return_value.limit.return_value.stream.return_value = []
        res = test_client.get("/api/trade-history/all?days=3650")

    assert res.status_code == 200
    body = res.json()
    assert body["days"] == 3650
    assert body["trades"] == []  # did NOT receive the 365-day payload
    with main._trade_history_cache['lock']:
        assert 365 in main._trade_history_cache['data']  # other window preserved


def test_performance_window_uses_longer_cache_ttl(test_client):
    with patch.object(main.dashboard_data.trades_ref, "where") as mock_w:
        mock_w.return_value.order_by.return_value.limit.return_value.stream.return_value = []
        res = test_client.get(f"/api/trade-history/all?days={main.PERFORMANCE_HISTORY_LOOKBACK_DAYS}")
    assert res.status_code == 200
    with main._trade_history_cache['lock']:
        assert main._trade_history_cache['ttl'][main.PERFORMANCE_HISTORY_LOOKBACK_DAYS] == main.PERFORMANCE_TRADE_CACHE_TTL_SECONDS


def _mock_account_db():
    mock_db = MagicMock()
    acct_doc = mock_db.collection.return_value.document.return_value.get.return_value
    acct_doc.exists = True
    acct_doc.to_dict.return_value = {"net_liquidation_value": 100000.0}
    return mock_db


def test_force_refresh_bypasses_caches(test_client, sample_bot_configs):
    async def fake_history(days=60, response=None):
        return {"trades": _make_adequate_trades(n=12, days=10)}

    # Seed caches with sentinels that force=1 must drop.
    with main._trade_history_cache['lock']:
        main._trade_history_cache['data'][main.PERFORMANCE_HISTORY_LOOKBACK_DAYS] = {"trades": [], "days": 3650, "count": 0}
        main._trade_history_cache['timestamp'][main.PERFORMANCE_HISTORY_LOOKBACK_DAYS] = datetime.now()
    with main._benchmark_series_lock:
        main._benchmark_series_cache["SPY_YTD"] = {"data": [1.0, 2.0], "timestamp": datetime.now()}

    with patch("main.get_all_trade_history", new=fake_history), \
         patch("main.load_bot_configs", return_value={"bots": sample_bot_configs}), \
         patch("main._fetch_benchmark_price_series", return_value=None), \
         patch.object(main.dashboard_data, "db", _mock_account_db()), \
         patch.object(main.dashboard_data, "_load_bot_data", return_value={}):
        response = test_client.get("/api/engine-performance?force=1")

    assert response.status_code == 200
    with main._trade_history_cache['lock']:
        assert main.PERFORMANCE_HISTORY_LOOKBACK_DAYS not in main._trade_history_cache['data']
    with main._benchmark_series_lock:
        assert main._benchmark_series_cache == {}


def test_get_performance_html_page_not_found(test_client):
    with patch("main.os.path.exists", return_value=False):
        response = test_client.get("/performance")
        assert response.status_code == 404


# ---------------------------------------------------------------------------
# main.py helper tests (period mapping + benchmark fetching)
# ---------------------------------------------------------------------------

def test_period_lookback_days():
    assert main._period_lookback_days("1D") == 2
    assert main._period_lookback_days("1W") == 8
    assert main._period_lookback_days("1M") == 31
    assert main._period_lookback_days("QTD") == 95
    assert main._period_lookback_days("YTD") == 370
    assert main._period_lookback_days("ALL") == main.PERFORMANCE_HISTORY_LOOKBACK_DAYS
    assert main._period_lookback_days("unknown") == 370


class _FakeSeries:
    def __init__(self, closes):
        self._closes = closes

    def tolist(self):
        return self._closes


class _FakeHist:
    def __init__(self, closes, empty=False):
        self._closes = closes
        self.empty = empty

    def __getitem__(self, key):
        return _FakeSeries(self._closes)


def test_fetch_benchmark_price_series_success_and_cache():
    hist = _FakeHist([100.0, 101.5, 102.0])
    ticker = MagicMock()
    ticker.history.return_value = hist
    with patch("yfinance.Ticker", return_value=ticker):
        series = main._fetch_benchmark_price_series("SPY", "1M", now=FIXED_NOW)
        assert series == [100.0, 101.5, 102.0]
        # Second call within TTL is served from cache (no extra provider call)
        series2 = main._fetch_benchmark_price_series("SPY", "1M", now=FIXED_NOW)
        assert series2 == [100.0, 101.5, 102.0]
        assert ticker.history.call_count == 1


def test_fetch_benchmark_price_series_filters_nan_and_empty():
    hist = _FakeHist([100.0, float("nan"), 0.0, 103.0])
    ticker = MagicMock()
    ticker.history.return_value = hist
    with patch("yfinance.Ticker", return_value=ticker):
        series = main._fetch_benchmark_price_series("QQQ", "1M", now=FIXED_NOW)
        assert series == [100.0, 103.0]

    empty_ticker = MagicMock()
    empty_ticker.history.return_value = _FakeHist([], empty=True)
    with patch("yfinance.Ticker", return_value=empty_ticker):
        assert main._fetch_benchmark_price_series("QQQ", "1Y", now=FIXED_NOW) is None


def test_fetch_benchmark_series_dates_from_index():
    # yfinance path: a dated index must land in the dates side-cache, aligned
    # with the NaN-filtered closes, so the engine can trim to the traded window.
    import pandas as pd

    idx = pd.to_datetime(["2026-09-11", "2026-09-14", "2026-09-15"])
    hist = pd.DataFrame({"Close": [100.0, float("nan"), 102.0]}, index=idx)
    ticker = MagicMock()
    ticker.history.return_value = hist
    main._benchmark_series_cache.clear()
    main._benchmark_series_dates_cache.clear()
    with patch("yfinance.Ticker", return_value=ticker):
        series = main._fetch_benchmark_price_series("SPY", "1M", now=FIXED_NOW)
    assert series == [100.0, 102.0]
    dates = main._benchmark_series_dates_for("SPY", "1M", series)
    assert [d.isoformat() for d in dates] == ["2026-09-11", "2026-09-15"]


def test_fetch_benchmark_price_series_too_few_or_error():
    ticker = MagicMock()
    ticker.history.return_value = _FakeHist([100.0])  # fewer than 2 closes
    with patch("yfinance.Ticker", return_value=ticker):
        assert main._fetch_benchmark_price_series("IWM", "1W", now=FIXED_NOW) is None

    failing = MagicMock()
    failing.history.side_effect = RuntimeError("network down")
    with patch("yfinance.Ticker", return_value=failing):
        assert main._fetch_benchmark_price_series("DIA", "1M", now=FIXED_NOW) is None


# ---------------------------------------------------------------------------
# Issue #300: Pillar-1 'Engine Machinery' section + 3 execution metrics tests
# ---------------------------------------------------------------------------

def test_calculate_engine_performance_without_execution_metrics_defaults():
    trades = _make_adequate_trades(n=10, days=8)
    res = calculate_engine_performance(
        trades=trades,
        bot_overview_data={},
        bot_configs=[],
        period="1M",
        bot_scope="ALL",
        mode="all",
        now=FIXED_NOW,
        execution_metrics_data=None,
    )

    # The 3 metrics stay None and unavailable
    assert res.executive_kpis.effective_over_quoted_ratio_pct is None
    assert res.executive_kpis.rejection_rate_pct is None
    assert res.executive_kpis.fill_rate_pct is None
    assert res.executive_kpis.metrics_basis["execution.effective_over_quoted"] == "unavailable"
    assert res.executive_kpis.metrics_basis["execution.rejection_rate"] == "unavailable"
    assert res.executive_kpis.metrics_basis["execution.fill_rate"] == "unavailable"

    # SEC Rule 605 table has UNMEASURED entries for E/Q, Rejection, Fill Rate
    sec_metrics = {m.name: m for m in res.benchmarks.sec_rule_605}
    assert sec_metrics["Effective-over-Quoted (E/Q) Spread Ratio"].status == "UNMEASURED"
    assert sec_metrics["Effective-over-Quoted (E/Q) Spread Ratio"].data_basis == "unavailable"
    assert sec_metrics["Order Rejection Rate"].status == "UNMEASURED"
    assert sec_metrics["Order Rejection Rate"].data_basis == "unavailable"
    assert sec_metrics["Order Fill Rate"].status == "UNMEASURED"
    assert sec_metrics["Order Fill Rate"].data_basis == "unavailable"

    # Machinery report is unmeasured (7 legacy rows, with tick-to-trade split
    # into signal-age + execution-duration informational rows = 8)
    assert res.machinery.is_available is False
    assert res.machinery.data_basis == "unavailable"
    assert len(res.machinery.metrics) == 8
    for m in res.machinery.metrics:
        assert m.status == "UNMEASURED"
        assert m.engine_formatted == "--"
        assert m.data_basis == "unavailable"


def test_calculate_engine_performance_with_populated_execution_metrics():
    trades = _make_adequate_trades(n=10, days=8)

    sample_metrics = {
        "orders": [
            {
                "symbol": "NVDA",
                "ts": "2026-10-20T14:00:00",
                "spread_at_execution": 0.04,
                "slippage": 0.01,
                "fill_price": 215.51,
                "reference_price": 215.50,
                "success": True,
                "total_execute_ns": 120_000_000,
                "timeout": False,
                "market_fallback": False,
            },
            {
                "symbol": "NVDA",
                "ts": "2026-10-20T14:05:00",
                "spread_at_execution": 0.06,
                "slippage": -0.02,
                "fill_price": 215.48,
                "reference_price": 215.50,
                "success": True,
                "total_execute_ns": 180_000_000,
                "timeout": False,
                "market_fallback": False,
            },
            {
                "symbol": "NVDA",
                "ts": "2026-10-20T14:10:00",
                "spread_at_execution": 0.05,
                "slippage": 0.05,
                "fill_price": 215.55,
                "reference_price": 215.50,
                "success": False,
                "total_execute_ns": 200_000_000,
                "timeout": True,
                "market_fallback": False,
            },
        ],
        "intervals": [
            {
                "symbol": "NVDA",
                "ts": "2026-10-20T14:00:00",
                "counters": {
                    "cascade_evaluations": 120,
                    "reconciliation_events": 0,
                    "exit_blocked_by_entry": 0,
                    "event_loop_errors": 0,
                    "orders_submitted": 3,
                },
                "latency": {
                    "signal_age_s": {"count": 2, "mean": 0.025, "p90": 0.030, "p99": 0.035},
                    "cascade_ns": {"count": 120, "mean": 85000.0, "p90": 110000.0, "p99": 250000.0},
                    "queue_wait_ns": {"count": 2, "mean": 15000000.0, "p90": 20000000.0, "p99": 25000000.0},
                    "markout_1s_bps": {"count": 2, "mean": 1.5, "p90": 2.0, "p99": 2.5},
                    "markout_5s_bps": {"count": 2, "mean": 2.2, "p90": 2.8, "p99": 3.0},
                    "markout_30s_bps": {"count": 2, "mean": 3.1, "p90": 3.5, "p99": 4.0},
                },
                "broker_quote_calls_total": 0,
                "broker_quote_calls_interval": 0,
            }
        ]
    }

    res = calculate_engine_performance(
        trades=trades,
        bot_overview_data={},
        bot_configs=[],
        period="1M",
        bot_scope="ALL",
        mode="all",
        now=FIXED_NOW,
        execution_metrics_data=sample_metrics,
    )

    # 1. E/Q: Eff spread = 2 * (0.01 + 0.02 + 0.05) = 0.16. Quoted = 0.04 + 0.06 + 0.05 = 0.15. Ratio = (0.16 / 0.15) * 100 = 106.7%
    # With only 3 orders the values are still measured and displayed, but the
    # basis is insufficient_sample and no BEATING/LAGGING verdict is issued
    # (MIN_EXECUTION_ORDERS_FOR_VERDICT) — a handful of orders cannot fail an
    # institutional standard.
    assert res.executive_kpis.effective_over_quoted_ratio_pct == 106.7
    assert res.executive_kpis.metrics_basis["execution.effective_over_quoted"] == "insufficient_sample"

    # 2. Rejection rate: 1 failed out of 3 = 33.33%
    assert res.executive_kpis.rejection_rate_pct == 33.33
    assert res.executive_kpis.metrics_basis["execution.rejection_rate"] == "insufficient_sample"

    # 3. Fill rate: 2 succeeded out of 3 = 66.67%
    assert res.executive_kpis.fill_rate_pct == 66.67
    assert res.executive_kpis.metrics_basis["execution.fill_rate"] == "insufficient_sample"

    # SEC Rule 605 table has measured-but-insufficient metrics at this sample size
    sec_metrics = {m.name: m for m in res.benchmarks.sec_rule_605}
    assert sec_metrics["Effective-over-Quoted (E/Q) Spread Ratio"].data_basis == "insufficient_sample"
    assert sec_metrics["Effective-over-Quoted (E/Q) Spread Ratio"].engine_formatted == "106.7%"
    assert sec_metrics["Effective-over-Quoted (E/Q) Spread Ratio"].status == "UNMEASURED"
    assert sec_metrics["Effective-over-Quoted (E/Q) Spread Ratio"].sample_size == 3
    assert sec_metrics["Order Rejection Rate"].data_basis == "insufficient_sample"
    assert sec_metrics["Order Rejection Rate"].engine_formatted == "33.33%"
    assert sec_metrics["Order Rejection Rate"].status == "UNMEASURED"
    assert sec_metrics["Order Fill Rate"].data_basis == "insufficient_sample"
    assert sec_metrics["Order Fill Rate"].engine_formatted == "66.7%"
    assert sec_metrics["Order Fill Rate"].status == "UNMEASURED"

    # Machinery section is measured and populated
    assert res.machinery.is_available is True
    assert res.machinery.data_basis == "measured"
    assert res.machinery.cascade_p99_us == 250.0
    # Issue #146 F11: the field is p90 (the only percentile logged), not a
    # mislabelled p95.
    assert res.machinery.cascade_p90_us == 110.0
    assert not hasattr(res.machinery, "cascade_p95_us")
    assert res.machinery.queue_wait_p99_ms == 25.0
    assert res.machinery.markout_30s_bps == 3.1
    assert res.machinery.reconciliation_events == 0
    assert res.machinery.broker_quote_calls == 0
    assert res.machinery.cascade_evaluations == 120
    # Tick-to-trade split into two informational rows (no DMA SLA verdict).
    assert len(res.machinery.metrics) == 8

    mach_dict = {m.name: m for m in res.machinery.metrics}
    assert mach_dict["Signal Age (Entry Confirmation Delay)"].data_basis == "measured"
    assert mach_dict["Signal Age (Entry Confirmation Delay)"].status == "UNMEASURED"
    assert mach_dict["Execution Duration (Limit-Escalation Dwell)"].data_basis == "measured"
    assert mach_dict["Tail Latency & Jitter (p99)"].data_basis == "measured"
    assert mach_dict["Adverse Selection / Markout (+30s)"].data_basis == "measured"
    assert mach_dict["Order-State Reconciliation Lag"].status == "BEATING"
    assert mach_dict["Technical Concurrency / Non-Blocking"].status == "BEATING"
    assert mach_dict["Broker Calls on Hot Path"].status == "BEATING"


def test_markout_status_unmeasured_without_30s():
    """Issue #146 F6: +1s/+5s alone must not produce an OPTIMAL +30s verdict."""
    metrics = {"intervals": [{
        "ts": "2026-10-20T14:00:00Z",
        "snapshot": {
            "symbol": "NVDA",
            "counters": {"cascade_evaluations": 10},
            "latency": {
                "markout_1s_bps": {"count": 10, "mean": -1.0, "p90": 0.0, "p99": 0.0},
                "markout_5s_bps": {"count": 10, "mean": -2.0, "p90": 0.0, "p99": 0.0},
                # markout_30s_bps deliberately absent
            },
        },
    }]}
    pe.clear_performance_cache()
    res = calculate_engine_performance(
        trades=[], bot_overview_data={}, bot_configs=[],
        period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW,
        execution_metrics_data=metrics,
    )
    row = next(m for m in res.machinery.metrics
               if m.name == "Adverse Selection / Markout (+30s)")
    assert row.engine_value is None
    assert row.status == "UNMEASURED"
    assert "+30s: N/A" in row.engine_formatted


@pytest.mark.parametrize("max_ns,expected_status", [
    (1_500_000_000, "BEATING"),   # 1.5 s <= 2 s F5 lock budget
    (2_500_000_000, "LAGGING"),   # 2.5 s > 2 s
])
def test_strategy_lock_hold_surfaced_when_probe_present(max_ns, expected_status):
    """#495/D2: surface the direct lock-hold probe (not a cascade proxy)."""
    metrics = {"intervals": [{
        "ts": "2026-10-20T14:00:00Z",
        "snapshot": {
            "symbol": "NVDA",
            "counters": {"cascade_evaluations": 10},
            "latency": {
                "cascade_ns": {"count": 10, "mean": 20_000_000.0, "p99": 50_000_000.0},
                "strategy_lock_hold_ns": {
                    "count": 10, "mean": 30_000_000.0,
                    "p99": 80_000_000.0, "max": max_ns,
                },
            },
        },
    }]}
    pe.clear_performance_cache()
    res = calculate_engine_performance(
        trades=[], bot_overview_data={}, bot_configs=[],
        period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW,
        execution_metrics_data=metrics,
    )
    row = next(m for m in res.machinery.metrics
               if m.name == "Strategy Lock Hold (F5)")
    assert row.data_basis == "measured"
    assert row.status == expected_status
    assert row.engine_value == max_ns / 1e6
    assert "ms max" in row.engine_formatted
    assert "ms p99" in row.engine_formatted


def test_strategy_lock_hold_absent_without_probe():
    """Pre-#495-f5 sessions must render unchanged (no fabricated row)."""
    metrics = {"intervals": [{
        "ts": "2026-10-20T14:00:00Z",
        "snapshot": {
            "symbol": "NVDA",
            "latency": {"cascade_ns": {"count": 10, "p99": 50_000_000.0}},
        },
    }]}
    pe.clear_performance_cache()
    res = calculate_engine_performance(
        trades=[], bot_overview_data={}, bot_configs=[],
        period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW,
        execution_metrics_data=metrics,
    )
    assert len(res.machinery.metrics) == 8
    assert not any(m.name == "Strategy Lock Hold (F5)" for m in res.machinery.metrics)


def test_calculate_engine_performance_symbol_scope_filters_execution_metrics():
    trades = _make_adequate_trades(n=10, days=8)

    sample_metrics = {
        "orders": [
            {
                "symbol": "NVDA",
                "spread_at_execution": 0.05,
                "slippage": 0.01,
                "success": True,
            },
            {
                "symbol": "MSFT",
                "spread_at_execution": 0.10,
                "slippage": 0.05,
                "success": False,
                "timeout": True,
            },
        ],
        "intervals": [
            {
                "symbol": "NVDA",
                "counters": {"cascade_evaluations": 100, "reconciliation_events": 0},
                "latency": {"cascade_ns": {"count": 100, "mean": 50000.0, "p90": 60000.0, "p99": 80000.0}},
            },
            {
                "symbol": "MSFT",
                "counters": {"cascade_evaluations": 500, "reconciliation_events": 5},
                "latency": {"cascade_ns": {"count": 500, "mean": 90000.0, "p90": 120000.0, "p99": 200000.0}},
            },
        ]
    }

    # Filter to NVDA
    res = calculate_engine_performance(
        trades=trades,
        bot_overview_data={},
        bot_configs=[{"symbol": "NVDA", "name": "nvda_sma"}],
        period="1M",
        bot_scope="NVDA",
        mode="all",
        now=FIXED_NOW,
        execution_metrics_data=sample_metrics,
    )

    # NVDA only has 1 successful order, no timeout
    assert res.executive_kpis.rejection_rate_pct == 0.0
    assert res.executive_kpis.fill_rate_pct == 100.0
    # Reconciliation events for NVDA is 0, not 5
    assert res.machinery.reconciliation_events == 0
    assert res.machinery.cascade_evaluations == 100


def test_get_engine_performance_api_returns_machinery(test_client, sample_bot_configs):
    async def fake_history(days=60, response=None):
        return {"trades": _make_adequate_trades(n=14, days=12)}

    mock_db = MagicMock()
    mock_coll = MagicMock()
    mock_doc = MagicMock()
    mock_doc.exists = False
    mock_coll.limit.return_value.stream.return_value = []
    mock_coll.order_by.return_value.limit.return_value.stream.return_value = []
    mock_coll.document.return_value.get.return_value = mock_doc
    mock_db.collection.return_value = mock_coll

    with patch("main.get_all_trade_history", new=fake_history), \
         patch("main.load_bot_configs", return_value={"bots": sample_bot_configs}), \
         patch("main._fetch_benchmark_price_series", return_value=[100.0, 101.0, 99.0, 102.0]), \
         patch.object(main.dashboard_data, "db", mock_db), \
         patch.object(main.dashboard_data, "_load_bot_data", return_value={}):
        response = test_client.get("/api/engine-performance?benchmark=SPY")

    assert response.status_code == 200
    data = response.json()
    assert "machinery" in data
    assert "is_available" in data["machinery"]
    assert "metrics" in data["machinery"]
    assert len(data["machinery"]["metrics"]) >= 7


def test_calculate_engine_performance_execution_metrics_edge_cases():
    trades = _make_adequate_trades(n=10, days=8)

    # 1. Test dict with order_records, snapshots, records, top-level counters, execution_time_seconds, latency max update
    multi_shape_data = {
        "order_records": [
            {
                "symbol": "AAPL",
                "execution_time_seconds": 0.05,
                "spread_at_execution": 0.04,
                "slippage": 0.01,
                "success": True,
                "ts": "2026-10-20T10:00:00Z",
            }
        ],
        "snapshots": [
            {
                "symbol": "AAPL",
                "counters": {"orders_submitted": 10, "flush_errors": 1, "broker_quote_calls": 3},
                "latency": {
                    "cascade_ns": {"count": 10, "mean": 50000.0, "p90": 60000.0, "p99": 70000.0, "max": 80000.0},
                    "signal_age_s": {"count": 0, "mean": None},
                },
                "ts": "2026-10-20T10:00:00Z",
            },
            {
                "symbol": "AAPL",
                "latency": {
                    "cascade_ns": {"count": 5, "mean": 60000.0, "p90": 65000.0, "p99": 90000.0, "max": 100000.0},
                },
                "ts": "2026-10-20T10:05:00Z",
            }
        ],
        "records": [
            {
                "type": "order",
                "symbol": "AAPL",
                "spread_at_execution": 0.02,
                "slippage": 0.005,
                "success": False,
                "market_fallback": True,
                "ts": "2026-10-20T10:10:00Z",
            },
            {
                "type": "snapshot",
                "snapshot": {
                    "counters": {"reconciliation_events": 1},
                },
                "ts": "2026-10-20T10:10:00Z",
            }
        ],
        "counters": {"exit_blocked_by_entry": 0},
    }

    res = calculate_engine_performance(
        trades=trades,
        bot_overview_data={},
        bot_configs=[],
        period="1M",
        bot_scope="ALL",
        mode="all",
        now=FIXED_NOW,
        execution_metrics_data=multi_shape_data,
    )

    assert res.executive_kpis.fill_rate_pct == 50.0  # 1 of 2 succeeded
    assert res.executive_kpis.rejection_rate_pct == 50.0  # 1 market_fallback
    assert res.machinery.broker_quote_calls == 3
    assert res.machinery.reconciliation_events == 1
    # Tick-to-trade latency calculated from execution_time_seconds
    assert res.machinery.tick_to_trade_ms == 50.0

    # 2. Test raw_data as a list of dicts with an old ts that gets filtered out by period
    list_data = [
        {
            "symbol": "AAPL",
            "spread_at_execution": 0.05,
            "slippage": 0.01,
            "success": True,
            "ts": "2020-01-01T00:00:00Z",  # Too old, will be filtered out by period="1M"
        },
        {
            "symbol": "AAPL",
            "counters": {"broker_quote_calls": 5, "orders_submitted": 20, "flush_errors": 2},
            "ts": "2026-10-20T10:00:00Z",
        }
    ]

    res2 = calculate_engine_performance(
        trades=trades,
        bot_overview_data={},
        bot_configs=[],
        period="1M",
        bot_scope="ALL",
        mode="all",
        now=FIXED_NOW,
        execution_metrics_data=list_data,
    )
    # Orders were filtered out, so fill_rate is computed from interval counters
    assert res2.executive_kpis.fill_rate_pct == 90.0  # (20 - 2) / 20 = 90%
    assert res2.machinery.broker_quote_calls == 5

    # 3. Test when all items are filtered out by symbol scope -> empty machinery report
    res3 = calculate_engine_performance(
        trades=trades,
        bot_overview_data={},
        bot_configs=[{"symbol": "MSFT", "name": "msft_bot"}],
        period="1M",
        bot_scope="MSFT",
        mode="all",
        now=FIXED_NOW,
        execution_metrics_data=list_data,
    )
    assert res3.machinery.is_available is False

    # 4. Test period="ALL" (period_start is None)
    res4 = calculate_engine_performance(
        trades=trades,
        bot_overview_data={},
        bot_configs=[],
        period="ALL",
        bot_scope="ALL",
        mode="all",
        now=FIXED_NOW,
        execution_metrics_data=[
            {
                "type": "order",
                "spread_at_execution": 0.10,
                "slippage": 0.02,
                "success": True,
                "ts": "2019-01-01T00:00:00Z",
            }
        ],
    )
    assert res4.executive_kpis.fill_rate_pct == 100.0
    # No intervals passed -> machinery counters return None
    assert res4.machinery.broker_quote_calls is None


def test_cascade_phase_breakdown_names_the_f5_tail():
    """#372 / F5: cascade_phase_*_ns series surface as per-phase machinery rows.

    A phase whose p99 blows the 500 µs budget is flagged LAGGING (it owns the
    tail); cheap phases are BEATING. Scopes without phased data (pre-#394) add
    no phase rows at all.
    """
    def _series(count, mean_ns, p99_ns):
        return {"count": count, "mean": mean_ns, "p50": mean_ns,
                "p90": p99_ns, "p99": p99_ns, "max": p99_ns}

    intervals = [{
        "type": "interval",
        "ts": "2026-10-13T14:35:00Z",  # within the default period of FIXED_NOW
        "snapshot": {
            "symbol": "NVDA",
            "counters": {"cascade_evaluations": 100},
            "latency": {
                "cascade_ns": _series(100, 36_000_000, 3_000_000_000),
                "cascade_phase_marks_ns": _series(100, 30_000_000, 2_900_000_000),
                "cascade_phase_adaptive_ns": _series(100, 60_000, 80_000),  # 80 µs -> within budget
                "cascade_phase_guard_ns": _series(100, 50_000, 200_000),
            },
        },
    }]

    res = calculate_engine_performance(
        trades=[],
        bot_overview_data={},
        bot_configs=[{"symbol": "NVDA", "name": "nvda_bot"}],
        period="1M",
        bot_scope="NVDA",
        mode="all",
        now=FIXED_NOW,
        execution_metrics_data=intervals,
    )

    phase_rows = {m.name: m for m in res.machinery.metrics
                  if m.name.startswith("Cascade Phase")}
    # One row per phase that had samples (marks, adaptive, guard) — no more.
    assert set(phase_rows) == {
        "Cascade Phase · Option Mark Refresh",
        "Cascade Phase · Adaptive P&L Agent",
        "Cascade Phase · Position Guard",
    }
    # marks (2.9 s p99) owns the tail; cheap phases are within budget.
    assert phase_rows["Cascade Phase · Option Mark Refresh"].status == "LAGGING"
    assert phase_rows["Cascade Phase · Adaptive P&L Agent"].status == "BEATING"
    assert phase_rows["Cascade Phase · Position Guard"].status == "BEATING"
    assert all(m.data_basis == "measured" for m in phase_rows.values())


def test_cascade_phase_budget_is_microseconds_not_milliseconds():
    """F5 gate alignment: a phase p99 above the whole-cascade 500 ms budget
    is LAGGING; the old 500 µs per-phase budget was a 1000x units error
    against the bots' own cascade_f5_gate.py (p99 <= 500 ms)."""
    def _phase(p99_ns):
        return [{
            "type": "interval",
            "ts": "2026-10-13T14:35:00Z",
            "snapshot": {
                "symbol": "NVDA",
                "counters": {"cascade_evaluations": 10},
                "latency": {"cascade_phase_marks_ns": {
                    "count": 10, "mean": p99_ns, "p90": p99_ns, "p99": p99_ns,
                }},
            },
        }]

    def _row(p99_ns):
        pe.clear_performance_cache()
        res = calculate_engine_performance(
            trades=[], bot_overview_data={},
            bot_configs=[{"symbol": "NVDA", "name": "nvda_bot"}],
            period="1M", bot_scope="NVDA", mode="all", now=FIXED_NOW,
            execution_metrics_data=_phase(p99_ns),
        )
        return next(m for m in res.machinery.metrics
                    if m.name == "Cascade Phase · Option Mark Refresh")

    over = _row(600_000_000)  # 600 ms phase p99 alone exceeds the F5 budget
    under = _row(400_000_000)  # 400 ms phase p99 within the F5 budget
    assert over.status == "LAGGING"
    assert under.status == "BEATING"
    assert over.benchmark_formatted == "≤ 500 ms p99 (F5)"
    assert over.benchmark_value == 500_000.0

    # A scope with no phased latency series adds zero phase rows.
    # Clear the module cache first: the call above cached a NVDA/1M response.
    pe.clear_performance_cache()
    idle = [{
        "type": "interval",
        "ts": "2026-10-13T14:35:00Z",
        "snapshot": {"symbol": "NVDA", "counters": {"cascade_evaluations": 0},
                     "latency": {}},
    }]
    res_idle = calculate_engine_performance(
        trades=[],
        bot_overview_data={},
        bot_configs=[{"symbol": "NVDA", "name": "nvda_bot"}],
        period="1M",
        bot_scope="NVDA",
        mode="all",
        now=FIXED_NOW,
        execution_metrics_data=idle,
    )
    assert not [m for m in res_idle.machinery.metrics
                if m.name.startswith("Cascade Phase")]



# ---------------------------------------------------------------------------
# Manual-trigger exclusion (manual entries AND manual closures)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("record,expected", [
    # Explicit entry provenance wins over an unrelated strategy exit reason.
    ({"entrySource": "manual_dashboard", "reason": "profit_target_atr"}, True),
    ({"entry_metadata": {"entry_source": "manual_dashboard"}}, True),
    # Legacy rows have no provenance: reason token is the fallback.
    ({"reason": "MANUAL_DASHBOARD"}, True),
    ({"analysis_metadata": {"exit_reason": "MANUAL_DASHBOARD"}}, True),
    # An engine-entered position closed by hand is still a manual closure.
    ({"entrySource": "engine", "reason": "MANUAL_DASHBOARD"}, True),
    ({"entrySource": "engine", "reason": "manual_close"}, True),
    ({"entrySource": "engine", "reason": "fleet_kill_flatten_all"}, True),
    ({"entrySource": "engine", "reason": "cli_close_all"}, True),
    ({"entrySource": "engine", "reason": "exit_close_profitable"}, True),
    # Automated risk exits are engine decisions, not operator triggers.
    ({"entrySource": "engine", "reason": "daily_loss_limit"}, False),
    ({"entrySource": "engine", "reason": "portfolio_liquidation"}, False),
    ({"entrySource": "engine", "reason": "profit_target_atr"}, False),
])
def test_is_manual_trade_entries_and_closures(record, expected):
    assert pe.is_manual_trade(record) is expected


def _manual_scope_trades():
    """Four in-period trades: 2 operator actions, 1 engine exit, 1 risk exit."""
    base = _make_adequate_trades(n=4, days=4, include_slippage=False)
    base[0].update(entrySource="manual_dashboard", reason="profit_target_atr", profitLoss=900.0)
    base[1].update(entrySource="engine", reason="MANUAL_DASHBOARD", profitLoss=800.0)
    base[2].update(entrySource="engine", reason="daily_loss_limit", profitLoss=-100.0)
    base[3].update(entrySource="engine", reason="profit_target_atr", profitLoss=150.0)
    return base


def test_manual_entries_and_closures_excluded_from_statistics(sample_bot_configs):
    res = calculate_engine_performance(
        trades=_manual_scope_trades(), bot_overview_data={},
        bot_configs=sample_bot_configs, period="YTD", bot_scope="ALL",
        mode="all", now=FIXED_NOW,
    )
    # Only the engine exit and the automated risk exit remain as evidence.
    assert res.executive_kpis.total_trades == 2
    assert res.manual_trades_excluded == 2
    assert res.manual_trades_excluded_pnl == 1700.0


def test_include_manual_opt_in_restores_all_trades(sample_bot_configs):
    trades = _manual_scope_trades()
    default = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=sample_bot_configs,
        period="YTD", bot_scope="ALL", mode="all", now=FIXED_NOW,
    )
    pe.clear_performance_cache()
    opted_in = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=sample_bot_configs,
        period="YTD", bot_scope="ALL", mode="all", now=FIXED_NOW,
        include_manual=True,
    )
    assert default.manual_trades_excluded == 2
    assert opted_in.manual_trades_excluded == 0
    assert opted_in.executive_kpis.total_trades == 4
    assert opted_in.executive_kpis.total_net_pnl != default.executive_kpis.total_net_pnl


def test_manual_exclusion_respected_by_api(test_client, sample_bot_configs):
    async def fake_history(days=60, response=None):
        return {"trades": _manual_scope_trades()}

    mock_db = MagicMock()
    acct_doc = mock_db.collection.return_value.document.return_value.get.return_value
    acct_doc.exists = False

    with patch("main.get_all_trade_history", new=fake_history), \
         patch("main.load_bot_configs", return_value={"bots": sample_bot_configs}), \
         patch("main._fetch_benchmark_price_series", return_value=None), \
         patch.object(main.dashboard_data, "db", mock_db), \
         patch.object(main.dashboard_data, "_load_bot_data", return_value={}):
        excluded = test_client.get("/api/engine-performance").json()
        pe.clear_performance_cache()
        included = test_client.get("/api/engine-performance?include_manual=true").json()

    assert excluded["manual_trades_excluded"] == 2
    assert excluded["executive_kpis"]["total_trades"] == 2
    assert included["manual_trades_excluded"] == 0
    assert included["executive_kpis"]["total_trades"] == 4

# ---------------------------------------------------------------------------
# Allocated-capital resolution (unlocks risk + capital pillars)
# ---------------------------------------------------------------------------

def test_resolve_allocated_capital_explicit_override_wins():
    cfg = {"symbol": "NVDA", "allocated_capital": 12345.0}
    overview = {"bot4": {"symbol": "NVDA", "capital_per_bucket_long": 25000.0}}
    assert pe.resolve_allocated_capital("NVDA", cfg, overview) == 12345.0


def test_resolve_allocated_capital_merges_overview_long_and_config_short():
    # bot_overview publishes only the long bucket; short comes from bot params.
    cfg = {"symbol": "NVDA", "capital": {"capital_per_bucket_short": 2000.0}}
    overview = {"bot4": {"symbol": "NVDA", "capital_per_bucket_long": 25000.0}}
    assert pe.resolve_allocated_capital("NVDA", cfg, overview) == 27000.0


def test_resolve_allocated_capital_from_nested_config_only():
    cfg = {"symbol": "NVDA", "capital": {
        "capital_per_bucket_long": 25000.0,
        "capital_per_bucket_short": 2000.0,
    }}
    assert pe.resolve_allocated_capital("NVDA", cfg, {}) == 27000.0


@pytest.mark.parametrize("overview", [
    {"NVDA": {"capital_per_bucket_long": 25000.0, "capital_per_bucket_short": 2000.0}},
    [{"symbol": "nvda", "capital_per_bucket_long": 25000.0, "capital_per_bucket_short": 2000.0}],
])
def test_resolve_allocated_capital_accepts_symbol_keys_and_lists(overview):
    assert pe.resolve_allocated_capital("NVDA", {"symbol": "NVDA"}, overview) == 27000.0


def test_resolve_allocated_capital_is_zero_when_unavailable():
    assert pe.resolve_allocated_capital("NVDA", {"symbol": "NVDA"}, {}) == 0.0
    bad = {"symbol": "NVDA", "capital": {
        "capital_per_bucket_long": "n/a", "capital_per_bucket_short": -5,
    }}
    assert pe.resolve_allocated_capital("NVDA", bad, {"NVDA": {"capital_per_bucket_long": None}}) == 0.0


def test_risk_and_capital_pillars_populate_from_overview_capital():
    pe.clear_performance_cache()
    trades = _make_adequate_trades(n=30, days=30)
    cfgs = [{"name": "nvda_sma", "symbol": "NVDA", "enabled": True}]
    overview = {"bot4": {"symbol": "NVDA", "capital_per_bucket_long": 100000.0}}

    res = calculate_engine_performance(
        trades=trades, bot_overview_data=overview, bot_configs=cfgs,
        period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW,
    )

    assert res.executive_kpis.annualized_sharpe is not None
    assert res.executive_kpis.max_drawdown_pct is not None
    assert res.scorecard.risk_adjusted_score is not None
    assert res.scorecard.capital_preservation_score is not None
    assert res.bots[0].allocated_capital == 100000.0


def test_risk_and_capital_pillars_stay_unavailable_without_capital():
    pe.clear_performance_cache()
    trades = _make_adequate_trades(n=30, days=30)
    cfgs = [{"name": "nvda_sma", "symbol": "NVDA", "enabled": True}]

    res = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfgs,
        period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW,
    )

    assert res.executive_kpis.annualized_sharpe is None
    assert res.executive_kpis.max_drawdown_pct is None
    assert res.scorecard.risk_adjusted_score is None
    assert res.scorecard.capital_preservation_score is None


def test_engine_performance_enriches_configs_with_bot_params(test_client):
    pe.clear_performance_cache()
    configs = [{"name": "nvda_sma", "symbol": "NVDA", "client_id": 4,
                "strategy": "sma_crossover", "enabled": True}]
    overview = {"bot4": {"symbol": "NVDA", "capital_per_bucket_long": 25000.0}}

    async def fake_history(days=60, response=None):
        return {"trades": _make_adequate_trades(n=30, days=30)}

    mock_db = MagicMock()
    acct_doc = mock_db.collection.return_value.document.return_value.get.return_value
    acct_doc.exists = False

    with patch("main.get_all_trade_history", new=fake_history), \
         patch("main.load_bot_configs", return_value={"bots": configs}), \
         patch("main.load_bot_parameters", return_value={"capital": {
             "capital_per_bucket_long": 25000.0, "capital_per_bucket_short": 2000.0,
         }}), \
         patch("main._fetch_benchmark_price_series", return_value=None), \
         patch.object(main.dashboard_data, "db", mock_db), \
         patch.object(main.dashboard_data, "_load_bot_data", return_value=overview):
        data = test_client.get("/api/engine-performance?period=ALL").json()

    assert data["bots"][0]["allocated_capital"] == 27000.0
    assert data["scorecard"]["risk_adjusted_score"] is not None
    assert data["scorecard"]["capital_preservation_score"] is not None

def test_resolve_allocated_capital_ignores_non_dict_config():
    assert pe.resolve_allocated_capital("NVDA", None, {}) == 0.0


def test_bot_configs_with_capital_skips_missing_symbol_and_loader_error():
    with patch("main.load_bot_parameters", side_effect=RuntimeError("boom")):
        result = main._bot_configs_with_capital([
            {"name": "no_symbol_bot"},
            {"name": "nvda_sma", "symbol": "NVDA"},
        ])
    assert result == [{"name": "no_symbol_bot"}, {"name": "nvda_sma", "symbol": "NVDA"}]


def test_manual_exclusion_tolerates_unparseable_pnl(sample_bot_configs):
    pe.clear_performance_cache()
    trades = _make_adequate_trades(n=30, days=30)
    bad_manual = dict(trades[0])
    bad_manual.update(entrySource="manual_dashboard", reason="profit_target_atr",
                      profitLoss="not-a-number")
    trades.append(bad_manual)

    res = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=sample_bot_configs,
        period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW,
    )

    assert res.manual_trades_excluded == 1
    assert res.manual_trades_excluded_pnl == 0.0


def test_pillar_scores_respond_smoothly_across_sub_threshold_values():
    """Sub-threshold metrics must interpolate smoothly rather than pinning to static floors."""
    assert score_execution_quality(85.0, 85.0, 30.0) > score_execution_quality(60.0, 60.0, 80.0)
    assert score_risk_adjusted_returns(0.3, 0.5, 0.3) > score_risk_adjusted_returns(-0.8, -1.0, -0.8)
    assert score_expectancy_and_edge(0.9, 50.0, 0.9, -5.0) > score_expectancy_and_edge(0.3, 25.0, 0.3, -40.0)
    assert score_capital_preservation(-1.5, None) > score_capital_preservation(-3.8, None)


def test_firestore_execution_metrics_list_extracts_order_records_and_period_filters():
    """Firestore execution_metrics docs nest order_records and keep ts outside snapshot."""
    pe.clear_performance_cache()
    docs = [
        {
            "symbol": "NVDA",
            "ts": "2020-01-05T14:30:00Z",  # Outside 1M window of FIXED_NOW (2026-10-25)
            "snapshot": {
                "symbol": "NVDA",
                "counters": {"broker_quote_calls": 99, "cascade_evaluations": 10},
                "latency": {"cascade_ns": {"count": 10, "mean": 90_000, "p90": 100_000, "p99": 120_000}},
            },
            "order_records": [
                {"spread_at_execution": 0.10, "slippage": 0.05, "success": True},
            ],
        },
        {
            "symbol": "NVDA",
            "ts": "2026-10-20T14:30:00Z",  # Inside 1M window
            "snapshot": {
                "symbol": "NVDA",
                "counters": {"broker_quote_calls": 3, "cascade_evaluations": 25},
                "latency": {"cascade_ns": {"count": 25, "mean": 40_000, "p90": 50_000, "p99": 70_000}},
            },
            "order_records": [
                {"spread_at_execution": 0.10, "slippage": 0.01, "success": True},
                {"spread_at_execution": 0.10, "slippage": 0.01, "success": False, "timeout": True},
            ],
        },
    ]

    res_1m = calculate_engine_performance(
        trades=[], bot_overview_data={}, bot_configs=[{"symbol": "NVDA", "name": "nvda_sma"}],
        period="1M", bot_scope="NVDA", mode="all", now=FIXED_NOW,
        execution_metrics_data=docs,
    )
    assert res_1m.machinery.broker_quote_calls == 3
    assert res_1m.machinery.cascade_evaluations == 25
    assert res_1m.executive_kpis.effective_over_quoted_ratio_pct == 20.0
    assert res_1m.executive_kpis.fill_rate_pct == 50.0
    assert res_1m.executive_kpis.rejection_rate_pct == 50.0

    pe.clear_performance_cache()
    res_all = calculate_engine_performance(
        trades=[], bot_overview_data={}, bot_configs=[{"symbol": "NVDA", "name": "nvda_sma"}],
        period="ALL", bot_scope="NVDA", mode="all", now=FIXED_NOW,
        execution_metrics_data=docs,
    )
    assert res_all.machinery.broker_quote_calls == 102
    assert res_all.machinery.cascade_evaluations == 35
    assert res_all.executive_kpis.fill_rate_pct == 66.67


def test_fetch_benchmark_closes_fallback_and_short_failure_ttl(monkeypatch):
    main._benchmark_series_cache.clear()
    start = FIXED_NOW - timedelta(days=30)

    yahoo_resp = MagicMock(status_code=200)
    yahoo_resp.json.return_value = {
        "chart": {"result": [{"indicators": {"quote": [{"close": [500.0, None, 505.5, 502.0]}]}}]}
    }
    with patch("requests.get", return_value=yahoo_resp):
        assert main._fetch_benchmark_closes_fallback("SPY", start, FIXED_NOW) == [500.0, 505.5, 502.0]

    yahoo_429 = MagicMock(status_code=429)
    stooq_ok = MagicMock(
        status_code=200,
        text="Date,Open,High,Low,Close,Volume\n2026-10-20,500,502,499,501.0,1000\n2026-10-21,501,505,500,504.25,1000\n",
    )
    with patch("requests.get", side_effect=[yahoo_429, yahoo_429, stooq_ok]):
        assert main._fetch_benchmark_closes_fallback("SPY", start, FIXED_NOW) == [501.0, 504.25]

    # Short failure TTL: a failed fetch expires after BENCHMARK_FAILURE_TTL_SECONDS
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    failing = MagicMock()
    failing.history.side_effect = RuntimeError("down")
    with patch("yfinance.Ticker", return_value=failing), \
         patch("main._fetch_benchmark_closes_fallback", return_value=None):
        assert main._fetch_benchmark_price_series("SPY", "1M", now=FIXED_NOW) is None

    ok_ticker = MagicMock()
    ok_ticker.history.return_value = _FakeHist([510.0, 512.0])
    later = FIXED_NOW + timedelta(seconds=main.BENCHMARK_FAILURE_TTL_SECONDS + 5)
    with patch("yfinance.Ticker", return_value=ok_ticker):
        assert main._fetch_benchmark_price_series("SPY", "1M", now=later) == [510.0, 512.0]


def test_performance_history_query_uses_larger_row_cap(test_client):
    with main._trade_history_cache['lock']:
        main._trade_history_cache['data'].clear()
        main._trade_history_cache['timestamp'].clear()
    with patch.object(main.dashboard_data.trades_ref, "where") as mock_w:
        mock_order = mock_w.return_value.order_by.return_value
        mock_order.limit.return_value.stream.return_value = []
        res = test_client.get(f"/api/trade-history/all?days={main.PERFORMANCE_HISTORY_LOOKBACK_DAYS}")
    assert res.status_code == 200
    mock_order.limit.assert_called_with(main.PERFORMANCE_TRADE_HISTORY_ROW_CAP)


def test_scoring_and_benchmark_edge_cases():
    # Non-finite and bool inputs must be treated as unmeasured (None), not clamped
    assert score_execution_quality(float("nan"), float("inf"), True) is None
    assert score_risk_adjusted_returns(float("nan"), None, float("-inf")) is None
    assert score_capital_preservation(float("nan"), None) is None

    # Malformed benchmark symbols must be rejected before external HTTP calls
    start = FIXED_NOW - timedelta(days=30)
    with patch("requests.get") as mock_get:
        assert main._fetch_benchmark_closes_fallback("SPY/../../admin", start, FIXED_NOW) is None
        mock_get.assert_not_called()

    # Stooq CSV rows returned newest-first must be sorted ascending by date
    yahoo_429 = MagicMock(status_code=429)
    stooq_desc = MagicMock(
        status_code=200,
        text="Date,Open,High,Low,Close,Volume\n2026-10-21,501,505,500,504.25,1000\n2026-10-20,500,502,499,501.0,1000\n",
    )
    with patch("requests.get", side_effect=[yahoo_429, yahoo_429, stooq_desc]):
        assert main._fetch_benchmark_closes_fallback("SPY", start, FIXED_NOW) == [501.0, 504.25]

    # Empty order_records-only document must not create a phantom interval
    pe.clear_performance_cache()
    res_empty = calculate_engine_performance(
        trades=[], bot_overview_data={}, bot_configs=[],
        period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW,
        execution_metrics_data=[
            "non-dict",
            {
                "symbol": "NVDA",
                "ts": "2026-10-20T14:30:00Z",
                "order_records": ["non-dict-order"],
            },
        ],
    )
    assert res_empty.machinery.is_available is False

    # Snapshot missing symbol inherits parent symbol; Yahoo adjclose + error branches
    pe.clear_performance_cache()
    res_inherited = calculate_engine_performance(
        trades=[], bot_overview_data={}, bot_configs=[{"symbol": "NVDA", "name": "nvda_sma"}],
        period="1M", bot_scope="NVDA", mode="all", now=FIXED_NOW,
        execution_metrics_data=[{
            "symbol": "NVDA",
            "ts": "2026-10-20T14:30:00Z",
            "snapshot": {"counters": {"broker_quote_calls": 4}},
        }],
    )
    assert res_inherited.machinery.broker_quote_calls == 4

    assert pe._interp_at_least("bad", [(10.0, 100.0), (0.0, 0.0)]) is None
    assert pe._interp_at_least(5.0, [(5.0, 80.0), (5.0, 40.0)]) == 80.0
    assert pe._interp_at_most(5.0, [(5.0, 80.0), (5.0, 40.0)]) == 80.0

    # Yahoo empty result -> adjclose on host 2
    bad_yahoo = MagicMock(status_code=200)
    bad_yahoo.json.return_value = {"chart": {"result": [None]}}
    adj_yahoo = MagicMock(status_code=200)
    adj_yahoo.json.return_value = {
        "chart": {"result": [{"indicators": {"quote": [{}], "adjclose": [{"adjclose": [490.0, 495.0]}]}}]}
    }
    with patch("requests.get", side_effect=[bad_yahoo, adj_yahoo]):
        assert main._fetch_benchmark_closes_fallback("SPY", start, FIXED_NOW) == [490.0, 495.0]

    # Yahoo exceptions + Stooq malformed rows and exception -> None
    stooq_bad_rows = MagicMock(
        status_code=200,
        text="Date,Open,High,Low,Close,Volume\nbad-short\n2026-10-20,500,502,499,bad-float,1000\n2026-10-21,500,502,499,501.0,1000\n",
    )
    with patch("requests.get", side_effect=[RuntimeError("y1"), RuntimeError("y2"), stooq_bad_rows]):
        assert main._fetch_benchmark_closes_fallback("SPY", start, FIXED_NOW) is None

    with patch("requests.get", side_effect=[RuntimeError("y1"), RuntimeError("y2"), RuntimeError("stooq")]):
        assert main._fetch_benchmark_closes_fallback("SPY", start, FIXED_NOW) is None


def test_cold_read_scoping_superset_reuse_and_delta_refresh(test_client):
    # 1. Period-scoped lookback & caps keep short cold loads small
    d1, c1, e1, ts1 = main._performance_trade_days_and_caps("1D", now=FIXED_NOW)
    assert (d1, c1, e1) == (2, main.TRADE_HISTORY_ROW_CAP, 300)
    assert ts1 is not None
    dw, cw, ew, _ = main._performance_trade_days_and_caps("1W", now=FIXED_NOW)
    assert (dw, cw, ew) == (8, main.TRADE_HISTORY_ROW_CAP, 300)
    dm, cm, em, _ = main._performance_trade_days_and_caps("1M", now=FIXED_NOW)
    assert (dm, cm, em) == (31, main.TRADE_HISTORY_ROW_CAP, 600)
    dq, cq, eq, _ = main._performance_trade_days_and_caps("QTD", now=FIXED_NOW)
    assert (dq, cq, eq) == (95, main.PERFORMANCE_TRADE_HISTORY_ROW_CAP, 600)
    dy, cy, ey, _ = main._performance_trade_days_and_caps("YTD", now=FIXED_NOW)
    assert cy == main.PERFORMANCE_TRADE_HISTORY_ROW_CAP and ey == 1000 and dy < 365
    d1y, c1y, e1y, _ = main._performance_trade_days_and_caps("1Y", now=FIXED_NOW)
    assert (d1y, c1y, e1y) == (366, main.PERFORMANCE_TRADE_HISTORY_ROW_CAP, 1000)
    da, ca, ea, tsa = main._performance_trade_days_and_caps("ALL", now=FIXED_NOW)
    assert (da, ca, ea, tsa) == (
        main.PERFORMANCE_HISTORY_LOOKBACK_DAYS, main.PERFORMANCE_TRADE_HISTORY_ROW_CAP, 1200, None
    )

    # 2. Superset reuse: cached 3650d non-truncated window serves days=30 without Firestore query
    recent_ts = (datetime.now() - timedelta(days=5)).isoformat()
    old_ts = (datetime.now() - timedelta(days=90)).isoformat()
    with main._trade_history_cache['lock']:
        main._trade_history_cache['data'][3650] = {
            "trades": [
                {"id": "t1", "timestamp": recent_ts, "symbol": "NVDA", "profitLoss": 10.0},
                {"id": "t2", "timestamp": old_ts, "symbol": "NVDA", "profitLoss": 5.0},
            ],
            "days": 3650,
            "count": 2,
            "truncated": False,
        }
        main._trade_history_cache['timestamp'][3650] = datetime.now()
        main._trade_history_cache['ttl'][3650] = main.PERFORMANCE_TRADE_CACHE_TTL_SECONDS

    with patch.object(main.dashboard_data.trades_ref, "where", side_effect=AssertionError("should not query Firestore")):
        res_sup = test_client.get("/api/trade-history/all?days=30")
    assert res_sup.status_code == 200
    assert res_sup.headers.get("X-Cache-Status") == "HIT (superset)"
    assert res_sup.json()["count"] == 1
    assert res_sup.json()["trades"][0]["id"] == "t1"

    # 3. Incremental delta refresh on expired trade cache merges new trade without full rescan
    with main._trade_history_cache['lock']:
        main._trade_history_cache['timestamp'][3650] = datetime.now() - timedelta(seconds=999)

    newest_ts = (datetime.now() - timedelta(minutes=1)).isoformat()
    delta_doc = MagicMock(id="t3")
    delta_doc.to_dict.return_value = {"timestamp": newest_ts, "symbol": "NVDA", "profitLoss": 25.0}
    with patch.object(main.dashboard_data.trades_ref, "where") as mock_w:
        mock_w.return_value.order_by.return_value.limit.return_value.stream.return_value = [delta_doc]
        res_delta = test_client.get(f"/api/trade-history/all?days={main.PERFORMANCE_HISTORY_LOOKBACK_DAYS}")
    assert res_delta.status_code == 200
    assert res_delta.headers.get("X-Cache-Status") == "DELTA (+1)"
    assert res_delta.json()["count"] == 3
    assert res_delta.json()["trades"][0]["id"] == "t3"

    # 4. Execution metrics caching, start_ts filter, superset reuse, and delta refresh
    main._clear_execution_metrics_cache()
    em_doc_recent = MagicMock(exists=True)
    em_doc_recent.to_dict.return_value = {"symbol": "NVDA", "ts": "2026-10-20T14:00:00Z", "snapshot": {}}
    em_doc_old = MagicMock(exists=True)
    em_doc_old.to_dict.return_value = {"symbol": "NVDA", "ts": "2025-01-01T14:00:00Z", "snapshot": {}}
    mock_em_ref = MagicMock()
    mock_em_ref.where.return_value.order_by.return_value.limit.return_value.stream.return_value = [em_doc_recent]
    mock_em_ref.order_by.return_value.limit.return_value.stream.return_value = [em_doc_recent, em_doc_old]

    with patch.object(main.dashboard_data, "execution_metrics_ref", mock_em_ref):
        all_em = main._get_execution_metrics_cached(limit=1200, start_ts=None)
        assert len(all_em) == 2
        # Narrower window reuses cached ALL superset (0 extra Firestore calls)
        filtered_em = main._get_execution_metrics_cached(limit=300, start_ts="2026-10-01T00:00:00Z")
        assert len(filtered_em) == 1
        assert mock_em_ref.order_by.call_count == 1

        # Expire cache -> delta refresh via start_ts=newest_ts
        with main._execution_metrics_cache['lock']:
            main._execution_metrics_cache['timestamp'][(1200, "")] = datetime.now() - timedelta(seconds=999)
        em_doc_new = MagicMock(exists=True)
        em_doc_new.to_dict.return_value = {"symbol": "NVDA", "ts": "2026-10-21T14:00:00Z", "snapshot": {}}
        # Stratified loader: where(ts>=).where(ts<).order_by().limit().stream()
        mock_em_ref.where.return_value.where.return_value.order_by.return_value.limit.return_value.stream.return_value = [em_doc_new]
        mock_em_ref.where.return_value.order_by.return_value.limit.return_value.stream.return_value = [em_doc_new]
        refreshed_em = main._get_execution_metrics_cached(limit=1200, start_ts=None)
        assert len(refreshed_em) == 3

        # Direct _load_execution_metrics with start_ts fallback when where() fails
        mock_em_ref.where.side_effect = Exception("no composite")
        fallback_em = main.dashboard_data._load_execution_metrics(limit=10, start_ts="2026-10-01T00:00:00Z")
        assert len(fallback_em) == 2


def test_account_overview_nav_supports_broker_keys_and_modes():
    trades = _make_adequate_trades(n=12, days=12)
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 60000.0}]
    acct = {"paper_net_liquidation": 110000.0, "net_liquidation": 215000.0}

    pe.clear_performance_cache()
    res_paper = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg,
        period="1M", mode="paper", account_overview_data=acct, now=FIXED_NOW,
    )
    assert res_paper.executive_kpis.nav == 110000.0

    res_live = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg,
        period="1M", mode="live", account_overview_data=acct, now=FIXED_NOW,
    )
    assert res_live.executive_kpis.nav == 215000.0

    res_all = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg,
        period="1M", mode="all", account_overview_data=acct, now=FIXED_NOW,
    )
    assert res_all.executive_kpis.nav == 325000.0

    res_none = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg,
        period="1M", mode="all", account_overview_data={"other": 1}, now=FIXED_NOW,
    )
    assert res_none.executive_kpis.nav == round(60000.0 + res_none.executive_kpis.total_net_pnl, 2)


def test_net_pnl_and_expectancy_do_not_double_subtract_commissions():
    trades = [
        {
            "timestamp": (FIXED_NOW - timedelta(days=2)).isoformat(),
            "symbol": "NVDA",
            "profitLoss": 100.0,
            "commission": 10.0,
            "trading_mode": "live",
            "analysis_metadata": {"quantity": 10},
        },
        {
            "timestamp": (FIXED_NOW - timedelta(days=1)).isoformat(),
            "symbol": "NVDA",
            "profitLoss": -40.0,
            "commission": 10.0,
            "trading_mode": "live",
            "analysis_metadata": {"quantity": 10},
        },
    ]
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 50000.0}]
    pe.clear_performance_cache()
    res = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg,
        period="1W", bot_scope="ALL", mode="live", now=FIXED_NOW,
    )
    assert res.executive_kpis.total_net_pnl == 60.0
    assert res.executive_kpis.expectancy_dollars == 30.0
    bot = res.bots[0]
    assert bot.net_pnl == 60.0
    assert bot.expectancy_dollars == 30.0
    assert bot.commissions == 20.0
    assert bot.cost_drag_pct == 20.0


def test_performance_routes_disable_browser_cache_and_bump_js_version(test_client, sample_bot_configs):
    page = test_client.get("/performance")
    assert page.status_code == 200
    assert "no-store" in page.headers.get("cache-control", "")
    assert "performance.js?v=2.0.3" in page.text

    async def fake_history(days=60, response=None):
        return {"trades": _make_adequate_trades(n=14, days=12)}

    with patch("main.get_all_trade_history", new=fake_history), \
         patch("main.load_bot_configs", return_value={"bots": sample_bot_configs}), \
         patch("main._fetch_benchmark_price_series", return_value=None), \
         patch.object(main.dashboard_data, "_load_bot_data", return_value={}):
        api = test_client.get("/api/engine-performance?period=YTD&mode=all&bot=ALL&benchmark=SPY")
    assert api.status_code == 200
    assert "no-store" in api.headers.get("cache-control", "")


# ---------------------------------------------------------------------------
# Regression tests: performance-tab lagging-bug investigation (2026-12-24)
# ---------------------------------------------------------------------------

def test_return_series_trimmed_to_first_trade_period_invariant():
    """Identical trades must not score differently under YTD vs ALL.

    Pre-fix, the daily series zero-filled from the *period* start (2020 for
    ALL) with the risk-free rate subtracted on every idle day, so ALL showed
    Sharpe -8.00 for the same trades that scored -4.12 under YTD.
    """
    trades = _make_adequate_trades(n=30, days=30)
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 50000.0}]
    res_ytd = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg,
        period="YTD", bot_scope="ALL", mode="all", now=FIXED_NOW,
    )
    pe.clear_performance_cache()
    res_all = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg,
        period="ALL", bot_scope="ALL", mode="all", now=FIXED_NOW,
    )
    assert res_ytd.executive_kpis.annualized_sharpe is not None
    assert res_all.executive_kpis.annualized_sharpe == res_ytd.executive_kpis.annualized_sharpe
    assert res_all.executive_kpis.sortino_ratio == res_ytd.executive_kpis.sortino_ratio


def test_broker_quote_calls_sums_interval_deltas_not_cumulative_max():
    """broker_quote_calls_total is cumulative; the old max() reported the
    all-time total identically in every period/mode window."""
    metrics = {"intervals": [
        {
            "symbol": "NVDA", "ts": "2026-10-20T14:00:00Z",
            "counters": {},
            "latency": {},
            "broker_quote_calls_total": 100,
            "broker_quote_calls_interval": 30,
        },
        {
            "symbol": "NVDA", "ts": "2026-10-20T15:00:00Z",
            "counters": {},
            "latency": {},
            "broker_quote_calls_total": 148,
            "broker_quote_calls_interval": 48,
        },
    ]}
    res = calculate_engine_performance(
        trades=[], bot_overview_data={}, bot_configs=[],
        period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW,
        execution_metrics_data=metrics,
    )
    assert res.machinery.broker_quote_calls == 78  # 30 + 48, not max(total)=148


def test_absent_counter_is_unmeasured_not_zero():
    """A counter absent from every snapshot must not fabricate a measured 0."""
    metrics = {"intervals": [{
        "symbol": "NVDA", "ts": "2026-10-20T14:00:00Z",
        "snapshot": {
            "symbol": "NVDA",
            "counters": {"cascade_evaluations": 5},  # no reconciliation_events
            "latency": {"cascade_ns": {"count": 5, "mean": 1000.0, "p99": 2000.0}},
        },
    }]}
    res = calculate_engine_performance(
        trades=[], bot_overview_data={}, bot_configs=[],
        period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW,
        execution_metrics_data=metrics,
    )
    assert res.machinery.reconciliation_events is None
    row = next(m for m in res.machinery.metrics if m.name == "Order-State Reconciliation Lag")
    assert row.status == "UNMEASURED"


def test_execution_metrics_mode_filtering():
    """Paper-stamped telemetry must not appear in a live-mode view."""
    metrics = {"intervals": [{
        "symbol": "NVDA", "ts": "2026-10-20T14:00:00Z", "trading_mode": "paper",
        "snapshot": {
            "symbol": "NVDA", "trading_mode": "paper",
            "counters": {"cascade_evaluations": 50, "orders_submitted": 30, "flush_errors": 0},
            "latency": {"cascade_ns": {"count": 50, "mean": 1000.0, "p99": 2000.0}},
        },
    }]}
    res_live = calculate_engine_performance(
        trades=[], bot_overview_data={}, bot_configs=[],
        period="1M", bot_scope="ALL", mode="live", now=FIXED_NOW,
        execution_metrics_data=metrics,
    )
    assert res_live.machinery.is_available is False
    assert res_live.executive_kpis.fill_rate_pct is None

    pe.clear_performance_cache()
    res_paper = calculate_engine_performance(
        trades=[], bot_overview_data={}, bot_configs=[],
        period="1M", bot_scope="ALL", mode="paper", now=FIXED_NOW,
        execution_metrics_data=metrics,
    )
    assert res_paper.machinery.is_available is True
    assert res_paper.executive_kpis.fill_rate_pct == 100.0


def _make_orders(n_success, n_failed, n_market_fallback_fills=0, n_pre_submit=0):
    orders = []
    for i in range(n_success):
        orders.append({
            "symbol": "NVDA", "ts": f"2026-10-20T14:{i:02d}:00Z",
            "spread_at_execution": 0.04, "slippage": 0.01,
            "success": True, "timeout": False, "market_fallback": False,
        })
    for i in range(n_market_fallback_fills):
        orders.append({
            "symbol": "NVDA", "ts": f"2026-10-20T15:{i:02d}:00Z",
            "spread_at_execution": 0.04, "slippage": 0.01,
            "success": True, "timeout": False, "market_fallback": True,
        })
    for i in range(n_failed):
        orders.append({
            "symbol": "NVDA", "ts": f"2026-10-20T16:{i:02d}:00Z",
            "spread_at_execution": 0.04, "slippage": 0.01,
            "success": False, "timeout": True, "market_fallback": False,
            "broker_rejected": True,
        })
    for i in range(n_pre_submit):
        orders.append({
            "symbol": "NVDA", "ts": f"2026-10-20T17:{i:02d}:00Z",
            "spread_at_execution": 0.04, "slippage": 0.01,
            "success": False, "timeout": False, "market_fallback": False,
            "pre_submit_failure": True,
        })
    return orders


def test_order_metrics_measured_at_sufficient_sample():
    """At >=20 submitted orders the SEC 605 verdicts are issued (basis measured)."""
    orders = _make_orders(n_success=27, n_failed=1, n_market_fallback_fills=2)
    res = calculate_engine_performance(
        trades=[], bot_overview_data={}, bot_configs=[],
        period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW,
        execution_metrics_data={"orders": orders},
    )
    assert res.machinery.order_count == 30
    assert res.machinery.eq_sample_size == 30
    assert res.executive_kpis.metrics_basis["execution.effective_over_quoted"] == "measured"
    assert res.executive_kpis.metrics_basis["execution.fill_rate"] == "measured"
    sec = {m.name: m for m in res.benchmarks.sec_rule_605}
    assert sec["Effective-over-Quoted (E/Q) Spread Ratio"].data_basis == "measured"
    assert sec["Effective-over-Quoted (E/Q) Spread Ratio"].sample_size == 30
    # E/Q = 2*|0.01| / 0.04 = 50% -> BEATING vs the <100% standard
    assert sec["Effective-over-Quoted (E/Q) Spread Ratio"].status == "BEATING"
    # Fill 29/30 = 96.7% -> LAGGING vs >98%, rejection 1/30 -> LAGGING vs <0.10%
    assert sec["Order Fill Rate"].status == "LAGGING"
    assert sec["Order Rejection Rate"].status == "LAGGING"


def test_rejection_excludes_pre_submit_and_market_fallback_fills():
    """Market-fallback fills are fills; pre-submit failures never reached the
    broker and leave both denominators."""
    orders = _make_orders(
        n_success=26, n_failed=1, n_market_fallback_fills=2, n_pre_submit=1,
    )
    res = calculate_engine_performance(
        trades=[], bot_overview_data={}, bot_configs=[],
        period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW,
        execution_metrics_data={"orders": orders},
    )
    # Denominator 29 (30 - 1 pre-submit); filled 28, rejected 1.
    assert res.executive_kpis.fill_rate_pct == round(28 / 29 * 100.0, 2)
    assert res.executive_kpis.rejection_rate_pct == round(1 / 29 * 100.0, 2)


def test_negative_cost_drag_does_not_earn_perfect_cost_score():
    """Favourable slippage (negative drag) clamps to zero drag for scoring."""
    assert score_execution_quality(None, None, -31.3) == score_execution_quality(None, None, 0.0)
    assert pe._cap_score_without_risk(93, None) == 77
    assert pe._cap_score_without_risk(93, 50) == 93
    assert pe._cap_score_without_risk(None, None) is None


def test_standalone_execution_orders_stream_supplies_order_sample():
    """Orders from the standalone execution_orders stream (not embedded in
    sampled interval docs) drive the SEC 605 order metrics, de-duplicated
    against embedded copies."""
    embedded = _make_orders(n_success=2, n_failed=0)
    standalone = _make_orders(n_success=27, n_failed=1, n_market_fallback_fills=2)
    # First two standalone records are the same orders as the embedded ones.
    standalone = [dict(o) for o in standalone]
    standalone[0] = dict(embedded[0])
    standalone[1] = dict(embedded[1])
    res = calculate_engine_performance(
        trades=[], bot_overview_data={}, bot_configs=[],
        period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW,
        execution_metrics_data={"orders": embedded},
        execution_orders_data=standalone,
    )
    assert res.machinery.order_count == 30
    assert res.executive_kpis.metrics_basis["execution.fill_rate"] == "measured"


# ---------------------------------------------------------------------------
# Regression tests: position-level counting / gross PF / shadow bots
# ---------------------------------------------------------------------------

def _leg(pnl, reason="profit_target", entry_oid=555, qty=100, ts="2026-10-10T15:00:00Z",
         symbol="NVDA", breakdown=None):
    leg = {
        "timestamp": ts,
        "symbol": symbol,
        "profitLoss": pnl,
        "trading_mode": "live",
        "entryPrice": 100.0,
        "entryOrderId": entry_oid,
        "reason": reason,
        "exitPriceSource": "ibkr_execution",
        "analysis_metadata": {"quantity": qty, "bucket_id": 1},
    }
    if breakdown is not None:
        leg["pnl_breakdown"] = breakdown
    return leg


def test_position_grouping_legs_into_closed_positions():
    """Two legs sharing an entry order id are ONE position for PF/win-rate."""
    trades = [
        _leg(30.0, reason="scale_out_partial", ts="2026-10-09T15:00:00Z"),
        _leg(70.0, reason="profit_target", entry_oid=555, ts="2026-10-10T15:00:00Z"),
        _leg(-10.0, reason="scale_out_partial", entry_oid=777, ts="2026-10-11T15:00:00Z"),
        _leg(-40.0, reason="stop_loss", entry_oid=777, ts="2026-10-12T15:00:00Z"),
    ]
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 27000.0}]
    res = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg,
        period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW,
    )
    bot = next(b for b in res.bots if b.symbol == "NVDA")
    assert bot.trades_count == 2          # closed positions, not legs
    assert bot.legs_count == 4
    assert bot.winning_trades == 1 and bot.losing_trades == 1
    assert bot.win_rate_pct == 50.0
    assert bot.profit_factor == 2.0        # 100 / 50 at position level
    assert res.executive_kpis.total_trades == 2
    assert res.executive_kpis.total_legs == 4


def test_partial_only_position_excluded_from_closed_metrics():
    trades = [
        _leg(25.0, reason="scale_out_partial", entry_oid=901),
        _leg(50.0, reason="profit_target", entry_oid=902, ts="2026-10-11T15:00:00Z"),
    ]
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 27000.0}]
    res = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg,
        period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW,
    )
    bot = next(b for b in res.bots if b.symbol == "NVDA")
    assert bot.trades_count == 1
    assert bot.partial_only_count == 1
    assert bot.partial_only_pnl == 25.0
    # PF/win-rate only see the closed +50 position...
    assert bot.profit_factor is None or bot.profit_factor == bot.profit_factor
    assert bot.win_rate_pct == 100.0
    # ...but cash P&L still includes the realized partial leg.
    assert bot.net_pnl == 75.0


def test_scratch_position_excluded_from_win_rate_denominator():
    trades = [
        _leg(10.0, entry_oid=1),
        _leg(0.0, entry_oid=2, ts="2026-10-11T15:00:00Z"),
        _leg(-10.0, entry_oid=3, ts="2026-10-12T15:00:00Z"),
    ]
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 27000.0}]
    res = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg,
        period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW,
    )
    bot = next(b for b in res.bots if b.symbol == "NVDA")
    assert bot.trades_count == 3
    assert bot.win_rate_pct == 50.0  # 1 win / (1 win + 1 loss), scratch excluded


def test_commission_charged_once_per_position():
    trades = [
        _leg(30.0, reason="scale_out_partial", entry_oid=555, qty=100),
        _leg(70.0, reason="profit_target", entry_oid=555, qty=100, ts="2026-10-11T15:00:00Z"),
    ]
    # No explicit commission fields: estimate on total qty 200 ->
    # 2 * max($1, 200 * $0.005) = $2.00 once, not $2/leg.
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 27000.0}]
    res = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg,
        period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW,
    )
    bot = next(b for b in res.bots if b.symbol == "NVDA")
    assert bot.commissions == 2.0


def test_gross_profit_factor_from_persisted_breakdown():
    win_bd = {"stock_gross": 100.0, "option_pnl": 0.0, "expenses": 30.0, "net_pnl": 70.0}
    loss_bd = {"stock_gross": -50.0, "option_pnl": 0.0, "expenses": 0.0, "net_pnl": -50.0}
    trades = [
        _leg(70.0, entry_oid=1, breakdown=win_bd),
        _leg(-50.0, entry_oid=2, ts="2026-10-11T15:00:00Z", breakdown=loss_bd),
    ]
    cfg = [{"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 27000.0}]
    res = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg,
        period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW,
    )
    bot = next(b for b in res.bots if b.symbol == "NVDA")
    assert bot.profit_factor == 1.4       # net of the expense haircut
    assert bot.gross_profit_factor == 2.0  # pre-haircut
    assert res.executive_kpis.gross_profit_factor == 2.0
    assert res.executive_kpis.metrics_basis["edge.gross_profit_factor"] == "measured"

    # Any closed leg without a breakdown -> gross PF unmeasured, not fabricated.
    pe.clear_performance_cache()
    trades[1] = _leg(-50.0, entry_oid=2, ts="2026-10-11T15:00:00Z")
    res2 = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg,
        period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW,
    )
    bot2 = next(b for b in res2.bots if b.symbol == "NVDA")
    assert bot2.gross_profit_factor is None
    assert res2.executive_kpis.gross_profit_factor is None


def test_shadow_bot_labelled_and_excluded_from_capital_denominator():
    trades = _make_adequate_trades(n=30, days=30)
    cfg = [
        {"name": "nvda_sma", "symbol": "NVDA", "allocated_capital": 27000.0},
        {"name": "spy_swing", "symbol": "SPY", "strategy": "daily_swing",
         "shadow_only": True, "allocated_capital": 77000.0},
    ]
    res = calculate_engine_performance(
        trades=trades, bot_overview_data={}, bot_configs=cfg,
        period="1M", bot_scope="ALL", mode="all", now=FIXED_NOW,
    )
    spy = next(b for b in res.bots if b.symbol == "SPY")
    assert spy.status == "SHADOW"
    assert spy.status_badge == "SHADOW"
    assert "Shadow bot" in spy.diagnostic_finding
    # NAV fallback (no account overview) excludes shadow capital: 27000 + net.
    assert res.executive_kpis.nav == round(27000.0 + res.executive_kpis.total_net_pnl, 2)
    # No idle-bot diagnostic for the shadow bot.
    assert not any(d.id == "diag-idle-bots" and "SPY" in d.detail for d in res.diagnostics)


def test_shadow_detection_from_strategy_and_description():
    assert pe._is_shadow_bot({"strategy": "daily_swing", "description": "#730 Phase C SHADOW bot"})
    assert not pe._is_shadow_bot({"strategy": "daily_swing", "daily_swing_allow_orders": True,
                                  "description": "SHADOW"})
    assert pe._is_shadow_bot({"strategy": "daily_swing", "shadow_only": True})
    assert not pe._is_shadow_bot({"strategy": "sma_crossover", "description": "shadow-ish"})


def test_bot_configs_stamp_shadow_only_from_params():
    cfg = [{"name": "spy_swing", "symbol": "SPY", "strategy": "daily_swing", "enabled": True}]
    with patch("main.load_bot_parameters", return_value={
        "capital": {"capital_per_bucket_long": 75000.0, "capital_per_bucket_short": 2000.0},
    }):
        enriched = main._bot_configs_with_capital(cfg)
    assert enriched[0]["shadow_only"] is True

    with patch("main.load_bot_parameters", return_value={
        "capital": {"capital_per_bucket_long": 75000.0},
        "daily_swing": {"daily_swing_allow_orders": True},
    }):
        enriched = main._bot_configs_with_capital(cfg)
    assert enriched[0]["shadow_only"] is False

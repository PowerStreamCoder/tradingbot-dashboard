"""#594 coverage-buffer tests: deterministic coverage for error/edge branches
that were previously uncovered (or only covered nondeterministically under
xdist scheduling), restoring a safety margin above the 98% gate
(deploy run 49562155929 failed at 97.79% despite all tests passing).
"""

from __future__ import annotations

import os
import sys
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

UTC = timezone.utc


# ---------------------------------------------------------------------------
# Minimal Firestore fakes
# ---------------------------------------------------------------------------

class _FakeDoc:
    def __init__(self, exists=False, data=None):
        self.exists = exists
        self._data = data or {}

    def to_dict(self):
        return dict(self._data)


class _FakeDocRef:
    def __init__(self, doc=None, get_error=None):
        self._doc = doc or _FakeDoc()
        self._get_error = get_error
        self.set_calls = []

    def get(self):
        if self._get_error is not None:
            raise self._get_error
        return self._doc

    def set(self, payload, **kwargs):
        self.set_calls.append(payload)


class _FakeCollection:
    def __init__(self, docs=None, get_error=None):
        self._docs = docs or {}
        self._get_error = get_error

    def document(self, name):
        return _FakeDocRef(doc=self._docs.get(name, _FakeDoc()), get_error=self._get_error)


class _FakeDB:
    def __init__(self, collections):
        self._collections = collections

    def collection(self, name):
        return self._collections.get(name) or _FakeCollection()


def _resp(status_code=200, json_data=None, text=""):
    r = MagicMock()
    r.status_code = status_code
    r.json.return_value = json_data or {}
    r.text = text
    return r


# ---------------------------------------------------------------------------
# stockpicker/core.py — Finnhub / Alpha Vantage news edge branches
# ---------------------------------------------------------------------------

def test_finnhub_news_skips_article_with_no_headline_or_summary():
    from stockpicker import core

    article = {
        "id": 1,
        "headline": "",
        "summary": "",
        "url": "https://example.com/a",
        "datetime": 4102444800,  # 2100-01-01, inside any lookback window
    }
    with patch.dict(os.environ, {"FINNHUB_API_KEY": "test-key"}), \
         patch.object(core, "safe_get", return_value=[article]):
        assert core.fetch_finnhub_news("2026-01-01T00:00:00+00:00") == []


def test_finnhub_news_bad_since_timestamp_returns_empty():
    from stockpicker import core

    with patch.dict(os.environ, {"FINNHUB_API_KEY": "test-key"}):
        assert core.fetch_finnhub_news("not-a-date") == []


def test_alphavantage_news_skips_articles_older_than_window():
    from stockpicker import core

    feed = {"feed": [{"time_published": "20200101T120000", "title": "old news"}]}
    with patch.dict(os.environ, {"ALPHAVANTAGE_API_KEY": "test-key"}), \
         patch.object(core, "safe_get", return_value=feed):
        assert core.fetch_alphavantage_news("2026-01-01T00:00:00+00:00") == []


# ---------------------------------------------------------------------------
# stockpicker/core.py — Yahoo crumb / snapshot / Alpha Vantage earnings
# ---------------------------------------------------------------------------

def test_yahoo_crumb_returns_none_when_both_acquisition_paths_fail():
    from stockpicker import core

    session = MagicMock()
    session.get.side_effect = RuntimeError("session boom")
    with patch.object(core.requests, "Session", return_value=session), \
         patch.object(core.requests, "get", side_effect=RuntimeError("fc boom")):
        crumb, cookies = core.get_yahoo_crumb_and_cookies(force_refresh=True)
    assert (crumb, cookies) == (None, None)


def test_yahoo_snapshot_retries_with_crumb_after_401():
    from stockpicker import core

    ok = _resp(200, {"quoteSummary": {"result": [{"regularMarketPrice": {"raw": 123.0}}]}})
    with patch.object(core.requests, "get", side_effect=[_resp(401), ok]) as mock_get, \
         patch.object(core, "get_yahoo_crumb_and_cookies", return_value=("CRUMB", {"B": "c"})):
        result = core.get_yahoo_financial_snapshot("NVDA")
    assert mock_get.call_count == 2
    assert result == {"regularMarketPrice": {"raw": 123.0}}


def test_alpha_earnings_rate_limit_caches_empty_result():
    from stockpicker import core

    ticker = "ZZRLMT99"
    core._av_earnings_cache.pop(ticker, None)
    with patch.dict(os.environ, {"ALPHAVANTAGE_API_KEY": "test-key"}), \
         patch.object(core.requests, "get", return_value=_resp(200, {"Information": "rate limited"})):
        assert core.get_alpha_earnings(ticker) == {}
    assert core._av_earnings_cache[ticker][1] == {}


def test_alpha_earnings_request_exception_returns_empty():
    from stockpicker import core

    ticker = "ZZEXC99"
    core._av_earnings_cache.pop(ticker, None)
    with patch.dict(os.environ, {"ALPHAVANTAGE_API_KEY": "test-key"}), \
         patch.object(core.requests, "get", side_effect=RuntimeError("network down")):
        assert core.get_alpha_earnings(ticker) == {}


def test_latest_numeric_raw_wrapper_and_non_numeric_terminal():
    from stockpicker.core import latest_numeric

    assert latest_numeric({"a": {"b": {"raw": 42}}}, ["a", "b"]) == 42.0
    assert latest_numeric({"a": {"b": "text"}}, ["a", "b"]) is None
    assert latest_numeric({"a": {"b": {"fmt": "x"}}}, ["a", "b"]) is None


# ---------------------------------------------------------------------------
# stockpicker/core.py — compute_fundamental_score branches
# ---------------------------------------------------------------------------

def _fundamental(ticker, yf=None, sec=None, av=None, finnhub_surprise=None):
    from stockpicker import core

    with ExitStack() as stack:
        stack.enter_context(patch.object(core, "get_companyfacts_quarterly", return_value=sec or {}))
        stack.enter_context(patch.object(core, "get_yahoo_financial_snapshot", return_value=yf or {}))
        stack.enter_context(patch.object(core, "get_alpha_earnings", return_value=av or {}))
        stack.enter_context(patch.object(core, "get_finnhub_earnings_surprise", return_value=finnhub_surprise))
        stack.enter_context(patch.object(
            core, "get_finnhub_insider_trades",
            return_value={"insider_score": 0, "reason": "no insider data"}))
        stack.enter_context(patch(
            "stockpicker.alternative_data_client.compute_congressional_trading_score",
            return_value={"congress_score": 0.0, "reason": "no congress trades"}))
        return core.compute_fundamental_score(ticker)


def test_fundamental_score_bad_av_surprise_percentage_falls_back():
    result = _fundamental(
        "ZZBAD99",
        av={"quarterlyEarnings": [{"surprisePercentage": "not-a-number"}]},
    )
    assert result["eps_surprise"] is None


def test_fundamental_score_bad_yahoo_history_surprise_ignored():
    result = _fundamental(
        "ZZYH99",
        yf={"earningsHistory": {"history": [{"surprisePercent": {"raw": "abc"}}]}},
    )
    assert result["eps_surprise"] is None


def test_fundamental_score_high_debt_and_low_current_ratio_penalized():
    result = _fundamental(
        "ZZDEBT99",
        yf={"financialData": {"debtToEquity": 300.0, "currentRatio": 0.8}},
    )
    reasons = result["fundamental_reasons"]
    assert "debt_to_equity>250 (-4)" in reasons
    assert "current_ratio=0.80 (-4)" in reasons


def test_fundamental_score_relative_volume_mid_and_neutral_bands():
    hot = _fundamental(
        "ZZVOLH99",
        yf={"price": {"regularMarketVolume": 150, "averageVolume": 100}},
    )
    assert "rel_vol=1.50x" in hot["fundamental_reasons"]

    flat = _fundamental(
        "ZZVOLF99",
        yf={"price": {"regularMarketVolume": 100, "averageVolume": 100}},
    )
    assert "rel_vol=1.00x (+0.0)" in flat["fundamental_reasons"]


def test_fundamental_score_analyst_recommendation_linear_band():
    result = _fundamental(
        "ZZANL99",
        yf={"financialData": {"recommendationMean": 2.8}},
    )
    assert "analyst=2.8" in result["fundamental_reasons"]


def test_fundamental_score_growth_quality_block():
    sec = {"revenue": [{"val": 110}, {"val": 1}, {"val": 1}, {"val": 1}, {"val": 100}]}
    result = _fundamental(
        "ZZGQ99",
        sec=sec,
        yf={"financialData": {"grossMargins": 0.30, "operatingMargins": 0.20}},
    )
    assert "growth_quality=" in result["fundamental_reasons"]


@pytest.mark.parametrize("ticker,price,ma50,ma200,expected", [
    ("ZZUP99", 120.0, 110.0, 100.0, "persistence=uptrend"),
    ("ZZDN99", 90.0, 100.0, 110.0, "persistence=downtrend"),
    ("ZZA50_99", 115.0, 110.0, 120.0, "persistence=above_50ma"),
    ("ZZB50_99", 95.0, 110.0, 100.0, "persistence=below_50ma"),
])
def test_fundamental_score_persistence_branches(ticker, price, ma50, ma200, expected):
    result = _fundamental(
        ticker,
        yf={
            "price": {"regularMarketPrice": price},
            "summaryDetail": {"fiftyDayAverage": ma50, "twoHundredDayAverage": ma200},
        },
    )
    assert expected in result["fundamental_reasons"]


# ---------------------------------------------------------------------------
# stockpicker/runner.py
# ---------------------------------------------------------------------------

def test_load_review_state_missing_document_returns_empty():
    from stockpicker.runner import load_review_state

    db = _FakeDB({"stock_picks": _FakeCollection({"current": _FakeDoc(exists=False)})})
    assert load_review_state(db) == {}


def test_merge_review_state_missing_document_keeps_payload():
    from stockpicker.runner import merge_review_state

    db = _FakeDB({"stock_picks": _FakeCollection({"current": _FakeDoc(exists=False)})})
    payload = {"already_accepted": [{"symbol": "NVDA"}]}
    merged = merge_review_state(db, dict(payload), scan_started_at=datetime.now(UTC))
    assert merged["already_accepted"] == payload["already_accepted"]


def _run_stockpicker_with_history(history):
    from stockpicker.runner import run_stockpicker

    mock_db = MagicMock()
    mock_doc = MagicMock()
    mock_doc.exists = False
    mock_db.collection.return_value.document.return_value.get.return_value = mock_doc

    with patch("stockpicker.runner.load_registered_bots", return_value={}), \
         patch("stockpicker.runner.load_weight_adjustments", return_value={}), \
         patch("stockpicker.runner.hydrate_history_state", return_value=history), \
         patch("stockpicker.runner.fetch_all_news", return_value=[]), \
         patch("stockpicker.runner.rank_news", return_value=[]), \
         patch("stockpicker.runner.score_candidates", return_value=[]), \
         patch("stockpicker.income_screener.screen_income_candidates", return_value=[]), \
         patch("google.cloud.firestore.Client", return_value=mock_db):
        return run_stockpicker(), mock_db


def test_runner_carries_over_history_decisions_outside_candidate_universe():
    now_iso = datetime.now(UTC).isoformat()
    old_iso = (datetime.now(UTC) - timedelta(days=30)).isoformat()
    history = {
        "accepted": {
            "ZZAC": {"score": 80.0},
            "ZZAC2": "not-a-dict-entry",
        },
        "rejected": {
            "ZZRJ": {"score": 40.0, "rejected_at": now_iso, "rejection_reason": "test"},
            "ZZOLD": {"score": 40.0, "rejected_at": old_iso},
        },
    }
    result, _ = _run_stockpicker_with_history(history)

    accepted = {a["symbol"]: a for a in result["already_accepted"]}
    assert accepted["ZZAC"]["status"] == "PROVISIONED"
    assert accepted["ZZAC2"]["ticker"] == "ZZAC2"
    assert accepted["ZZAC2"]["status"] == "PROVISIONED"

    rejected = {r["symbol"]: r for r in result["rejected_cooldown"]}
    assert rejected["ZZRJ"]["status"] == "REJECTED"
    assert "ZZOLD" not in rejected  # cooldown expired -> not carried over


def test_runner_falls_back_to_non_atomic_write_when_transaction_fails():
    from stockpicker.runner import run_stockpicker

    mock_db = MagicMock()
    mock_doc = MagicMock()
    mock_doc.exists = False
    mock_db.collection.return_value.document.return_value.get.return_value = mock_doc

    with patch("stockpicker.runner.load_registered_bots", return_value={}), \
         patch("stockpicker.runner.load_weight_adjustments", return_value={}), \
         patch("stockpicker.runner.hydrate_history_state", return_value={"accepted": {}, "rejected": {}}), \
         patch("stockpicker.runner.fetch_all_news", return_value=[]), \
         patch("stockpicker.runner.rank_news", return_value=[]), \
         patch("stockpicker.runner.score_candidates", return_value=[]), \
         patch("stockpicker.income_screener.screen_income_candidates", return_value=[]), \
         patch("stockpicker.runner.run_stock_pick_rmw", side_effect=RuntimeError("transaction failed")), \
         patch("google.cloud.firestore.Client", return_value=mock_db):
        result = run_stockpicker()

    assert result["status"] == "success"
    mock_db.collection.return_value.document.return_value.set.assert_called()


# ---------------------------------------------------------------------------
# stockpicker/sentinel.py
# ---------------------------------------------------------------------------

def test_publish_fresh_score_snapshot_swallows_scoring_error():
    from stockpicker import sentinel

    with patch("stockpicker.core.compute_fundamental_score", side_effect=RuntimeError("boom")):
        assert sentinel._publish_fresh_score_snapshot(
            MagicMock(), 4, "NVDA", "2026-01-01T00:00:00+00:00") is None


def test_bot_key_client_id_rejects_non_bot_keys():
    from stockpicker.sentinel import _bot_key_client_id

    assert _bot_key_client_id("account-7") is None
    assert _bot_key_client_id(None) is None
    assert _bot_key_client_id("bot7") == 7


def test_info_has_open_position_bad_qty_and_option_contracts():
    from stockpicker.sentinel import _info_has_open_position

    # Non-numeric quantity must not raise; bucket is flat -> False.
    assert _info_has_open_position(
        {"bucket1": {"shares": "abc", "entryPrice": 0}}) is False
    # Positive option contracts count as an open position.
    assert _info_has_open_position(
        {"bucket1": {"optionContracts": "2"}}) is True


def test_load_position_snapshot_skips_junk_and_symbol_less_entries():
    from stockpicker.sentinel import _load_position_snapshot

    data = {
        "bot1": "junk-not-a-dict",
        "bot2": {"symbol": "  "},
        "bot3": {"symbol": "nvda", "shares": 2},
    }
    db = _FakeDB({
        "bot_overview": _FakeCollection(
            {"current": _FakeDoc(exists=True, data={"data": data})}),
    })
    state, client_by_symbol = _load_position_snapshot(db)
    assert state == {"NVDA": {"has_open_position": True, "source": "bot_overview/current"}}
    assert client_by_symbol == {"NVDA": 3}


def test_hydrate_active_positions_tolerates_initial_score_read_failure():
    from stockpicker import sentinel

    db = _FakeDB({
        "stock_picks": _FakeCollection({"current": _FakeDoc(
            exists=True,
            data={"already_accepted": [{"symbol": "NVDA", "client_id": 7}]})}),
        "bots": _FakeCollection(get_error=RuntimeError("bots read failed")),
    })
    with patch.object(sentinel, "_find_bots_config", return_value=None):
        positions = sentinel._hydrate_active_positions(db)

    mine = [p for p in positions if p.get("symbol") == "NVDA"]
    assert len(mine) == 1
    assert mine[0].get("entry_score") is None


def test_persist_current_telemetry_skips_junk_and_unmatched_entries():
    from stockpicker import sentinel

    captured = {}

    def fake_rmw(mutate, doc_ref=None, db=None, **kwargs):
        captured["mutate"] = mutate

    pos_result = {
        "symbol": "NVDA",
        "thesis_telemetry": {
            "current_score": 88.0,
            "score_delta": 1.5,
            "thesis_state": "HEALTHY",
            "last_evaluated": "2026-01-01T00:00:00+00:00",
            "has_open_position": True,
            "suppressed_advisory": False,
        },
    }
    with patch("stockpicker.firestore_utils.run_stock_pick_rmw", side_effect=fake_rmw):
        sentinel._persist_current_telemetry(MagicMock(), [pos_result])

    data = {"already_accepted": [
        "junk-not-a-dict",
        {"symbol": "ZZZ"},
        {"symbol": "NVDA", "current_score": 1.0},
    ]}
    assert captured["mutate"](data) is True
    assert data["already_accepted"][2]["current_score"] == 88.0
    assert data["already_accepted"][1] == {"symbol": "ZZZ"}


# ---------------------------------------------------------------------------
# services/agent_efficiency_service.py
# ---------------------------------------------------------------------------

def _svc():
    from services.agent_efficiency_service import AgentEfficiencyService
    return AgentEfficiencyService


def test_suppressed_learning_candidate_snapshot_markers():
    svc = _svc()
    check = svc._is_suppressed_learning_candidate

    # Non-dict evidence + already-suppressed snapshot marker.
    assert check({
        "evidence": "not-a-dict",
        "source_agent": "trade_log_auditor",
        "suppressed_by_audit": True,
        "suppressed_at": "2026-01-02T00:00:00+00:00",
        "restored_at": "2026-01-01T00:00:00+00:00",
    }) is True

    # Evidence status snapshot.
    assert check({
        "evidence": {"source": "trade_log_auditor", "status": "resolved"},
    }) is True

    # Title prefix snapshot.
    assert check({
        "evidence": {"source": "trade_log_auditor"},
        "title": "[DISMISSED] stale finding",
    }) is True


def test_operator_feedback_non_dict_evidence_and_numeric_score_verdicts():
    svc = _svc()

    fb = svc._extract_operator_feedback(
        {"engine": "adaptive", "evidence": "bad", "doc_id": "d1", "symbol": "NVDA"})
    assert fb is not None
    assert fb["verdict"] is None

    helped = svc._extract_operator_feedback(
        {"engine": "adaptive", "evidence": {"score": 2}, "doc_id": "d2"})
    assert helped["verdict"] == "helped"

    hurt = svc._extract_operator_feedback(
        {"engine": "adaptive", "evidence": {"score": -1}, "doc_id": "d2b"})
    assert hurt["verdict"] == "hurt"


def test_operator_feedback_pf_evidence_backfills_rollback_state():
    svc = _svc()
    fb = svc._extract_operator_feedback({
        "engine": "adaptive",
        "doc_id": "d3",
        "evidence": {
            "operator_feedback": {"rollback_state": {}},
            "baseline_pf": 1.5,
            "floor_pf": 1.1,
            "measured_pf": 2.0,
        },
    })
    rb = fb["rollback_state"]
    assert rb["baseline_pf"] == 1.5
    assert rb["floor_pf"] == 1.1
    assert rb["measured_pf"] == 2.0


def test_build_operator_feedback_list_stops_at_limit():
    svc = _svc()
    changes = [
        {"engine": "adaptive", "evidence": {"score": 1}, "doc_id": f"d{i}"}
        for i in range(3)
    ]
    out = svc._build_operator_feedback_list(changes, limit=2)
    assert [fb["doc_id"] for fb in out] == ["d0", "d1"]


def test_provenance_summary_seed_synthetic_and_action_fallback():
    svc = _svc()

    summary = svc._extract_provenance_summary(
        [{"evidence": "bad"}], [{"config_fingerprint": "fp-action"}])
    assert summary["config_fingerprint"] == "fp-action"

    seeded = svc._extract_provenance_summary(
        [{"evidence": {"synthetic_seed_n": 7}}], [])
    assert seeded["seed_pool_provenance"] == {"synthetic_seed_n": 7}


def test_expand_overview_docs_skips_junk_and_keeps_symbol_payload():
    svc = _svc()
    out = svc._expand_overview_docs(
        ["junk", {"data": {"symbol": "NVDA", "shares": 1}}])
    assert out == [{"symbol": "NVDA", "shares": 1}]


def test_categorize_entry_block_reason_fallback():
    svc = _svc()
    assert svc._categorize_entry_block_reason({}) == "entry_blocked"
    assert svc._categorize_entry_block_reason(
        {"filter_name": "CustomFilter"}) == "CustomFilter"


def test_evaluate_entry_agent_legacy_minedge_and_admitted_win():
    svc = _svc()
    actions = [
        {
            "action_type": "entry_minedge_blocked",
            "context": {"block_reason": "minedge_too_low"},
            "outcome": {"final_pnl": -3.0},
        },
        {
            "action_type": "entry_signal",
            "context": {},
            "outcome": {"final_pnl": 25.0},
        },
    ]
    card = svc._evaluate_entry_agent([], [], [], actions)
    assert card.metrics["pre_queue_blocks"] == {
        "legacy_min_edge_gate": 1,
        "entry_signal": 1,
    }
    assert card.metrics["admitted_win_rate"] == 1.0


# ---------------------------------------------------------------------------
# Small modules: income_screener, market_hours, feedback_engine,
# performance_engine, pnl_statement_engine
# ---------------------------------------------------------------------------

def test_income_screener_finnhub_earnings_calendar_failure_returns_none():
    from stockpicker import income_screener as inc

    ticker = "ZZFH99"
    inc._earnings_date_cache.pop(ticker, None)
    yahoo_ok = _resp(200, {"quoteSummary": {"result": [{}]}})
    with patch.dict(os.environ, {"FINNHUB_API_KEY": "test-key"}), \
         patch.object(inc, "get_yahoo_crumb_and_cookies", return_value=(None, None)), \
         patch.object(inc.requests, "get", side_effect=[yahoo_ok, RuntimeError("finnhub down")]):
        assert inc.fetch_earnings_date(ticker) is None


def test_market_hours_get_info_reports_next_open_when_closed():
    import market_hours

    class _FixedNow(datetime):
        @classmethod
        def now(cls, tz=None):
            base = datetime(2026, 12, 13, 12, 0)  # a Sunday
            return base.replace(tzinfo=tz) if tz is not None else base

    calc = market_hours.MarketHoursCalculator()
    with patch.object(market_hours, "datetime", _FixedNow):
        info = calc.get_info()
    assert info["is_market_open"] is False
    assert "next_open" in info
    assert "next_close" not in info


def test_forward_alpha_skips_horizons_with_missing_prices():
    from stockpicker import feedback_engine as fe

    mock_doc = MagicMock()
    mock_doc.id = "snap99"
    run_date_str = (datetime.now(UTC) - timedelta(days=10)).strftime("%Y-%m-%d")
    mock_doc.to_dict.return_value = {
        "ticker": "NVDA",
        "entry_price": 100.0,
        "run_date": run_date_str,
    }
    mock_db = MagicMock()
    mock_db.collection.return_value.where.return_value.stream.return_value = [mock_doc]

    def fake_price(ticker, date_str):
        # SPY entry price resolves; every horizon target price is missing.
        return 100.0 if (ticker == "SPY" and date_str == run_date_str) else None

    with patch.object(fe, "_fetch_historical_price", side_effect=fake_price):
        summary = fe.compute_forward_alpha(mock_db)
    assert summary["alphas_updated"] == 0
    assert summary["errors"] == []


def test_fetch_historical_price_normalizes_tz_aware_index():
    import pandas as pd

    from stockpicker.feedback_engine import _fetch_historical_price

    idx = pd.date_range("2026-01-05", periods=3, freq="D", tz="America/New_York")
    hist = pd.DataFrame({"Close": [10.0, 11.0, 12.0]}, index=idx)

    class _Ticker:
        def __init__(self, ticker):
            self.ticker = ticker

        def history(self, start=None, end=None):
            return hist

    fake_yf = SimpleNamespace(Ticker=_Ticker)
    with patch.dict(sys.modules, {"yfinance": fake_yf}):
        assert _fetch_historical_price("ZZPX", "2026-01-06") == 11.0


def test_performance_engine_non_dict_records():
    from services.performance_engine import _exit_reasons_of, entry_source_of, is_manual_trade

    assert entry_source_of(None) == "unknown"
    assert _exit_reasons_of("junk-record") == []
    assert is_manual_trade(42) is False


def test_aggregate_portfolio_pnl_skips_trades_with_bad_timestamps():
    from services import pnl_statement_engine as engine

    # A plain bad timestamp is already excluded by the period filter.
    result = engine.aggregate_portfolio_pnl(
        [{"timestamp": "not-a-date", "symbol": "NVDA"}], {}, [], period="ALL")
    assert result is not None

    # The daily-aggregation loop re-parses timestamps defensively; fault-inject
    # the parser so the second parse fails and that guard actually runs.
    # The engine memoizes by (period, scope, benchmark, mode), so clear the
    # statement cache or the second call returns the cached response.
    cache = getattr(engine, "_statement_cache", None)
    if cache is not None:
        cache.clear()
    real_parse = engine.parse_iso_datetime
    calls = {"n": 0}

    def flaky_parse(value):
        calls["n"] += 1
        return real_parse(value) if calls["n"] == 1 else None

    trades = [{"timestamp": "2026-01-15T14:30:00+00:00", "symbol": "NVDA",
               "trading_mode": "paper", "profitLoss": 5.0}]
    with patch.object(engine, "parse_iso_datetime", side_effect=flaky_parse):
        result = engine.aggregate_portfolio_pnl(trades, {}, [], period="ALL")
    assert result is not None

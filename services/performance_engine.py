"""
Trading Engine Performance & Benchmarking Engine

Provides:
- Multi-pillar evaluation of trading engine execution and quantitative quality
- Algorithmic rating & scorecard system (Letter grades A+ to D, 0-100 score)
- Measured execution-quality metrics derived from logged fills:
    * Fill confirmation rate (IBKR execution vs signal-price fallback)
    * P&L reconciliation rate (bot vs IBKR validation)
    * Reported slippage (only when explicitly recorded on the trade)
- Quantitative strategy metrics (Sharpe, Sortino, Calmar, Profit Factor,
  Expectancy, Max Drawdown) - guarded against small-sample annualization
- Public benchmark comparisons:
    * SEC Rule 605 / institutional execution integrity standards
    * Institutional Systematic Quant & CTA Standards (Barclay CTA, HFRX)
    * Buy-and-Hold baselines computed from a real price series when supplied
- Individual bot attribution, scorecards, and status ratings
- Automated diagnostic findings and prioritized improvement levers

Data integrity principles (v2.0.0):
- No fabricated metrics. Any value that cannot be measured is returned as
  ``None`` and flagged (status ``UNMEASURED`` / basis ``unavailable``) rather
  than substituted with a hard-coded "typical" constant.
- Grades are suppressed (``N/A``) until a minimum sample size is reached, and
  risk ratios are only annualized once enough daily observations exist.
- Operator actions are not strategy evidence. Trades entered manually from the
  dashboard and positions closed manually (dashboard/CLI/console/kill-switch)
  are excluded from every statistic here; the exclusion is reported in
  ``manual_trades_excluded`` so it stays auditable. Financial/audit views are
  unaffected. Pass ``include_manual=True`` to opt back in.
"""

from typing import List, Dict, Any, Optional, Tuple
from pydantic import BaseModel, Field
from datetime import date, datetime, timedelta, timezone
from threading import Lock
import hashlib
import json
import math
import logging

from services.pnl_statement_engine import (
    parse_iso_datetime,
    get_period_start_date,
    estimate_trade_commission,
    calculate_profit_factor,
    calculate_sharpe_and_sortino,
    calculate_max_drawdown,
    extract_bot_overview_metrics,
    TRADING_DAYS_PER_YEAR,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Manual-trigger provenance (entries AND closures)
# ---------------------------------------------------------------------------
# Mirrors ``tradingbot-bots/trading/entry_provenance.py`` and extends it to
# exits. Manual dashboard entries are operator verification/trial actions that
# bypass the strategy thesis; manual closures are operator-driven as well.
# Neither is valid evidence for an engine performance scorecard.
MANUAL_ENTRY_SOURCE = "manual_dashboard"
_MANUAL_ENTRY_REASON_TOKENS = frozenset({"manual_dashboard", "MANUAL_DASHBOARD"})
# Operator-driven closures: dashboard "Close Position", CLI, interactive
# console prompts and the fleet kill-switch. Automated risk exits
# ("daily_loss_limit", "portfolio_liquidation") are deliberately NOT manual.
_MANUAL_EXIT_REASON_TOKENS = frozenset({
    "manual_dashboard",
    "MANUAL_DASHBOARD",
    "manual",
    "manual_close",
    "exit_close_all",
    "exit_close_profitable",
    "cli_close_all",
    "fleet_kill_flatten_all",
})


def entry_source_of(record: Any) -> str:
    """Normalized entry source of a trade record; explicit source wins."""
    if not isinstance(record, dict):
        return "unknown"
    for key in ("entrySource", "entry_source"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    meta = record.get("entry_metadata")
    if isinstance(meta, dict):
        value = meta.get("entry_source")
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return "unknown"


def _exit_reasons_of(record: Any) -> List[str]:
    """Every exit-reason string carried by a trade record (legacy shapes too)."""
    if not isinstance(record, dict):
        return []
    reasons: List[str] = []
    for key in ("reason", "exitReason", "exit_reason"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            reasons.append(value.strip())
    for key in ("analysis_metadata", "exit_metadata", "exit_info"):
        meta = record.get(key)
        if isinstance(meta, dict):
            for meta_key in ("exit_reason", "reason"):
                value = meta.get(meta_key)
                if isinstance(value, str) and value.strip():
                    reasons.append(value.strip())
    return reasons


def is_manual_trade(record: Any) -> bool:
    """Whether a trade was entered or closed by an operator, not the engine.

    Entry provenance is authoritative when present. A strategy-entered position
    closed by hand is still a manual closure, so exit reasons are checked
    independently. Legacy rows without provenance fall back to reason tokens.
    """
    if not isinstance(record, dict):
        return False
    source = entry_source_of(record)
    reasons = _exit_reasons_of(record)
    if source == MANUAL_ENTRY_SOURCE:
        return True
    if source == "unknown" and any(r in _MANUAL_ENTRY_REASON_TOKENS for r in reasons):
        return True
    return any(r in _MANUAL_EXIT_REASON_TOKENS for r in reasons)


# ---------------------------------------------------------------------------
# Allocated-capital resolution
# ---------------------------------------------------------------------------
# The bot registry (bots.json) carries no capital field, but the dashboard
# already receives per-bucket capital in two other places: the bot_overview
# documents passed in as ``bot_overview_data``, and the per-symbol bot params
# (``capital.capital_per_bucket_long/short``) loaded by ``load_bot_parameters``.
# Without this resolution ``alloc_cap`` is 0, every daily return is undefined,
# and the risk/capital pillars are silently dropped from the scorecard.
def _positive_number(value: Any) -> float:
    """Coerce a numeric config/overview field to a positive float (0 if not)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if number > 0 and number == number else 0.0  # NaN guard


def _bucket_capital(source: Any, key: str) -> float:
    """One capital bucket component (``capital_per_bucket_long``/``_short``)."""
    if not isinstance(source, dict):
        return 0.0
    return _positive_number(source.get(key))


def _explicit_capital(cfg: Any) -> Optional[float]:
    """Flat, explicit capital override on a bot registry entry, if any."""
    if not isinstance(cfg, dict):
        return None
    for key in ("allocated_capital", "capital"):
        value = cfg.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            amount = _positive_number(value)
            if amount > 0:
                return amount
    return None


def _overview_for_symbol(bot_overview_data: Any, symbol: str) -> Optional[Dict[str, Any]]:
    """Find a bot_overview record by its ``symbol`` field (or dict key)."""
    target = str(symbol or "").upper()
    if isinstance(bot_overview_data, dict):
        for key, value in bot_overview_data.items():
            if isinstance(value, dict):
                candidate = value.get("symbol") or key
                if str(candidate).upper() == target:
                    return value
    elif isinstance(bot_overview_data, list):
        for value in bot_overview_data:
            if isinstance(value, dict) and str(value.get("symbol") or "").upper() == target:
                return value
    return None


def resolve_allocated_capital(
    symbol: str,
    cfg: Any,
    bot_overview_data: Any = None,
) -> float:
    """Resolve a bot's allocated capital for return/drawdown normalization.

    Priority: explicit flat config override, then ``capital_per_bucket_long``
    + ``capital_per_bucket_short``. Each component preferring the fresher
    bot_overview value and falling back to the nested bot-params block (the
    overview currently publishes only the long component). Returns ``0.0``
    when genuinely unavailable so callers keep reporting unavailable metrics
    rather than fabricating a denominator.
    """
    explicit = _explicit_capital(cfg)
    if explicit is not None:
        return explicit

    overview = _overview_for_symbol(bot_overview_data, symbol)
    nested = cfg.get("capital") if isinstance(cfg, dict) else None
    long_cap = _bucket_capital(overview, "capital_per_bucket_long") or _bucket_capital(
        nested, "capital_per_bucket_long"
    )
    short_cap = _bucket_capital(overview, "capital_per_bucket_short") or _bucket_capital(
        nested, "capital_per_bucket_short"
    )
    total = long_cap + short_cap
    return total if total > 0 else 0.0


CACHE_TTL_SECONDS = 60.0
# Bound the cache: the full-payload fingerprint (Issue #146 F12) changes on
# every data update, so without pruning one response would be retained forever.
MAX_PERFORMANCE_CACHE_ENTRIES = 128
_perf_cache: Dict[str, Dict[str, Any]] = {}
_perf_cache_lock = Lock()


def _prune_perf_cache(now: datetime) -> None:
    """Drop expired entries and cap the cache size. Caller holds the lock.

    Issue #146 F12 follow-up: the payload fingerprint prevents stale hits but
    makes keys effectively unique per data change. Entries must therefore be
    evicted on write, otherwise a long-running dashboard accumulates them.
    """
    expired = [
        key for key, entry in _perf_cache.items()
        if (now - entry["timestamp"]).total_seconds() >= CACHE_TTL_SECONDS
    ]
    for key in expired:
        del _perf_cache[key]
    if len(_perf_cache) >= MAX_PERFORMANCE_CACHE_ENTRIES:
        oldest = sorted(_perf_cache, key=lambda key: _perf_cache[key]["timestamp"])
        overflow = len(_perf_cache) - MAX_PERFORMANCE_CACHE_ENTRIES + 1
        for key in oldest[:overflow]:
            del _perf_cache[key]


def _payload_fingerprint(*values: Any) -> str:
    """Stable short digest of cache-relevant inputs (Issue #146 F12).

    Length-only keys collide whenever data changes without changing shape,
    silently returning a stale scorecard within the TTL window.
    """
    encoded = json.dumps(values, sort_keys=True, default=str, ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def clear_performance_cache() -> None:
    """Drop every cached performance response.

    Used by the manual-refresh path so an on-demand refresh recomputes from the
    latest Firestore data instead of replaying a result cached moments ago.
    """
    with _perf_cache_lock:
        _perf_cache.clear()

# ---------------------------------------------------------------------------
# Sample-size governance thresholds
# ---------------------------------------------------------------------------
# Minimum trades / distinct trading days before a letter grade is issued.
MIN_TRADES_FOR_GRADE = 10
MIN_DAYS_FOR_GRADE = 10
# Minimum sample before an individual bot is rated.
MIN_TRADES_PER_BOT_FOR_GRADE = 5
# Minimum distinct daily observations before annualizing Sharpe/Sortino/Calmar.
MIN_OBSERVATIONS_FOR_RATIOS = 20
# "Adequate" sample thresholds (upper confidence band).
ADEQUATE_TRADES = 30
ADEQUATE_DAYS = 20
# Minimum order samples before SEC 605 order-derived verdicts (E/Q, rejection,
# fill rate) may be labelled BEATING/LAGGING. Below this the measured value is
# still shown but the verdict is suppressed as UNMEASURED (basis
# ``insufficient_sample``) so a handful of orders cannot fail an institutional
# standard. Live evidence: 4 orders produced "75% rejection / 50% fill" and a
# single order produced an E/Q of exactly 100.0%.
MIN_EXECUTION_ORDERS_FOR_VERDICT = 20
# Minimum samples before a latency/markout series verdict is labelled.
MIN_SERIES_SAMPLES_FOR_VERDICT = 5
# F5 cascade gate shared with the bots (tradingbot-bots/scripts/cascade_f5_gate.py):
# cascade p50 <= 50 ms, p99 <= 500 ms, strategy-lock hold <= 2 s. The dashboard
# previously compared cascade p90/phase p99 against 150/500 *microseconds* —
# 1000x stricter than the engine's own gate — making every phase permanently
# LAGGING. Budgets below are expressed in microseconds for latency rows.
F5_CASCADE_P99_BUDGET_US = 500_000.0
F5_CASCADE_P50_BUDGET_MS = 50.0


# ---------------------------------------------------------------------------
# Pydantic Schemas for Performance API
# ---------------------------------------------------------------------------

class BenchmarkComparisonMetric(BaseModel):
    name: str
    category: str  # "EXECUTION", "RISK_ADJUSTED", "CAPITAL_PRESERVATION"
    engine_value: Optional[float] = None
    engine_formatted: str = "N/A"
    benchmark_name: str
    benchmark_value: Optional[float] = None
    benchmark_formatted: str = "N/A"
    status: str  # "BEATING", "MATCHING", "LAGGING", "UNMEASURED"
    data_basis: str = "static_reference"  # measured | static_reference | unavailable | insufficient_sample
    description: str
    # Effective sample behind ``engine_value`` (orders, evaluations or
    # intervals). ``None`` when the row carries no sample concept. Verdicts
    # are suppressed to UNMEASURED below the minimum-sample gates.
    sample_size: Optional[int] = None


class PublicBenchmarkReport(BaseModel):
    sec_rule_605: List[BenchmarkComparisonMetric]
    institutional_cta: List[BenchmarkComparisonMetric]
    buy_and_hold: List[BenchmarkComparisonMetric]
    benchmark_source: str = "unavailable"  # measured | static_reference | unavailable


class BotPerformanceRecord(BaseModel):
    bot_id: str
    symbol: str
    strategy: str
    trading_mode: str
    status: str
    allocated_capital: float
    # ``trades_count`` counts CLOSED POSITIONS (legs grouped by entry order).
    # ``legs_count`` is the raw trade-document count; the difference is
    # scale-out trim legs. Partial-only positions (no terminal leg) are
    # excluded from closed-position metrics and reported separately.
    trades_count: int
    legs_count: int = 0
    partial_only_count: int = 0
    partial_only_pnl: float = 0.0
    winning_trades: int
    losing_trades: int
    win_rate_pct: float
    profit_factor: Optional[float] = None
    # Profit factor on pre-expense gross P&L (pnl_breakdown persisted by the
    # bots). None until every closed leg carries a breakdown — the headline
    # profit_factor above is net of the bots' expense_rate haircut on wins.
    gross_profit_factor: Optional[float] = None
    payoff_ratio: Optional[float] = None
    expectancy_dollars: float = 0.0
    expectancy_pct: float = 0.0
    gross_pnl: float = 0.0
    commissions: float = 0.0
    net_pnl: float = 0.0
    realized_pnl: float = 0.0
    unrealized_pnl: float = 0.0
    roc_pct: float = 0.0
    sharpe_ratio: Optional[float] = None
    sortino_ratio: Optional[float] = None
    calmar_ratio: Optional[float] = None
    max_drawdown_pct: Optional[float] = None
    avg_slippage_per_share: Optional[float] = None
    slippage_sample_size: int = 0
    cost_drag_pct: Optional[float] = None
    fill_confirmation_rate_pct: Optional[float] = None
    reconciliation_rate_pct: Optional[float] = None
    rating_grade: str = "N/A"
    rating_score: Optional[int] = None
    status_badge: str = "LOW_SAMPLE"  # OPTIMAL, HEALTHY, NEEDS_TUNING, LOW_SAMPLE
    diagnostic_finding: str = "Insufficient data for a rating."


class EngineScorecard(BaseModel):
    overall_grade: str
    overall_score: Optional[int] = None
    execution_score: Optional[int] = None
    risk_adjusted_score: Optional[int] = None
    expectancy_score: Optional[int] = None
    capital_preservation_score: Optional[int] = None
    sample_confidence: str = "INSUFFICIENT"  # INSUFFICIENT, LOW, ADEQUATE
    summary_assessment: str


class EngineDiagnosticFinding(BaseModel):
    id: str
    level: str  # "SUCCESS", "INFO", "WARNING", "OPPORTUNITY"
    category: str  # "EXECUTION", "SIGNAL_FUNNEL", "RISK_PRESERVATION", "EXIT_CASCADE"
    title: str
    detail: str
    recommended_action: str
    guide_reference: str


class ExecutivePerformanceKPIs(BaseModel):
    nav: float
    total_net_pnl: float
    # Closed positions (legs grouped by entry order); total_legs is the raw
    # trade-document count including scale-out trim legs.
    total_trades: int
    total_legs: int = 0
    partial_only_count: int = 0
    partial_only_pnl: float = 0.0
    win_rate_pct: float
    profit_factor: Optional[float] = None
    gross_profit_factor: Optional[float] = None
    payoff_ratio: Optional[float] = None
    expectancy_dollars: float = 0.0
    annualized_sharpe: Optional[float] = None
    sortino_ratio: Optional[float] = None
    calmar_ratio: Optional[float] = None
    max_drawdown_pct: Optional[float] = None
    avg_slippage_per_share: Optional[float] = None
    effective_over_quoted_ratio_pct: Optional[float] = None
    fill_rate_pct: Optional[float] = None
    rejection_rate_pct: Optional[float] = None
    fill_confirmation_rate_pct: Optional[float] = None
    reconciliation_rate_pct: Optional[float] = None
    transaction_cost_drag_pct: Optional[float] = None
    realized_volatility_pct: Optional[float] = None
    benchmark_mdd_pct: Optional[float] = None
    benchmark_volatility_pct: Optional[float] = None
    mdd_reduction_vs_benchmark_pct: Optional[float] = None
    sample_confidence: str = "INSUFFICIENT"
    sample_trading_days: int = 0
    metrics_basis: Dict[str, str] = Field(default_factory=dict)


class EngineMachineryReport(BaseModel):
    is_available: bool = False
    data_basis: str = "unavailable"
    scope_note: str = "Live / Paper only (virtual clock in replay)"
    tick_to_trade_ms: Optional[float] = None
    cascade_p99_us: Optional[float] = None
    queue_wait_p99_ms: Optional[float] = None
    markout_1s_bps: Optional[float] = None
    markout_5s_bps: Optional[float] = None
    markout_30s_bps: Optional[float] = None
    reconciliation_events: Optional[int] = None
    exit_blocked_by_entry: Optional[int] = None
    event_loop_errors: Optional[int] = None
    broker_quote_calls: Optional[int] = None
    cascade_p90_us: Optional[float] = None
    cascade_evaluations: Optional[int] = None
    # Split latency components (formerly summed into a single tick-to-trade
    # figure compared against an HFT SLA). Signal age includes the deliberate
    # tick-confirmation dwell; execution duration includes patient
    # limit-escalation dwell. Neither is a DMA latency; both are reported
    # informationally. ``tick_to_trade_ms`` is retained for compatibility.
    signal_age_ms: Optional[float] = None
    execution_duration_ms: Optional[float] = None
    # Honest coverage of the telemetry actually summarised: execution_metrics
    # are flushed every few minutes per bot, so a newest-N query describes
    # only the most recent hours/days regardless of the selected period.
    window_start: Optional[str] = None
    window_end: Optional[str] = None
    interval_count: int = 0
    # Effective order samples behind the SEC 605 order-derived metrics.
    order_count: int = 0
    eq_sample_size: int = 0
    fill_sample_size: int = 0
    metrics: List[BenchmarkComparisonMetric] = Field(default_factory=list)


class EnginePerformanceResponse(BaseModel):
    scorecard: EngineScorecard
    executive_kpis: ExecutivePerformanceKPIs
    benchmarks: PublicBenchmarkReport
    bots: List[BotPerformanceRecord]
    diagnostics: List[EngineDiagnosticFinding]
    machinery: EngineMachineryReport = Field(default_factory=EngineMachineryReport)
    period: str
    mode: str
    bot_scope: str
    cached: bool = False
    cache_age_seconds: float = 0.0
    # Data coverage of the trades actually evaluated (ISO-8601, UTC). ``None``
    # when no trade falls inside the requested period/mode, so the UI can show
    # the true "as of" date instead of the browser's fetch time.
    data_as_of: Optional[str] = None
    data_oldest: Optional[str] = None
    # True when the supplied history hit the backend row cap, meaning older
    # trades may exist but were not evaluated (relevant to long windows).
    history_truncated: bool = False
    # Operator verification/trial trades (manual entries and manual closures)
    # are excluded from all statistics above. Reported for auditability so the
    # exclusion is never silent; Trade History / P&L views remain complete.
    manual_trades_excluded: int = 0
    manual_trades_excluded_pnl: float = 0.0


# ---------------------------------------------------------------------------
# Scoring and Rating Logic
# ---------------------------------------------------------------------------

def compute_grade_from_score(score: int) -> str:
    """Map numeric score (0-100) to standard letter grade."""
    if score >= 93:
        return "A+"
    elif score >= 88:
        return "A"
    elif score >= 83:
        return "A-"
    elif score >= 78:
        return "B+"
    elif score >= 73:
        return "B"
    elif score >= 68:
        return "B-"
    elif score >= 60:
        return "C+"
    elif score >= 50:
        return "C"
    else:
        return "D"


def compute_sample_confidence(trade_count: int, distinct_days: int) -> str:
    """Classify how much the sample can be trusted for a letter grade."""
    if trade_count < MIN_TRADES_FOR_GRADE or distinct_days < MIN_DAYS_FOR_GRADE:
        return "INSUFFICIENT"
    if trade_count < ADEQUATE_TRADES or distinct_days < ADEQUATE_DAYS:
        return "LOW"
    return "ADEQUATE"


def _is_finite_number(value: Any) -> bool:
    """True for finite numeric values (excluding bool and NaN/Inf)."""
    if value is None or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _interp_at_least(value: Optional[float], anchors: List[Tuple[float, float]]) -> Optional[float]:
    """Piecewise-linear score for 'higher is better' metrics.

    ``anchors`` must be sorted by threshold descending: ``[(high_x, high_score), ..., (low_x, low_score)]``.
    Values above the top anchor saturate at ``anchors[0][1]``; values below the
    bottom anchor clamp at ``anchors[-1][1]``.
    """
    if not _is_finite_number(value):
        return None
    val = float(value)
    if val >= anchors[0][0]:
        return float(anchors[0][1])
    for i in range(len(anchors) - 1):
        hi_x, hi_s = anchors[i]
        lo_x, lo_s = anchors[i + 1]
        if val >= lo_x:
            if hi_x == lo_x:
                return float(hi_s)
            frac = (val - lo_x) / (hi_x - lo_x)
            return float(lo_s + frac * (hi_s - lo_s))
    return float(anchors[-1][1])


def _interp_at_most(value: Optional[float], anchors: List[Tuple[float, float]]) -> Optional[float]:
    """Piecewise-linear score for 'lower is better' metrics.

    ``anchors`` must be sorted by threshold ascending: ``[(low_x, high_score), ..., (high_x, low_score)]``.
    """
    if not _is_finite_number(value):
        return None
    val = float(value)
    if val <= anchors[0][0]:
        return float(anchors[0][1])
    for i in range(len(anchors) - 1):
        lo_x, hi_s = anchors[i]
        hi_x, lo_s = anchors[i + 1]
        if val <= hi_x:
            if hi_x == lo_x:
                return float(hi_s)
            frac = (hi_x - val) / (hi_x - lo_x)
            return float(lo_s + frac * (hi_s - lo_s))
    return float(anchors[-1][1])


def _renormalized_score(weighted: List[Tuple[Optional[float], float]]) -> Optional[int]:
    """Weighted average over only the metrics that are actually available."""
    available = [(s, w) for s, w in weighted if s is not None]
    total_weight = sum(w for _, w in available)
    if not available or total_weight <= 0:
        return None
    score = sum(s * w for s, w in available) / total_weight
    return max(0, min(100, round(score)))


def score_execution_quality(
    fill_confirmation_rate_pct: Optional[float],
    reconciliation_rate_pct: Optional[float],
    cost_drag_pct: Optional[float],
) -> Optional[int]:
    """
    Score execution integrity from *measured* inputs only.

    ``fill_confirmation_rate_pct``: share of exits backed by a real IBKR fill.
    ``reconciliation_rate_pct``: share of validated trades whose bot P&L matched IBKR.
    ``cost_drag_pct``: (commissions + signed adverse slippage vs the arrival
    midpoint) / gross wins. Slippage is measured only where arrival-quote
    telemetry exists; otherwise the drag is commissions-only.

    Returns ``None`` when no component can be measured (never a fabricated value).
    """
    s_fill = _interp_at_least(
        fill_confirmation_rate_pct,
        [(98.0, 100.0), (95.0, 85.0), (90.0, 70.0), (75.0, 35.0), (50.0, 10.0)],
    )
    s_rec = _interp_at_least(
        reconciliation_rate_pct,
        [(99.0, 100.0), (95.0, 85.0), (90.0, 70.0), (75.0, 35.0), (50.0, 10.0)],
    )
    # Favourable (negative) slippage is not a negative cost: clamp at zero so
    # price improvement during patient limit escalation cannot earn a perfect
    # cost score that masks sub-1.0 profit factors (observed live: drag
    # -31% scored 100 while expectancy was -$14/trade).
    s_cost = _interp_at_most(
        max(cost_drag_pct, 0.0) if cost_drag_pct is not None else None,
        [(10.0, 100.0), (18.0, 85.0), (25.0, 70.0), (50.0, 35.0), (100.0, 10.0)],
    )
    return _renormalized_score([(s_fill, 0.40), (s_rec, 0.30), (s_cost, 0.30)])


def score_risk_adjusted_returns(
    sharpe: Optional[float],
    sortino: Optional[float],
    calmar: Optional[float],
) -> Optional[int]:
    """Score risk-adjusted return profile. Unmeasurable ratios are excluded."""
    s_sharpe = _interp_at_least(
        sharpe,
        [(2.0, 100.0), (1.5, 88.0), (1.0, 75.0), (0.5, 60.0), (0.0, 35.0), (-1.5, 10.0)],
    )
    s_sortino = _interp_at_least(
        sortino,
        [(2.5, 100.0), (1.8, 88.0), (1.2, 75.0), (0.8, 60.0), (0.0, 35.0), (-2.0, 10.0)],
    )
    s_calmar = _interp_at_least(
        calmar,
        [(2.0, 100.0), (1.5, 88.0), (1.0, 75.0), (0.5, 60.0), (0.0, 35.0), (-1.5, 10.0)],
    )
    return _renormalized_score([(s_sharpe, 0.40), (s_sortino, 0.35), (s_calmar, 0.25)])


def score_expectancy_and_edge(
    profit_factor: Optional[float],
    win_rate_pct: float,
    payoff_ratio: Optional[float],
    expectancy_dollars: float,
    average_notional: Optional[float] = None,
) -> Optional[int]:
    """Score statistical edge and expectancy.

    ``average_notional`` (mean entry price x quantity per trade) scales the
    dollar-expectancy anchors so a 300-share bot and a 20-share bot are judged
    on expectancy *per unit deployed*, not raw dollars. The $25 anchor was
    calibrated against a ~$25k average position; the scale factor is clamped
    to [0.25, 4] so tiny/huge notionals cannot explode the score.
    """
    s_pf = _interp_at_least(
        profit_factor,
        [(2.0, 100.0), (1.6, 90.0), (1.3, 75.0), (1.0, 55.0), (0.6, 25.0), (0.2, 5.0)],
    )
    scaled_expectancy = expectancy_dollars
    if average_notional is not None and average_notional > 0:
        factor = min(4.0, max(0.25, 25000.0 / float(average_notional)))
        scaled_expectancy = expectancy_dollars * factor
    s_exp = _interp_at_least(
        scaled_expectancy,
        [(25.0, 100.0), (0.0, 75.0), (-10.0, 50.0), (-30.0, 20.0), (-60.0, 5.0)],
    )
    s_wr = _interp_at_least(
        win_rate_pct,
        [(65.0, 95.0), (55.0, 82.0), (45.0, 68.0), (30.0, 40.0), (15.0, 15.0)],
    )
    if payoff_ratio is not None:
        s_pay = _interp_at_least(
            payoff_ratio,
            [(2.0, 95.0), (1.4, 82.0), (1.0, 65.0), (0.5, 40.0), (0.2, 15.0)],
        )
        s_edge = (0.60 * s_wr + 0.40 * s_pay) if (s_wr is not None and s_pay is not None) else s_wr
    else:
        s_edge = s_wr

    return _renormalized_score([(s_pf, 0.45), (s_exp, 0.30), (s_edge, 0.25)])


def score_capital_preservation(
    max_drawdown_pct: Optional[float],
    mdd_reduction_vs_benchmark_pct: Optional[float],
) -> Optional[int]:
    """Score drawdown protection and capital preservation relative to Buy & Hold."""
    abs_dd = abs(max_drawdown_pct) if max_drawdown_pct is not None else None
    s_dd = _interp_at_most(
        abs_dd,
        [(1.0, 100.0), (4.0, 95.0), (5.0, 90.0), (8.0, 86.0), (12.0, 78.0), (16.0, 65.0), (22.0, 45.0), (35.0, 15.0)],
    )
    s_rel = _interp_at_least(
        mdd_reduction_vs_benchmark_pct,
        [(50.0, 100.0), (30.0, 85.0), (10.0, 70.0), (0.0, 60.0), (-25.0, 25.0), (-50.0, 5.0)],
    )
    return _renormalized_score([(s_dd, 0.60), (s_rel, 0.40)])


# ---------------------------------------------------------------------------
# Measurement helpers (derive real execution metrics from logged trades)
# ---------------------------------------------------------------------------

def compute_annualized_return_pct(daily_returns: List[float]) -> Optional[float]:
    """Annualized *compound* return (%) from daily returns, using trading-day scaling."""
    n = len(daily_returns)
    if n == 0:
        return None
    growth = 1.0
    for r in daily_returns:
        growth *= (1.0 + r)
    if growth <= 0.0:
        return None
    return round((growth ** (TRADING_DAYS_PER_YEAR / n) - 1.0) * 100.0, 2)


def compute_annualized_volatility_pct(daily_returns: List[float]) -> Optional[float]:
    """Annualized realized volatility (%) from daily returns."""
    n = len(daily_returns)
    if n < 2:
        return None
    mean = sum(daily_returns) / n
    variance = sum((r - mean) ** 2 for r in daily_returns) / (n - 1)
    if variance <= 0:
        return None
    return round(math.sqrt(variance) * math.sqrt(TRADING_DAYS_PER_YEAR) * 100.0, 2)


def build_continuous_daily_returns(
    daily_pnl: Dict[str, float],
    capital: float,
    period_start: datetime,
    now: datetime,
) -> Tuple[List[float], int]:
    """Build a continuous weekday return series across the whole period window.

    Days without realized P&L are represented as zero-return sessions instead
    of being dropped. Otherwise a few active days get annualized as if they
    were the entire window, inflating Sharpe/Calmar and misstating drawdown
    (Issue #146 F4). Weekends are skipped so the series aligns with the 252
    trading-day annualization factor used by the ratio helpers.

    Returns ``(returns, active_days)`` where ``active_days`` counts only days
    that actually had realized P&L; that count gates ratio computation.
    """
    if capital <= 0:
        return [], 0
    start_date = period_start.date()
    end_date = now.date()
    if end_date < start_date:
        return [], 0

    # Map realized P&L onto weekday sessions. Weekend-dated fills (paper mode /
    # crypto) roll onto the next weekday so their P&L is not silently dropped.
    pnl_by_session: Dict[str, float] = {}
    for key, value in daily_pnl.items():
        try:
            day = date.fromisoformat(key)
        except (ValueError, TypeError):
            continue
        if day < start_date or day > end_date:
            continue
        while day.weekday() >= 5:
            day += timedelta(days=1)
        if day > end_date:
            day = end_date
            while day.weekday() >= 5:
                day -= timedelta(days=1)
        session_key = day.isoformat()
        pnl_by_session[session_key] = pnl_by_session.get(session_key, 0.0) + value

    returns: List[float] = []
    current = start_date
    while current <= end_date:
        if current.weekday() < 5:  # Monday .. Friday
            returns.append(pnl_by_session.get(current.isoformat(), 0.0) / capital)
        current += timedelta(days=1)

    return returns, len(pnl_by_session)


def _series_start_for(daily_pnl: Dict[str, float], period_start: datetime) -> datetime:
    """Start of the return-series window: the first traded session.

    Zero-filling from the *period* start (e.g. Jan 1 for YTD, 2020 for ALL)
    while subtracting the risk-free rate on every pre-trading idle day
    systematically depresses Sharpe/Sortino — live evidence: identical trades
    scored Sharpe -8.00 under ALL vs -4.12 under YTD, and profitable bots
    (CAT +$1,146) showed negative Sharpe until the window was trimmed to
    their first trade (+1.27). The benchmark side already trims to the first
    traded session; the engine series now does the same. Quiet days *after*
    the first trade remain zero-filled (Issue #146 F4 preserved).
    """
    first: Optional[date] = None
    for key in daily_pnl:
        try:
            day = date.fromisoformat(key)
        except (TypeError, ValueError):
            continue
        if first is None or day < first:
            first = day
    if first is None:
        return period_start
    first_dt = datetime(first.year, first.month, first.day, tzinfo=timezone.utc)
    return max(period_start, first_dt)


def _trade_side(trade: Dict[str, Any]) -> str:
    """Return ``"long"``/``"short"`` for a logged trade (default long)."""
    meta = trade.get("analysis_metadata")
    side = ""
    if isinstance(meta, dict):
        side = str(meta.get("side") or "").strip().lower()
    if side not in ("long", "short"):
        side = str(trade.get("side") or "").strip().lower()
    if side in ("long", "short"):
        return side
    return "short" if trade.get("bucketType") == "Downward" else "long"


def _extract_adverse_slippage(trade: Dict[str, Any]) -> Optional[float]:
    """Signed per-share *adverse* slippage vs the arrival midpoint.

    Positive means the fill was worse than the midpoint quoted at order
    submit (paid above mid to buy / sold below mid to sell); negative means
    the fill was favourable. Only the arrival-mid fields
    (``entryExecutionReferencePrice`` / ``exitExecutionReferencePrice``,
    written by the bots' execution manager) support causal slippage
    analysis — the legacy signal-price ``slippage`` total is an unsigned
    magnitude that counts favourable fills as cost, so it is deliberately
    not used here. The exit leg is skipped when the exit price itself is a
    signal-price fallback (unconfirmed), since there was no fill to measure.

    Returns ``None`` when no leg was measured; the engine never invents a
    slippage estimate.
    """
    def _pos_float(value: Any) -> Optional[float]:
        try:
            num = float(value)
        except (TypeError, ValueError):
            return None
        return num if _is_finite_number(num) and num > 0 else None

    side = _trade_side(trade)
    total = 0.0
    legs = 0

    entry_fill = _pos_float(trade.get("entryPrice"))
    entry_mid = _pos_float(trade.get("entryExecutionReferencePrice"))
    if entry_fill is not None and entry_mid is not None:
        total += (entry_fill - entry_mid) if side == "long" else (entry_mid - entry_fill)
        legs += 1

    if _is_fill_confirmed(trade) is not False:
        exit_fill = _pos_float(trade.get("exitPrice"))
        exit_mid = _pos_float(trade.get("exitExecutionReferencePrice"))
        if exit_fill is not None and exit_mid is not None:
            total += (exit_mid - exit_fill) if side == "long" else (exit_fill - exit_mid)
            legs += 1

    return round(total, 4) if legs else None


def _benchmark_metrics_since(
    price_series: Optional[List[float]],
    series_dates: Optional[List[Any]],
    start_key: str,
) -> Tuple[Optional[float], Optional[float]]:
    """(max drawdown, annualised vol) for closes on/after ``start_key``.

    ``start_key`` is an ISO ``yyyy-mm-dd`` session date (the first traded
    session). Returns ``(None, None)`` when dates are missing/mismatched or
    fewer than two closes fall in the window, so callers keep the
    full-period benchmark rather than fabricate a windowed one.
    """
    if not price_series or not series_dates or len(series_dates) != len(price_series):
        return None, None
    closes: List[float] = []
    for close, when in zip(price_series, series_dates):
        try:
            day = when.date() if hasattr(when, "date") and not isinstance(when, str) else date.fromisoformat(str(when)[:10])
        except (TypeError, ValueError):
            return None, None
        if day.isoformat() >= start_key:
            closes.append(float(close))
    if len(closes) < 2:
        return None, None
    bench_returns = [
        (closes[i] - closes[i - 1]) / closes[i - 1]
        for i in range(1, len(closes))
        if closes[i - 1]
    ]
    return calculate_max_drawdown(closes), compute_annualized_volatility_pct(bench_returns)


def _extract_quantity(trade: Dict[str, Any]) -> Optional[float]:
    """Return the logged share quantity if present, else ``None``."""
    meta = trade.get("analysis_metadata")
    if isinstance(meta, dict) and meta.get("quantity") is not None:
        try:
            return float(meta["quantity"])
        except (ValueError, TypeError):
            return None
    return None


_PARTIAL_REASON_MARKERS = ("scale_out_partial", "partial_scale_out", "partial_exit")


def _is_partial_reason(reason: Any) -> bool:
    """True when an exit reason designates a partial (trim) leg."""
    if not isinstance(reason, str):
        return False
    lowered = reason.lower()
    return any(marker in lowered for marker in _PARTIAL_REASON_MARKERS)


def _leg_reason(trade: Dict[str, Any]) -> str:
    reason = trade.get("reason") or trade.get("exitReason") or trade.get("exit_reason")
    if isinstance(reason, str) and reason.strip():
        return reason
    meta = trade.get("analysis_metadata")
    if isinstance(meta, dict) and isinstance(meta.get("exit_reason"), str):
        return meta["exit_reason"]
    return ""


def _position_key(trade: Dict[str, Any]) -> Any:
    """Group key identifying the position a trade leg belongs to.

    Primary: entry order id (all legs of one position share it). Fallback:
    (entryTime, bucket_id) for legacy legs without an entry order id. Legs
    with neither are unique per document so they are never merged.
    """
    entry_oid = trade.get("entryOrderId")
    if entry_oid is None:
        entry_oid = trade.get("entry_order_id")
    if entry_oid is not None and str(entry_oid).strip() != "":
        # Entry-date suffix guards against recycled broker order ids merging
        # unrelated positions months apart; legs of one position share the
        # exact entry timestamp.
        _meta0 = trade.get("analysis_metadata")
        _meta0 = _meta0 if isinstance(_meta0, dict) else {}
        _entry_ts = str(trade.get("entryTime") or _meta0.get("entry_time") or "")
        return ("oid", str(entry_oid), _entry_ts[:10])
    meta = trade.get("analysis_metadata")
    meta = meta if isinstance(meta, dict) else {}
    entry_time = trade.get("entryTime") or meta.get("entry_time")
    if entry_time:
        bucket_id = meta.get("bucket_id", trade.get("bucketId"))
        return ("et", str(entry_time), str(bucket_id))
    return ("doc", id(trade))


def _leg_gross_pnl(trade: Dict[str, Any]) -> Optional[float]:
    """Pre-expense gross P&L of one leg from its persisted pnl_breakdown."""
    breakdown = trade.get("pnl_breakdown")
    if not isinstance(breakdown, dict):
        return None
    total = 0.0
    seen = False
    for key in ("stock_gross", "option_pnl"):
        value = breakdown.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)):
            total += float(value)
            seen = True
    return total if seen else None


def _position_commission(legs: List[Dict[str, Any]]) -> float:
    """Commission for ONE position (not per leg).

    Legs with an explicitly recorded commission/IBKR commission are summed
    (they are actuals); otherwise the estimate is computed once on the
    position's total quantity instead of the $2 minimum being charged per
    leg. Mirrors ``estimate_trade_commission`` fallback economics.
    """
    total_qty = 0.0
    explicit_total = 0.0
    has_explicit = False
    for leg in legs:
        qty = _extract_quantity(leg)
        if qty is not None and qty > 0:
            total_qty += float(qty)
        commission = leg.get("commission")
        validation = leg.get("validation") if isinstance(leg.get("validation"), dict) else {}
        ibkr_commission = validation.get("ibkr_commission") if validation else None
        for candidate in (commission, ibkr_commission):
            if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
                explicit_total += float(candidate)
                has_explicit = True
                break
    if has_explicit:
        return round(explicit_total, 2)
    if total_qty <= 0:
        total_qty = 20.0
    return round(max(1.00, total_qty * 0.005) * 2.0, 2)


def _is_shadow_bot(cfg: Any) -> bool:
    """True for shadow-only bots (signals recorded, no orders by design).

    ``main._bot_configs_with_capital`` stamps an explicit ``shadow_only``
    flag (daily_swing strategy without the allow-orders gate); the
    description fallback covers configs that bypass that enrichment.
    """
    if not isinstance(cfg, dict):
        return False
    explicit = cfg.get("shadow_only")
    if explicit is not None:
        return bool(explicit)
    strategy = str(cfg.get("strategy") or "").strip().lower()
    if strategy != "daily_swing":
        return False
    if cfg.get("daily_swing_allow_orders") is True:
        return False
    return "shadow" in str(cfg.get("description") or "").lower()


def _is_fill_confirmed(trade: Dict[str, Any]) -> Optional[bool]:
    """Return whether the exit price is backed by a real IBKR execution.

    ``True``  -> explicit ``ibkr_execution`` provenance (confirmed), or
    ``reconciled_ibkr_execution`` (price corrected from broker executions
    after the fact — broker-verified, so confirmed despite a stale
    ``unconfirmedFill`` flag from the original booking).
    ``False`` -> explicitly flagged as a signal-price fallback (unconfirmed).
    ``None``  -> no provenance recorded (legacy trade / unmeasured).

    Only explicit broker provenance counts. Treating a missing field as
    confirmed would fabricate a 100% fill-confirmation rate for trades the
    engine cannot actually verify (Issue #146 F2).
    """
    meta = trade.get("analysis_metadata")
    source = trade.get("exitPriceSource")
    if source is None and isinstance(meta, dict):
        source = meta.get("exit_price_source")
    if source == "reconciled_ibkr_execution":
        return True

    if trade.get("unconfirmedFill") is True:
        return False
    if isinstance(meta, dict) and meta.get("unconfirmed_fill") is True:
        return False

    if source == "signal_price" or source == "signal_fallback":
        return False
    if source == "ibkr_execution":
        return True
    # No recorded provenance -> genuinely unmeasured.
    return None


def _first_present(trade: Dict[str, Any], keys: Tuple[str, ...]) -> Optional[Dict[str, Any]]:
    for key in keys:
        val = trade.get(key)
        if isinstance(val, dict):
            return val
    return None


def _format_value(value: Optional[float], suffix: str = "", decimals: int = 2) -> str:
    if value is None:
        return "N/A"
    return f"{value:.{decimals}f}{suffix}"


def _compare_status(engine_value: Optional[float], benchmark_value: Optional[float],
                    higher_is_better: bool = True) -> str:
    if engine_value is None or benchmark_value is None:
        return "UNMEASURED"
    if higher_is_better:
        return "BEATING" if engine_value >= benchmark_value else "LAGGING"
    return "BEATING" if engine_value <= benchmark_value else "LAGGING"


def _gated_status(engine_value: Optional[float], benchmark_value: Optional[float],
                  higher_is_better: bool, sample_size: Optional[int],
                  min_samples: int) -> str:
    """BEATING/LAGGING only when the effective sample clears the gate.

    A measured value from a handful of orders/evaluations is still displayed,
    but no institutional verdict is attached until ``min_samples`` samples
    back it (see ``MIN_EXECUTION_ORDERS_FOR_VERDICT``).
    """
    if sample_size is not None and sample_size < min_samples:
        return "UNMEASURED"
    return _compare_status(engine_value, benchmark_value, higher_is_better)


def _sample_basis(value: Optional[float], sample_size: Optional[int],
                  min_samples: int) -> str:
    """Metrics-basis label honouring the minimum-sample gates."""
    if value is None:
        return "unavailable"
    if sample_size is not None and sample_size < min_samples:
        return "insufficient_sample"
    return "measured"


def _cap_score_without_risk(score: Optional[int],
                            risk_score: Optional[int]) -> Optional[int]:
    """Cap a grade-bearing score at the top of the B band (77) when the
    risk-adjusted pillar could not be measured.

    Renormalizing pillars away previously let a bot with PF < 1 and negative
    expectancy grade A/B+ purely on execution + drawdown (drawdown itself
    flattered by idle capital). An unmeasured risk pillar must not be
    silently treated as neutral evidence for a top grade.
    """
    if score is None:
        return None
    if risk_score is None:
        return min(score, 77)
    return score


def _build_empty_machinery_report() -> EngineMachineryReport:
    empty_metrics = [
        BenchmarkComparisonMetric(
            name="Signal Age (Entry Confirmation Delay)",
            category="LATENCY",
            engine_value=None,
            engine_formatted="--",
            benchmark_name="Informational (tick-confirmation queue)",
            benchmark_value=None,
            benchmark_formatted="—",
            status="UNMEASURED",
            data_basis="unavailable",
            description="Mean delay from crossover detection (signal_time) to order submit. Includes the deliberate tick-confirmation dwell, so it is reported informationally with no latency SLA.",
        ),
        BenchmarkComparisonMetric(
            name="Execution Duration (Limit-Escalation Dwell)",
            category="LATENCY",
            engine_value=None,
            engine_formatted="--",
            benchmark_name="Informational (patient limit escalation)",
            benchmark_value=None,
            benchmark_formatted="—",
            status="UNMEASURED",
            data_basis="unavailable",
            description="Mean ExecutionManager.execute duration. Includes intentional patient limit-escalation waiting for fills, so it is not comparable to DMA order latency.",
        ),
        BenchmarkComparisonMetric(
            name="Tail Latency & Jitter (p99)",
            category="TAIL_JITTER",
            engine_value=None,
            engine_formatted="--",
            benchmark_name="F5 Cascade Gate (bots)",
            benchmark_value=F5_CASCADE_P99_BUDGET_US,
            benchmark_formatted="Cascade p99 ≤ 500 ms | Queue < 50 ms",
            status="UNMEASURED",
            data_basis="unavailable",
            description="Worst-interval p99 of the exit condition check cascade (F5 gate: ≤500 ms) and execution thread queue wait.",
        ),
        BenchmarkComparisonMetric(
            name="Adverse Selection / Markout (+30s)",
            category="MARKOUT",
            engine_value=None,
            engine_formatted="--",
            benchmark_name="Rule 605 Alpha Markout",
            benchmark_value=0.0,
            benchmark_formatted="> 0.0 bps (Favorable)",
            status="UNMEASURED",
            data_basis="unavailable",
            description="Signed post-entry price move from fill price at +1s, +5s, +30s (+ = favorable, - = adverse).",
        ),
        BenchmarkComparisonMetric(
            name="Order-State Reconciliation Lag",
            category="RECONCILIATION",
            engine_value=None,
            engine_formatted="--",
            benchmark_name="Zero-Desync Standard",
            benchmark_value=0.0,
            benchmark_formatted="0 events",
            status="UNMEASURED",
            data_basis="unavailable",
            description="Buckets entering post-submit broker reconciliation due to unconfirmed broker fills (F4).",
        ),
        BenchmarkComparisonMetric(
            name="Technical Concurrency / Non-Blocking",
            category="CONCURRENCY",
            engine_value=None,
            engine_formatted="--",
            benchmark_name="Non-Blocking Architecture",
            benchmark_value=0.0,
            benchmark_formatted="0 blocked / 0 errors",
            status="UNMEASURED",
            data_basis="unavailable",
            description="Exits delayed behind blocking entries (F2) and asyncio/ib_insync event loop errors (F4).",
        ),
        BenchmarkComparisonMetric(
            name="Broker Calls on Hot Path",
            category="HOT_PATH",
            engine_value=None,
            engine_formatted="--",
            benchmark_name="Hot-Path Hygiene (F1)",
            benchmark_value=0.0,
            benchmark_formatted="0 calls",
            status="UNMEASURED",
            data_basis="unavailable",
            description="Live broker quote round-trips executed on the critical tick evaluation path.",
        ),
        BenchmarkComparisonMetric(
            name="Decision-Path Cost",
            category="DECISION_COST",
            engine_value=None,
            engine_formatted="--",
            benchmark_name="F5 Cascade Gate (bots)",
            benchmark_value=F5_CASCADE_P99_BUDGET_US,
            benchmark_formatted="p99 ≤ 500 ms (F5)",
            status="UNMEASURED",
            data_basis="unavailable",
            description="Worst-interval cascade p99 (cascade_ns) and evaluation throughput, judged against the bots' F5 gate (p99 ≤ 500 ms).",
        ),
    ]
    return EngineMachineryReport(
        is_available=False,
        data_basis="unavailable",
        scope_note="Live / Paper only (virtual clock in replay)",
        metrics=empty_metrics,
    )


def _item_mode(item: Any) -> Optional[str]:
    """``trading_mode`` carried by a metrics/order record (or its snapshot)."""
    if not isinstance(item, dict):
        return None
    for source in (item, item.get("snapshot") if isinstance(item.get("snapshot"), dict) else {}):
        if not isinstance(source, dict):
            continue
        for key in ("trading_mode", "mode"):
            value = source.get(key)
            if isinstance(value, str) and value.strip().lower() in ("paper", "live"):
                return value.strip().lower()
    return None


def _summarize_execution_metrics(
    raw_data: Any,
    bot_scope: str = "ALL",
    period_start: Optional[datetime] = None,
    mode: str = "all",
    orders_data: Any = None,
) -> Tuple[Optional[float], Optional[float], Optional[float], EngineMachineryReport]:
    """
    Summarize execution-metrics intervals and order records (Issue #300).

    ``orders_data`` is the standalone ``execution_orders`` collection stream
    (one document per order, written by the bots' metrics transport). Order
    records embedded in interval snapshots are still honoured and de-duplicated
    against the standalone stream. ``mode`` filters to telemetry stamped with
    that mode; unstamped legacy records are excluded from a paper/live view
    because their provenance cannot be established.

    Returns:
        (effective_over_quoted_ratio_pct, rejection_rate_pct, fill_rate_pct, machinery_report)
    """
    if not raw_data and not orders_data:
        return None, None, None, _build_empty_machinery_report()

    raw_orders: List[Dict[str, Any]] = []
    raw_intervals: List[Dict[str, Any]] = []

    def _ingest_record(rec: Any) -> None:
        if not isinstance(rec, dict):
            return
        if rec.get("type") == "order" or (
            "spread_at_execution" in rec and "counters" not in rec and "snapshot" not in rec
        ):
            raw_orders.append(rec)
            return

        parent_ts = rec.get("ts") or rec.get("timestamp")
        parent_sym = rec.get("symbol")
        parent_mode = _item_mode(rec)

        for order_key in ("orders", "order_records"):
            nested_orders = rec.get(order_key)
            if isinstance(nested_orders, list):
                for order in nested_orders:
                    if not isinstance(order, dict):
                        continue
                    item = dict(order)
                    if not item.get("ts") and not item.get("timestamp") and parent_ts:
                        item["ts"] = parent_ts
                    if not item.get("symbol") and parent_sym:
                        item["symbol"] = parent_sym
                    if _item_mode(item) is None and parent_mode:
                        item["trading_mode"] = parent_mode
                    raw_orders.append(item)

        snap = rec.get("snapshot")
        if isinstance(snap, dict):
            # Preserve parent document timestamp and symbol when unwrapping
            # Firestore execution_metrics snapshots so period/scope filtering works.
            iv = dict(snap)
            if not iv.get("ts") and not iv.get("timestamp") and parent_ts:
                iv["ts"] = parent_ts
            if not iv.get("symbol") and parent_sym:
                iv["symbol"] = parent_sym
            if _item_mode(iv) is None and parent_mode:
                iv["trading_mode"] = parent_mode
            raw_intervals.append(iv)
        elif "counters" in rec or "latency" in rec or ("orders" not in rec and "order_records" not in rec):
            raw_intervals.append(rec)

    if isinstance(raw_data, dict):
        if "orders" in raw_data and isinstance(raw_data["orders"], list):
            raw_orders.extend(raw_data["orders"])
        if "order_records" in raw_data and isinstance(raw_data["order_records"], list):
            raw_orders.extend(raw_data["order_records"])
        if "intervals" in raw_data and isinstance(raw_data["intervals"], list):
            raw_intervals.extend(raw_data["intervals"])
        if "snapshots" in raw_data and isinstance(raw_data["snapshots"], list):
            raw_intervals.extend(raw_data["snapshots"])
        if "records" in raw_data and isinstance(raw_data["records"], list):
            for rec in raw_data["records"]:
                _ingest_record(rec)
        if "counters" in raw_data or "latency" in raw_data:
            raw_intervals.append(raw_data)
    elif isinstance(raw_data, list):
        for rec in raw_data:
            _ingest_record(rec)

    # Standalone per-order stream (execution_orders collection): flat order
    # records, optionally nested under orders/order_records/records keys.
    # These are the authoritative order sample for period windows — embedded
    # copies exist only in whichever interval snapshots happen to be sampled.
    def _ingest_orders_data(data: Any) -> None:
        if isinstance(data, dict):
            for key in ("orders", "order_records"):
                value = data.get(key)
                if isinstance(value, list):
                    for rec in value:
                        _ingest_record(rec)
            records = data.get("records")
            if isinstance(records, list):
                for rec in records:
                    _ingest_record(rec)
            if "order_id" in data or "spread_at_execution" in data or "success" in data:
                raw_orders.append(dict(data))
        elif isinstance(data, list):
            for rec in data:
                if isinstance(rec, dict) and any(
                    key in rec
                    for key in (
                        "success", "timeout", "market_fallback", "order_id",
                        "total_execute_ns", "execution_time_seconds", "method",
                        "action", "fill_price", "slippage", "spread_at_execution",
                    )
                ) and "snapshot" not in rec and "counters" not in rec:
                    raw_orders.append(dict(rec))
                else:
                    _ingest_record(rec)

    _ingest_orders_data(orders_data)

    # De-duplicate orders seen both embedded and standalone. Keyed on broker
    # order identity when present, else (symbol, ts, action, fill, execute ns).
    _seen_orders = set()
    _deduped_orders: List[Dict[str, Any]] = []
    for _order in raw_orders:
        _oid = _order.get("order_id")
        _ots = str(_order.get("ts") or _order.get("timestamp") or "")
        if _oid is not None:
            _key = ("oid", str(_order.get("symbol") or "").upper(), _oid)
        elif _ots:
            _key = (
                "sig",
                str(_order.get("symbol") or "").upper(),
                _ots,
                str(_order.get("action") or ""),
                str(_order.get("side") or ""),
                str(_order.get("fill_price")),
                str(_order.get("total_execute_ns")),
                str(_order.get("spread_at_execution")),
                str(_order.get("slippage")),
                str(_order.get("success")),
                str(_order.get("timeout")),
                str(_order.get("method")),
            )
        else:
            _key = None
        if _key is not None:
            if _key in _seen_orders:
                continue
            _seen_orders.add(_key)
        _deduped_orders.append(_order)
    raw_orders = _deduped_orders

    norm_scope = (bot_scope or "ALL").upper().strip()
    norm_mode = (mode or "all").lower().strip()
    if norm_mode == "both":
        norm_mode = "all"

    def _match_scope(item: Dict[str, Any]) -> bool:
        if norm_scope == "ALL":
            return True
        sym = (item.get("symbol") or (item.get("snapshot") or {}).get("symbol") or "").upper().strip()
        return not sym or sym == norm_scope

    def _match_period(item: Dict[str, Any]) -> bool:
        if period_start is None:
            return True
        raw_ts = item.get("ts") or item.get("timestamp")
        if not raw_ts:
            return True
        dt = parse_iso_datetime(raw_ts)
        if dt and dt < period_start:
            return False
        return True

    def _match_mode(item: Dict[str, Any]) -> bool:
        if norm_mode not in ("paper", "live"):
            return True
        # Unstamped legacy records cannot be attributed to a mode; excluding
        # them from a single-mode view is deliberate (they remain in "all").
        return _item_mode(item) == norm_mode

    orders = [
        o for o in raw_orders
        if _match_scope(o) and _match_period(o) and _match_mode(o)
    ]
    intervals = [
        i for i in raw_intervals
        if _match_scope(i) and _match_period(i) and _match_mode(i)
    ]

    if not orders and not intervals:
        return None, None, None, _build_empty_machinery_report()

    # Honest telemetry coverage: span of the records actually summarised.
    _window_dts = [
        dt for dt in (
            parse_iso_datetime(item.get("ts") or item.get("timestamp"))
            for item in (*orders, *intervals)
        ) if dt
    ]
    telemetry_window_start = min(_window_dts).isoformat() if _window_dts else None
    telemetry_window_end = max(_window_dts).isoformat() if _window_dts else None

    # Part A: The 3 execution metrics
    eq_ratio: Optional[float] = None
    valid_eq_orders = [
        o for o in orders
        if o.get("spread_at_execution") is not None
        and float(o.get("spread_at_execution") or 0.0) > 0
        and o.get("slippage") is not None
    ]
    if valid_eq_orders:
        total_eff = sum(2.0 * abs(float(o["slippage"])) for o in valid_eq_orders)
        total_quoted = sum(float(o["spread_at_execution"]) for o in valid_eq_orders)
        if total_quoted > 0:
            eq_ratio = round((total_eff / total_quoted) * 100.0, 1)

    # Rejection/fill denominators exclude pre-submit failures (validation,
    # unhealthy connection, expired signal window — the order never reached
    # the broker, so it is neither a broker rejection nor a fill attempt).
    # A market-fallback order that filled is a fill, not a rejection; a
    # timeout is captured via success=False. (Previously every
    # market_fallback counted as rejected even when it filled.)
    submitted_orders = [o for o in orders if o.get("pre_submit_failure") is not True]
    eq_sample_size = len(valid_eq_orders)
    fill_sample_size = len(submitted_orders)

    rejection_rate: Optional[float] = None
    if submitted_orders:
        rejected = sum(
            1 for o in submitted_orders
            if o.get("broker_rejected") is True
            or o.get("success") is False
        )
        rejection_rate = round((rejected / len(submitted_orders)) * 100.0, 2)

    fill_rate: Optional[float] = None
    if submitted_orders:
        filled = sum(1 for o in submitted_orders if o.get("success") is True)
        fill_rate = round((filled / len(submitted_orders)) * 100.0, 2)
    elif intervals:
        submitted = sum((iv.get("snapshot") or iv).get("counters", {}).get("orders_submitted", 0) for iv in intervals)
        if submitted > 0:
            flush_errs = sum((iv.get("snapshot") or iv).get("counters", {}).get("flush_errors", 0) for iv in intervals)
            fill_rate = round(max(0.0, min(100.0, ((submitted - flush_errs) / submitted) * 100.0)), 2)
            fill_sample_size = int(submitted)

    # Part B: Machinery aggregation helper functions
    def _get_series(series_name: str) -> Dict[str, Optional[float]]:
        counts = 0
        weighted_sum = 0.0
        p90_vals = []
        p99_vals = []
        max_val = None

        for iv in intervals:
            snap = iv.get("snapshot") or iv
            lat = snap.get("latency") or {}
            entry = lat.get(series_name)
            if not isinstance(entry, dict):
                continue
            n = int(entry.get("count") or 0)
            if n <= 0:
                continue
            counts += n
            mean_v = entry.get("mean")
            if mean_v is not None:
                weighted_sum += float(mean_v) * n
            p90_v = entry.get("p90")
            if p90_v is not None:
                p90_vals.append(float(p90_v))
            p99_v = entry.get("p99")
            if p99_v is not None:
                p99_vals.append(float(p99_v))
            max_v = entry.get("max")
            if max_v is not None:
                max_val = max(max_val, float(max_v)) if max_val is not None else float(max_v)

        if counts <= 0:
            return {"count": 0, "mean": None, "p90": None, "p99": None, "max": None}
        return {
            "count": counts,
            "mean": weighted_sum / counts,
            "p90": max(p90_vals) if p90_vals else None,
            "p99": max(p99_vals) if p99_vals else None,
            "max": max_val,
        }

    def _get_counter(counter_name: str) -> Optional[int]:
        if not intervals:
            return None
        total = 0
        found = False
        for iv in intervals:
            snap = iv.get("snapshot") or iv
            counters = snap.get("counters") or {}
            if counter_name in counters:
                found = True
                total += int(counters.get(counter_name) or 0)
        # Absent in every snapshot = unmeasured, not a measured zero. (The old
        # ``else 0`` fabricated BEATING verdicts for counters older snapshots
        # never carried.)
        return total if found else None

    def _counter_sample(counter_name: str) -> int:
        """Number of intervals actually carrying ``counter_name``."""
        return sum(
            1 for iv in intervals
            if counter_name in ((iv.get("snapshot") or iv).get("counters") or {})
        )

    # 1. Tick-to-Trade Latency
    sig_age_info = _get_series("signal_age_s")
    sig_age_ms = (sig_age_info["mean"] * 1000.0) if sig_age_info.get("mean") is not None else None

    exec_ns_vals = [float(o["total_execute_ns"]) for o in orders if o.get("total_execute_ns") is not None]
    exec_ms = (sum(exec_ns_vals) / len(exec_ns_vals)) / 1e6 if exec_ns_vals else None
    exec_sample = len(exec_ns_vals)
    if exec_ms is None:
        exec_s_vals = [float(o["execution_time_seconds"]) for o in orders if o.get("execution_time_seconds") is not None]
        if exec_s_vals:
            exec_ms = (sum(exec_s_vals) / len(exec_s_vals)) * 1000.0
            exec_sample = len(exec_s_vals)

    # Retained for API compatibility only; the two components are now
    # reported separately and informationally (see rows below). Summing a
    # confirmation dwell and an escalation dwell and judging the total
    # against a 150 ms DMA SLA was a category error.
    t2t_ms: Optional[float] = None
    if sig_age_ms is not None or exec_ms is not None:
        t2t_ms = round((sig_age_ms or 0.0) + (exec_ms or 0.0), 1)

    # 2. Tail Latency & Jitter
    cascade_info = _get_series("cascade_ns")
    queue_info = _get_series("queue_wait_ns")
    cascade_p99_us = round(cascade_info["p99"] / 1000.0, 1) if cascade_info.get("p99") is not None else None
    queue_p99_ms = round(queue_info["p99"] / 1e6, 2) if queue_info.get("p99") is not None else None

    # 3. Adverse Selection / Markout
    m30_info = _get_series("markout_30s_bps")
    m1 = _get_series("markout_1s_bps").get("mean")
    m5 = _get_series("markout_5s_bps").get("mean")
    m30 = m30_info.get("mean")
    markout_sample = int(m30_info.get("count") or 0)
    m1_val = round(m1, 2) if m1 is not None else None
    m5_val = round(m5, 2) if m5 is not None else None
    m30_val = round(m30, 2) if m30 is not None else None

    # 4. Reconciliation Lag
    rec_events = _get_counter("reconciliation_events")

    # 5. Technical Concurrency
    exit_blocked = _get_counter("exit_blocked_by_entry")
    loop_errors = _get_counter("event_loop_errors")

    # 6. Broker calls on hot path. ``broker_quote_calls_total`` is a cumulative
    # process counter: taking its max made the figure identical in every
    # period/mode window (all-time total of the busiest bot). Sum the
    # per-interval deltas instead; fall back to the legacy interval counter
    # for snapshots predating the interval field.
    broker_quotes: Optional[int] = None
    broker_sample = 0
    if intervals:
        _interval_quotes = [
            int((iv.get("snapshot") or iv).get("broker_quote_calls_interval") or 0)
            for iv in intervals
            if (iv.get("snapshot") or iv).get("broker_quote_calls_interval") is not None
        ]
        if _interval_quotes:
            broker_quotes = sum(_interval_quotes)
            broker_sample = len(_interval_quotes)
        else:
            broker_quotes = _get_counter("broker_quote_calls")
            broker_sample = _counter_sample("broker_quote_calls")


    # 7. Decision-Path Cost
    # The logged cascade summary exposes p90 (not p95); keep the field name
    # honest instead of implying a percentile we cannot measure (Issue #146 F11).
    cascade_p90_ns = cascade_info.get("p90")
    cascade_p90_us = round(cascade_p90_ns / 1000.0, 1) if cascade_p90_ns is not None else None
    cascade_evals = _get_counter("cascade_evaluations")

    metrics_list: List[BenchmarkComparisonMetric] = []

    # 1a/1b. Signal age and execution duration, reported separately and
    # informationally. Signal age includes the deliberate tick-confirmation
    # dwell (signal_time -> submit); execution duration includes patient
    # limit-escalation dwell. Neither is comparable to a DMA latency SLA, so
    # neither carries a BEATING/LAGGING verdict.
    metrics_list.append(BenchmarkComparisonMetric(
        name="Signal Age (Entry Confirmation Delay)",
        category="LATENCY",
        engine_value=round(sig_age_ms, 1) if sig_age_ms is not None else None,
        engine_formatted=f"{sig_age_ms:.0f} ms mean" if sig_age_ms is not None else "--",
        benchmark_name="Informational (tick-confirmation queue)",
        benchmark_value=None,
        benchmark_formatted="—",
        status="UNMEASURED",
        data_basis="measured" if sig_age_ms is not None else "unavailable",
        description="Mean delay from crossover detection (signal_time) to order submit (signal_age_s). Includes the deliberate tick-confirmation dwell; informational only.",
        sample_size=int(sig_age_info.get("count") or 0) or None,
    ))
    metrics_list.append(BenchmarkComparisonMetric(
        name="Execution Duration (Limit-Escalation Dwell)",
        category="LATENCY",
        engine_value=round(exec_ms, 1) if exec_ms is not None else None,
        engine_formatted=f"{exec_ms:.0f} ms mean" if exec_ms is not None else "--",
        benchmark_name="Informational (patient limit escalation)",
        benchmark_value=None,
        benchmark_formatted="—",
        status="UNMEASURED",
        data_basis="measured" if exec_ms is not None else "unavailable",
        description="Mean ExecutionManager.execute duration (total_execute_ns). Includes intentional patient limit-escalation waiting for fills; informational only.",
        sample_size=exec_sample or None,
    ))

    # 2. Tail Latency (F5 gate: worst-interval cascade p99 <= 500 ms)
    tail_str = "--"
    tail_status = "UNMEASURED"
    tail_basis = "unavailable"
    cascade_count = int(cascade_info.get("count") or 0)
    if cascade_p99_us is not None or queue_p99_ms is not None:
        casc_label = f"{cascade_p99_us:,.0f} µs" if cascade_p99_us is not None else "N/A"
        q_label = f"{queue_p99_ms:.1f} ms" if queue_p99_ms is not None else "N/A"
        tail_str = f"Cascade: {casc_label} | Queue: {q_label}"
        if cascade_count < MIN_SERIES_SAMPLES_FOR_VERDICT:
            tail_status = "UNMEASURED"
        else:
            tail_status = "OPTIMAL" if (cascade_p99_us is None or cascade_p99_us <= F5_CASCADE_P99_BUDGET_US) and (queue_p99_ms is None or queue_p99_ms <= 50.0) else "WARNING"
        tail_basis = "measured"

    metrics_list.append(BenchmarkComparisonMetric(
        name="Tail Latency & Jitter (p99)",
        category="TAIL_JITTER",
        engine_value=cascade_p99_us,
        engine_formatted=tail_str,
        benchmark_name="F5 Cascade Gate (bots)",
        benchmark_value=F5_CASCADE_P99_BUDGET_US,
        benchmark_formatted="Cascade p99 ≤ 500 ms | Queue < 50 ms",
        status=tail_status,
        data_basis=tail_basis,
        description="Worst-interval p99 of the exit condition check cascade (F5 gate ≤500 ms) and execution thread queue wait. Percentiles merge as the worst interval, so one bad interval governs the window.",
        sample_size=cascade_count or None,
    ))

    # 3. Markout
    markout_str = "--"
    markout_status = "UNMEASURED"
    markout_basis = "unavailable"
    if m1_val is not None or m5_val is not None or m30_val is not None:
        m1_s = f"{m1_val:+.1f} bps" if m1_val is not None else "N/A"
        m5_s = f"{m5_val:+.1f} bps" if m5_val is not None else "N/A"
        m30_s = f"{m30_val:+.1f} bps" if m30_val is not None else "N/A"
        markout_str = f"+1s: {m1_s} | +5s: {m5_s} | +30s: {m30_s}"
        # The primary judgement is the +30s markout. Without it there is no
        # basis for an OPTIMAL (or any) verdict, even if +1s/+5s were captured
        # (Issue #146 F6).
        if m30_val is None:
            markout_status = "UNMEASURED"
        else:
            markout_status = _gated_status(
                m30_val, 0.0, True, markout_sample, MIN_SERIES_SAMPLES_FOR_VERDICT,
            )
        markout_basis = "measured"

    metrics_list.append(BenchmarkComparisonMetric(
        name="Adverse Selection / Markout (+30s)",
        category="MARKOUT",
        engine_value=m30_val,
        engine_formatted=markout_str,
        benchmark_name="Rule 605 Alpha Markout",
        benchmark_value=0.0,
        benchmark_formatted="> 0.0 bps (Favorable)",
        status=markout_status,
        data_basis=markout_basis,
        description="Signed post-entry price move from fill price at +1s, +5s, +30s (+ = favorable, - = adverse).",
        sample_size=markout_sample or None,
    ))

    # 4. Reconciliation
    metrics_list.append(BenchmarkComparisonMetric(
        name="Order-State Reconciliation Lag",
        category="RECONCILIATION",
        engine_value=float(rec_events) if rec_events is not None else None,
        engine_formatted=f"{rec_events} events" if rec_events is not None else "--",
        benchmark_name="Zero-Desync Standard",
        benchmark_value=0.0,
        benchmark_formatted="0 events",
        status=("BEATING" if rec_events == 0 else "LAGGING") if rec_events is not None else "UNMEASURED",
        data_basis="measured" if rec_events is not None else "unavailable",
        description="Buckets entering post-submit broker reconciliation due to unconfirmed broker fills (F4).",
        sample_size=_counter_sample("reconciliation_events") or None,
    ))

    # 5. Technical Concurrency
    conc_str = "--"
    conc_status = "UNMEASURED"
    conc_basis = "unavailable"
    if exit_blocked is not None or loop_errors is not None:
        b_val = exit_blocked or 0
        e_val = loop_errors or 0
        conc_str = f"{b_val} blocked / {e_val} errors"
        conc_status = "BEATING" if (b_val == 0 and e_val == 0) else "LAGGING"
        conc_basis = "measured"

    metrics_list.append(BenchmarkComparisonMetric(
        name="Technical Concurrency / Non-Blocking",
        category="CONCURRENCY",
        engine_value=float((exit_blocked or 0) + (loop_errors or 0)) if (exit_blocked is not None or loop_errors is not None) else None,
        engine_formatted=conc_str,
        benchmark_name="Non-Blocking Architecture",
        benchmark_value=0.0,
        benchmark_formatted="0 blocked / 0 errors",
        status=conc_status,
        data_basis=conc_basis,
        description="Exits delayed behind blocking entries (F2) and asyncio/ib_insync event loop errors (F4).",
        sample_size=max(
            _counter_sample("exit_blocked_by_entry"),
            _counter_sample("event_loop_errors"),
        ) or None,
    ))

    # 6. Broker calls on hot path
    metrics_list.append(BenchmarkComparisonMetric(
        name="Broker Calls on Hot Path",
        category="HOT_PATH",
        engine_value=float(broker_quotes) if broker_quotes is not None else None,
        engine_formatted=f"{broker_quotes} calls" if broker_quotes is not None else "--",
        benchmark_name="Hot-Path Hygiene (F1)",
        benchmark_value=0.0,
        benchmark_formatted="0 calls",
        status=("BEATING" if broker_quotes == 0 else "LAGGING") if broker_quotes is not None else "UNMEASURED",
        data_basis="measured" if broker_quotes is not None else "unavailable",
        description="Live broker quote round-trips executed on the critical tick evaluation path (sum of per-interval deltas).",
        sample_size=broker_sample or None,
    ))

    # 7. Decision-path cost — judged by the bots' F5 gate (worst-interval
    # cascade p99 <= 500 ms), not by a sub-millisecond budget no Python tick
    # handler doing broker/governance work inline could ever meet.
    dec_str = "--"
    dec_status = "UNMEASURED"
    dec_basis = "unavailable"
    if cascade_p99_us is not None or (cascade_evals is not None and cascade_evals > 0):
        c_p = f"{cascade_p99_us:,.0f} µs p99" if cascade_p99_us is not None else "N/A"
        ev_s = f"{cascade_evals:,} evals" if cascade_evals is not None else "0 evals"
        dec_str = f"{c_p} | {ev_s}"
        dec_status = _gated_status(
            cascade_p99_us, F5_CASCADE_P99_BUDGET_US, False,
            cascade_count, MIN_SERIES_SAMPLES_FOR_VERDICT,
        ) if cascade_p99_us is not None else "UNMEASURED"
        dec_basis = "measured"

    metrics_list.append(BenchmarkComparisonMetric(
        name="Decision-Path Cost",
        category="DECISION_COST",
        engine_value=cascade_p99_us,
        engine_formatted=dec_str,
        benchmark_name="F5 Cascade Gate (bots)",
        benchmark_value=F5_CASCADE_P99_BUDGET_US,
        benchmark_formatted="p99 ≤ 500 ms (F5)",
        status=dec_status,
        data_basis=dec_basis,
        description="Exit condition check cascade worst-interval p99 (cascade_ns; p90 retained on the report) and evaluation throughput, judged against the F5 gate.",
        sample_size=cascade_count or None,
    ))

    # 7b. Cascade phase breakdown (#372 / F5 tail attribution).
    # The phase clock (`_CascadePhaseClock`) splits every `_check_exit_conditions`
    # call into consecutive laps; surfacing them here answers *which* phase owns
    # the F5 tail (e.g. option-mark refresh vs. adaptive agent), not just that the
    # tail exists. One row per phase that has samples, worst-interval p99 (the
    # same upper-envelope merge `_get_series` uses — percentiles don't merge
    # exactly across intervals). Rows only appear once phased data is present, so
    # pre-#394 scopes render identically.
    _PHASE_LABELS = [
        ("marks", "Cascade Phase · Option Mark Refresh", "F1 path: _refresh_option_marks → live option quote (the suspected F5 tail)."),
        ("adaptive", "Cascade Phase · Adaptive P&L Agent", "Adaptive P&L agent evaluation block inside the cascade."),
        ("cascade", "Cascade Phase · Priority Cascade", "11-branch exit priority cascade + shadow probes."),
        ("pnl", "Cascade Phase · P&L + Time-Held", "Combined stock+option P&L and time-held computation."),
        ("trail", "Cascade Phase · Trailing Stop", "Trailing-stop state update."),
        ("income", "Cascade Phase · Income Ratchet", "Income deferral / ratchet evaluation."),
        ("prep", "Cascade Phase · Card/Timestamp Prep", "Position-card, timestamp and bucket resolution."),
        ("governance", "Cascade Phase · Exit Governance Refresh", "Exit-governance refresh (telemetry decode, Firestore mirror, PF gate) inside the cascade."),
        ("friday", "Cascade Phase · Friday Guard", "Weekend/Friday close guard."),
        ("guard", "Cascade Phase · Position Guard", "Position-card presence / zero-share guard."),
    ]
    for _phase, _name, _desc in _PHASE_LABELS:
        _info = _get_series(f"cascade_phase_{_phase}_ns")
        if not _info or not _info.get("count"):
            continue
        _p99_us = _info["p99"] / 1000.0 if _info.get("p99") is not None else None
        _mean_us = _info["mean"] / 1000.0 if _info.get("mean") is not None else None
        _val_str = (
            f"{_p99_us:,.1f} µs p99"
            + (f" | {_mean_us:,.1f} µs mean" if _mean_us is not None else "")
        ) if _p99_us is not None else "--"
        # A single phase whose p99 alone exceeds the whole-cascade F5 budget
        # (500 ms) is, by construction, the phase holding the tail. The old
        # 500 µs per-phase budget was a units error: it condemned every phase
        # of every healthy cascade (the bots' F5 gate is in milliseconds).
        _phase_count = int(_info.get("count") or 0)
        _status = "UNMEASURED"
        if _p99_us is not None:
            _status = _gated_status(
                _p99_us, F5_CASCADE_P99_BUDGET_US, False,
                _phase_count, MIN_SERIES_SAMPLES_FOR_VERDICT,
            )
        metrics_list.append(BenchmarkComparisonMetric(
            name=_name,
            category="DECISION_COST",
            engine_value=_p99_us,
            engine_formatted=_val_str,
            benchmark_name="Phase p99 vs whole-cascade F5 budget",
            benchmark_value=F5_CASCADE_P99_BUDGET_US,
            benchmark_formatted="≤ 500 ms p99 (F5)",
            status=_status,
            data_basis="measured",
            description=_desc,
            sample_size=_phase_count or None,
        ))

    # #495/D2 (F5): direct strategy-lock hold. `cascade_ns` is only the
    # cascade nested inside the lock, so a healthy cascade p99 cannot prove the
    # F5 criterion "lock hold <= 2 s". This row appears only once bots emit the
    # probe, so older/pre-fix sessions render exactly as before.
    _lock_info = _get_series("strategy_lock_hold_ns")
    if _lock_info and _lock_info.get("count"):
        _lock_max_ms = _lock_info["max"] / 1e6 if _lock_info.get("max") is not None else None
        _lock_p99_ms = _lock_info["p99"] / 1e6 if _lock_info.get("p99") is not None else None
        _lock_val_str = (
            f"{_lock_max_ms:,.1f} ms max"
            + (f" | {_lock_p99_ms:,.1f} ms p99" if _lock_p99_ms is not None else "")
        ) if _lock_max_ms is not None else "--"
        _lock_status = "UNMEASURED"
        if _lock_max_ms is not None and int(_lock_info.get("count") or 0) >= MIN_SERIES_SAMPLES_FOR_VERDICT:
            _lock_status = "LAGGING" if _lock_max_ms > 2_000.0 else "BEATING"
        metrics_list.append(BenchmarkComparisonMetric(
            name="Strategy Lock Hold (F5)",
            category="DECISION_COST",
            engine_value=_lock_max_ms,
            engine_formatted=_lock_val_str,
            benchmark_name="Lock hold within budget (F5)",
            benchmark_value=2_000.0,
            benchmark_formatted="<= 2,000 ms max",
            status=_lock_status,
            data_basis="measured",
            description=(
                "Full _strategy_lock hold around the tick-path cascade "
                "(#495/D2). The gate also requires cascade p50 <= 50 ms / "
                "p99 <= 500 ms / max <= 2,000 ms; see scripts/cascade_f5_gate.py."
            ),
            sample_size=int(_lock_info.get("count") or 0) or None,
        ))

    has_measured = any(m.data_basis == "measured" for m in metrics_list)
    _scope_note = "Live / Paper only (virtual clock in replay)"
    if norm_mode in ("paper", "live"):
        _scope_note += f" · filtered to {norm_mode} telemetry (mode-stamped records only)"
    machinery_report = EngineMachineryReport(
        is_available=has_measured,
        data_basis="measured" if has_measured else "unavailable",
        scope_note=_scope_note,
        tick_to_trade_ms=t2t_ms,
        signal_age_ms=round(sig_age_ms, 1) if sig_age_ms is not None else None,
        execution_duration_ms=round(exec_ms, 1) if exec_ms is not None else None,
        window_start=telemetry_window_start,
        window_end=telemetry_window_end,
        interval_count=len(intervals),
        order_count=len(orders),
        eq_sample_size=eq_sample_size,
        fill_sample_size=fill_sample_size,
        cascade_p99_us=cascade_p99_us,
        queue_wait_p99_ms=queue_p99_ms,
        markout_1s_bps=m1_val,
        markout_5s_bps=m5_val,
        markout_30s_bps=m30_val,
        reconciliation_events=rec_events,
        exit_blocked_by_entry=exit_blocked,
        event_loop_errors=loop_errors,
        broker_quote_calls=broker_quotes,
        cascade_p90_us=cascade_p90_us,
        cascade_evaluations=cascade_evals,
        metrics=metrics_list,
    )

    return eq_ratio, rejection_rate, fill_rate, machinery_report


# ---------------------------------------------------------------------------
# Core Engine Performance Calculator
# ---------------------------------------------------------------------------

def _resolve_account_nav(
    account_overview_data: Optional[Dict[str, Any]], norm_mode: str
) -> Optional[float]:
    """Resolve portfolio NAV from account_overview across broker and legacy keys."""
    if not isinstance(account_overview_data, dict):
        return None

    explicit_raw = account_overview_data.get("net_liquidation_value")
    explicit = float(explicit_raw) if _is_finite_number(explicit_raw) else None
    paper_raw = account_overview_data.get("paper_net_liquidation")
    live_raw = account_overview_data.get("net_liquidation")
    paper = float(paper_raw) if _is_finite_number(paper_raw) else None
    live = float(live_raw) if _is_finite_number(live_raw) else None

    if norm_mode == "paper":
        return paper if paper is not None else explicit
    if norm_mode == "live":
        return live if live is not None else explicit
    if explicit is not None:
        return explicit
    if paper is not None or live is not None:
        return (paper or 0.0) + (live or 0.0)
    return None


def calculate_engine_performance(
    trades: List[Dict[str, Any]],
    bot_overview_data: Dict[str, Any],
    bot_configs: List[Dict[str, Any]],
    account_overview_data: Optional[Dict[str, Any]] = None,
    period: str = "YTD",
    bot_scope: str = "ALL",
    mode: str = "all",
    benchmark_symbol: str = "SPY",
    benchmark_price_series: Optional[List[float]] = None,
    benchmark_series_dates: Optional[List[Any]] = None,
    history_limit: Optional[int] = None,
    now: Optional[datetime] = None,
    execution_metrics_data: Optional[Any] = None,
    execution_orders_data: Optional[Any] = None,
    include_manual: bool = False,
) -> EnginePerformanceResponse:
    """
    Evaluates engine performance per bot and across the overall portfolio.

    ``benchmark_price_series`` is an optional list of daily closing prices for
    ``benchmark_symbol`` covering the period. When supplied, buy-and-hold
    drawdown and volatility are computed from real data; otherwise they are
    reported as ``None`` (basis ``unavailable``) rather than fabricated.
    When ``benchmark_series_dates`` (parallel to the closes) is also given,
    the benchmark is trimmed to the traded window — from the first traded
    session onward — so a period that starts before the engine first traded
    does not credit the engine with drawdown "avoided" while it was flat.

    Produces the scorecard, public benchmark comparisons, and actionable
    diagnostics. Metrics that cannot be measured are returned as ``None``.

    Trades entered manually from the dashboard and positions closed manually
    are operator verification/trial actions, not strategy evidence. They are
    dropped by default (see ``is_manual_trade``) and counted in the response;
    ``include_manual=True`` restores the legacy all-trades behaviour.
    """
    if now is None:
        now = datetime.now(timezone.utc)

    norm_mode = (mode or "all").lower().strip()
    if norm_mode not in ("paper", "live", "all", "both"):
        norm_mode = "all"
    if norm_mode == "both":
        norm_mode = "all"

    # Fingerprint every input that affects the result. Length-only keys (the
    # old behaviour) return stale scorecards when data changes without changing
    # shape within the TTL window (Issue #146 F12). ``now`` is deliberately
    # excluded: it advances every request and would defeat the cache.
    payload_key = _payload_fingerprint(
        trades, bot_overview_data, bot_configs, account_overview_data,
        benchmark_price_series, benchmark_series_dates, history_limit,
        execution_metrics_data, execution_orders_data,
    )
    cache_key = (
        f"perf_{period}_{bot_scope}_{benchmark_symbol}_{norm_mode}_{include_manual}_{payload_key}"
    )
    with _perf_cache_lock:
        if cache_key in _perf_cache:
            entry = _perf_cache[cache_key]
            age = (now - entry["timestamp"]).total_seconds()
            if age < CACHE_TTL_SECONDS:
                cached_resp: EnginePerformanceResponse = entry["data"].model_copy(deep=True)
                cached_resp.cached = True
                cached_resp.cache_age_seconds = round(age, 1)
                return cached_resp
            # Stale entry: remove it now so it cannot accumulate indefinitely.
            del _perf_cache[cache_key]

    period_start = get_period_start_date(period, now)

    # Filter trades. Operator verification/trial trades are excluded from every
    # statistic: both manual dashboard entries and manual closures (dashboard,
    # CLI, console, kill-switch). They still appear in Trade History / P&L.
    filtered_trades: List[Dict[str, Any]] = []
    manual_trades_excluded = 0
    manual_trades_excluded_pnl = 0.0
    for t in trades:
        ts = parse_iso_datetime(t.get("timestamp"))
        if not ts or ts < period_start:
            continue

        trade_mode = (t.get("trading_mode") or "").lower().strip()
        if norm_mode == "paper" and trade_mode != "paper":
            continue
        if norm_mode == "live" and trade_mode != "live":
            continue

        if not include_manual and is_manual_trade(t):
            manual_trades_excluded += 1
            try:
                manual_trades_excluded_pnl += float(t.get("profitLoss") or 0.0)
            except (TypeError, ValueError):
                pass
            continue

        filtered_trades.append(t)

    # Data freshness/coverage of the trades actually evaluated. This is what the
    # UI should show as "as of" instead of the browser fetch time; it stays None
    # when nothing is in scope so no freshness is ever fabricated.
    _ok_ts = [ts for ts in (parse_iso_datetime(t.get("timestamp")) for t in filtered_trades) if ts]
    data_as_of = max(_ok_ts).isoformat() if _ok_ts else None
    data_oldest = min(_ok_ts).isoformat() if _ok_ts else None

    # The supplied history is capped by the backend query; if we received exactly
    # the cap, older trades may exist but were not evaluated.
    history_truncated = bool(history_limit is not None and len(trades) >= history_limit)

    # Normalize configs
    configs_list = list(bot_configs.values()) if isinstance(bot_configs, dict) else (bot_configs or [])
    config_by_sym = {c.get("symbol", "").upper(): c for c in configs_list if c.get("symbol")}

    # Universe = configured symbols + symbols that actually traded (no synthetic defaults)
    trade_symbols = {
        (t.get("symbol") or t.get("botName") or "").upper().strip() for t in filtered_trades
    }
    trade_symbols.discard("")
    all_symbols = sorted(set(config_by_sym.keys()) | trade_symbols)

    # Bucket trades per symbol
    trades_by_sym: Dict[str, List[Dict[str, Any]]] = {sym: [] for sym in all_symbols}
    for t in filtered_trades:
        sym = (t.get("symbol") or t.get("botName") or "").upper().strip()
        if not sym:
            continue
        trades_by_sym.setdefault(sym, []).append(t)

    # -----------------------------------------------------------------------
    # Benchmark series (real data when provided)
    # -----------------------------------------------------------------------
    benchmark_mdd: Optional[float] = None
    benchmark_volatility: Optional[float] = None
    benchmark_basis = "unavailable"
    if benchmark_price_series and len(benchmark_price_series) >= 2:
        benchmark_mdd = calculate_max_drawdown(benchmark_price_series)
        bench_returns = [
            (benchmark_price_series[i] - benchmark_price_series[i - 1]) / benchmark_price_series[i - 1]
            for i in range(1, len(benchmark_price_series))
            if benchmark_price_series[i - 1]
        ]
        benchmark_volatility = compute_annualized_volatility_pct(bench_returns)
        benchmark_basis = "measured"

    # Calculate metrics per bot.
    # Per-symbol aggregates are collected here so the portfolio view can later
    # be re-scoped to a single bot without mixing in other bots' trades.
    bot_records: List[BotPerformanceRecord] = []
    sym_daily_pnl: Dict[str, Dict[str, float]] = {}
    sym_aggregates: Dict[str, Dict[str, Any]] = {}
    unrealized_by_symbol, _ = extract_bot_overview_metrics(
        bot_overview_data=bot_overview_data,
        bot_configs=configs_list,
        mode=norm_mode,
    )

    for sym, sym_trades in trades_by_sym.items():
        cfg = config_by_sym.get(sym, {})
        bot_id = cfg.get("name", f"{sym.lower()}_sma")
        strategy = cfg.get("strategy", "sma_crossover")
        # bots.json has no capital field; resolve from bot_overview per-bucket
        # capital (long + short) or the nested capital block on bot params.
        alloc_cap = resolve_allocated_capital(sym, cfg, bot_overview_data)

        is_shadow = _is_shadow_bot(cfg)
        if sym not in config_by_sym:
            # Traded historically but no longer present in the bot config. The
            # engine keeps the historical record (so removed bots still score)
            # but labels it clearly instead of implying the bot is still live.
            sym_status = "REMOVED"
        elif is_shadow:
            # Shadow-only bot (e.g. SPY daily_swing): records signals, places
            # no orders by design. Labelled SHADOW (not idle) and excluded
            # from the allocated-capital return denominator below.
            sym_status = "SHADOW"
        else:
            sym_status = "ACTIVE" if cfg.get("enabled", True) else "PAUSED"
        sym_mode = "PAPER" if norm_mode == "paper" else ("LIVE" if norm_mode == "live" else "BOTH")

        # Position-level counting: legs are grouped by entry order (fallback
        # entry time + bucket). Closed positions (those with a terminal,
        # non-partial leg) drive win/loss/PF/expectancy; partial-only
        # positions have no terminal leg in the record and are reported
        # separately instead of being counted as standalone trades.
        legs_count = len(sym_trades)
        positions: Dict[Any, Dict[str, Any]] = {}
        sym_slippage = 0.0
        sym_slippage_shares = 0.0
        sym_reported_slippage_trades = 0
        sym_fill_confirmed = 0
        sym_fill_provenance_known = 0
        sym_validated = 0
        sym_matched = 0
        sym_notional_sum = 0.0
        sym_notional_count = 0
        daily_sym_pnl: Dict[str, float] = {}

        for tr in sym_trades:
            # P&L
            pnl = float(tr.get("profitLoss") or tr.get("total_pnl")
                        or (tr.get("stock_pnl", 0) + tr.get("option_pnl", 0)) or 0.0)

            _pos = positions.setdefault(
                _position_key(tr),
                {"legs": [], "pnl": 0.0, "gross_pnl": 0.0, "gross_ok": True, "partial_all": True},
            )
            _pos["legs"].append(tr)
            _pos["pnl"] += pnl
            _leg_gross = _leg_gross_pnl(tr)
            if _leg_gross is None:
                _pos["gross_ok"] = False
            else:
                _pos["gross_pnl"] += _leg_gross
            if not _is_partial_reason(_leg_reason(tr)):
                _pos["partial_all"] = False

            # Average deployed notional per trade (entry price x quantity) —
            # scales the expectancy-score anchors across bots of different
            # sizes. Only counted where both legs are recorded.
            _entry_px = tr.get("entryPrice")
            _qty_for_notional = _extract_quantity(tr)
            try:
                _entry_px_f = float(_entry_px) if _entry_px is not None else 0.0
            except (TypeError, ValueError):
                _entry_px_f = 0.0
            if _entry_px_f > 0 and _qty_for_notional is not None and _qty_for_notional > 0:
                sym_notional_sum += _entry_px_f * float(_qty_for_notional)
                sym_notional_count += 1
                _pos["notional_sum"] = _pos.get("notional_sum", 0.0) + _entry_px_f * float(_qty_for_notional)
                _pos["notional_count"] = _pos.get("notional_count", 0) + 1

            # Signed adverse slippage vs arrival mid, only where measured
            slip = _extract_adverse_slippage(tr)
            qty = _extract_quantity(tr)
            if slip is not None:
                shares = qty if (qty is not None and qty > 0) else 0.0
                sym_slippage += slip * shares
                sym_slippage_shares += shares
                sym_reported_slippage_trades += 1

            # Execution integrity: only trades with recorded provenance enter
            # the fill-confirmation denominator (Issue #146 F2).
            fill_status = _is_fill_confirmed(tr)
            if fill_status is not None:
                sym_fill_provenance_known += 1
                if fill_status:
                    sym_fill_confirmed += 1
            validation = _first_present(tr, ("validation",))
            if validation and validation.get("validated"):
                sym_validated += 1
                if validation.get("matches"):
                    sym_matched += 1

            # Daily bucket for Sharpe (`profitLoss` is already net of commissions)
            t_dt = parse_iso_datetime(tr.get("timestamp"))
            if t_dt:
                day_key = t_dt.strftime("%Y-%m-%d")
                daily_sym_pnl[day_key] = daily_sym_pnl.get(day_key, 0.0) + pnl

        # Aggregate positions: closed (has a terminal leg) vs partial-only.
        closed_positions = [p for p in positions.values() if not p["partial_all"]]
        partial_only_positions = [p for p in positions.values() if p["partial_all"]]
        trades_count = len(closed_positions)
        partial_only_count = len(partial_only_positions)
        partial_only_pnl = round(sum(p["pnl"] for p in partial_only_positions), 2)
        wins = 0
        losses = 0
        gross_wins = 0.0
        gross_losses = 0.0
        for _pos in closed_positions:
            if _pos["pnl"] > 0:
                wins += 1
                gross_wins += _pos["pnl"]
            elif _pos["pnl"] < 0:
                losses += 1
                gross_losses += _pos["pnl"]
        # Pre-haircut gross PF: only when every closed leg carries a
        # persisted pnl_breakdown (bots write it from this deploy onward).
        bot_gross_pf: Optional[float] = None
        gross_pre_ok = bool(closed_positions) and all(p["gross_ok"] for p in closed_positions)
        gross_wins_pre = 0.0
        gross_losses_pre = 0.0
        if gross_pre_ok:
            gross_wins_pre = sum(p["gross_pnl"] for p in closed_positions if p["gross_pnl"] > 0)
            gross_losses_pre = sum(p["gross_pnl"] for p in closed_positions if p["gross_pnl"] < 0)
            bot_gross_pf = calculate_profit_factor(gross_wins_pre, gross_losses_pre)
        # Commissions are charged once per position, not per leg.
        sym_commissions = round(
            sum(_position_commission(p["legs"]) for p in positions.values()), 2,
        )
        # Average notional per CLOSED POSITION (leg-based averaging would
        # skew trim-heavy bots toward small leg notionals).
        sym_notional_sum = sum(
            p.get("notional_sum", 0.0) for p in closed_positions if p.get("notional_count", 0) > 0
        )
        sym_notional_count = sum(
            1 for p in closed_positions if p.get("notional_count", 0) > 0
        )

        # Overview data if present
        overview_info = _overview_for_symbol(bot_overview_data, sym) or {}
        unrealized_pnl = float(unrealized_by_symbol.get(sym, 0.0))
        realized_pnl = float(
            overview_info.get("realizedPnl")
            or ((gross_wins + gross_losses) + partial_only_pnl)
        )
        net_pnl = realized_pnl + unrealized_pnl

        sym_daily_pnl[sym] = daily_sym_pnl
        sym_aggregates[sym] = {
            "gross_wins": gross_wins,
            "gross_losses": gross_losses,
            "commissions": sym_commissions,
            "net_pnl": net_pnl,
            "unrealized_pnl": unrealized_pnl,
            "slippage": sym_slippage,
            "slippage_shares": sym_slippage_shares,
            "fill_confirmed": sym_fill_confirmed,
            "fill_provenance_known": sym_fill_provenance_known,
            "validated": sym_validated,
            "matched": sym_matched,
            "trades_count": trades_count,
            "legs_count": legs_count,
            "partial_only_count": partial_only_count,
            "partial_only_pnl": partial_only_pnl,
            "gross_profit_factor": bot_gross_pf,
            "gross_pre_ok": gross_pre_ok,
            "gross_wins_pre": gross_wins_pre,
            "gross_losses_pre": gross_losses_pre,
            "is_shadow": is_shadow,
            "wins": wins,
            "losses": losses,
            "notional_sum": sym_notional_sum,
            "notional_count": sym_notional_count,
        }

        # Win rate excludes scratch (zero-P&L) positions from the denominator.
        _winloss_count = wins + losses
        win_rate = round((wins / _winloss_count) * 100.0, 1) if _winloss_count > 0 else 0.0
        pf = calculate_profit_factor(gross_wins, gross_losses)

        avg_win = (gross_wins / wins) if wins > 0 else 0.0
        avg_loss = (abs(gross_losses) / losses) if losses > 0 else 0.0
        # Payoff ratio is undefined without realized losses. A sentinel here
        # would fabricate an edge, so leave it unmeasured instead.
        payoff = round(avg_win / avg_loss, 2) if avg_loss > 0 else None

        p_win = wins / _winloss_count if _winloss_count > 0 else 0.0
        p_loss = losses / _winloss_count if _winloss_count > 0 else 0.0
        expectancy_dollars = round((p_win * avg_win) - (p_loss * avg_loss), 2)
        expectancy_pct = round((expectancy_dollars / alloc_cap) * 100.0, 2) if alloc_cap > 0 else 0.0

        # Continuous daily series from the first traded session (quiet days
        # after it remain zero-filled so annualization uses the real number
        # of sessions, Issue #146 F4; pre-trading idle months are trimmed via
        # _series_start_for). Mark open positions to market on the final
        # session so NAV reflects unrealized P&L too.
        sym_daily_returns, sym_active_days = build_continuous_daily_returns(
            daily_sym_pnl, alloc_cap, _series_start_for(daily_sym_pnl, period_start), now
        )
        if sym_daily_returns and unrealized_pnl:
            sym_daily_returns[-1] += unrealized_pnl / alloc_cap

        # Sharpe & Sortino: gate on real (trade-bearing) observations, not the
        # zero-filled series length.
        if sym_active_days >= MIN_OBSERVATIONS_FOR_RATIOS:
            sym_sharpe, sym_sortino = calculate_sharpe_and_sortino(sym_daily_returns)
        else:
            sym_sharpe, sym_sortino = None, None

        # Drawdown (needs at least one return observation)
        sym_mdd: Optional[float] = None
        sym_calmar: Optional[float] = None
        if sym_daily_returns:
            nav_curve = [alloc_cap]
            curr_nav = alloc_cap
            for r in sym_daily_returns:
                curr_nav *= (1.0 + r)
                nav_curve.append(curr_nav)
            sym_mdd = calculate_max_drawdown(nav_curve)
            # Calmar combines an annualized return with drawdown; annualizing
            # from a handful of trade-bearing days produces meaningless values
            # (Issue #146 F3). Use the real observation count for the guard.
            if sym_active_days >= MIN_OBSERVATIONS_FOR_RATIOS:
                ann_return = compute_annualized_return_pct(sym_daily_returns)
                if ann_return is not None and abs(sym_mdd) > 0:
                    sym_calmar = round(ann_return / abs(sym_mdd), 2)

        avg_slippage_sh: Optional[float] = None
        if sym_slippage_shares > 0:
            avg_slippage_sh = round(sym_slippage / sym_slippage_shares, 3)

        cost_drag: Optional[float] = None
        if gross_wins > 0:
            cost_drag = round(((sym_commissions + sym_slippage) / gross_wins) * 100.0, 1)

        fill_conf_rate = (
            round((sym_fill_confirmed / sym_fill_provenance_known) * 100.0, 1)
            if sym_fill_provenance_known > 0 else None
        )
        recon_rate = round((sym_matched / sym_validated) * 100.0, 1) if sym_validated > 0 else None

        # Benchmark drawdown over this bot's traded window when dated closes
        # are available; otherwise the full-period benchmark (legacy path).
        bot_benchmark_mdd = benchmark_mdd
        if benchmark_series_dates and daily_sym_pnl:
            _bm, _ = _benchmark_metrics_since(
                benchmark_price_series, benchmark_series_dates, min(daily_sym_pnl)
            )
            if _bm is not None:
                bot_benchmark_mdd = _bm

        sym_mdd_reduction: Optional[float] = None
        if sym_mdd is not None and bot_benchmark_mdd is not None and abs(bot_benchmark_mdd) > 0:
            sym_mdd_reduction = round(
                ((abs(bot_benchmark_mdd) - abs(sym_mdd)) / abs(bot_benchmark_mdd)) * 100.0, 1
            )

        # Bot rating score (renormalized over available pillars, but capped
        # at the top of the B band when the risk pillar is unmeasured —
        # see _cap_score_without_risk).
        b_exec = score_execution_quality(fill_conf_rate, recon_rate, cost_drag)
        b_risk = score_risk_adjusted_returns(sym_sharpe, sym_sortino, sym_calmar)
        sym_avg_notional = (
            sym_notional_sum / sym_notional_count if sym_notional_count > 0 else None
        )
        b_exp = (
            score_expectancy_and_edge(
                pf, win_rate, payoff, expectancy_dollars,
                average_notional=sym_avg_notional,
            )
            if trades_count > 0 else None
        )
        b_cap = score_capital_preservation(sym_mdd, sym_mdd_reduction)
        bot_score = _cap_score_without_risk(
            _renormalized_score(
                [(b_exec, 0.25), (b_risk, 0.25), (b_exp, 0.25), (b_cap, 0.25)]
            ),
            b_risk,
        )

        # Status badge and diagnostic
        if is_shadow:
            status_badge = "SHADOW"
            bot_grade = "N/A"
            bot_grade_score = None
            diag = (
                "Shadow bot: records would-be signals only and places no orders "
                "by design (strategy daily_swing, allow-orders gate off). "
                "Excluded from allocated-capital return denominators; not an idle fault."
            )
        elif trades_count < MIN_TRADES_PER_BOT_FOR_GRADE or bot_score is None:
            status_badge = "LOW_SAMPLE"
            bot_grade: str = "N/A"
            bot_grade_score: Optional[int] = None
            diag = (
                f"Only {trades_count} closed position(s) in period - below the "
                f"{MIN_TRADES_PER_BOT_FOR_GRADE}-position minimum for a rating."
                + (
                    f" {partial_only_count} partial-only position(s) "
                    f"(${partial_only_pnl:+.2f}) excluded pending a terminal leg."
                    if partial_only_count else ""
                )
            )
        else:
            bot_grade_score = bot_score
            bot_grade = compute_grade_from_score(bot_score)
            if cost_drag is not None and cost_drag > 25.0:
                status_badge = "NEEDS_TUNING"
                diag = f"High friction drag ({cost_drag}% of gross wins from commissions + adverse slippage vs arrival mid). Review order types."
            elif bot_score >= 80:
                status_badge = "OPTIMAL"
                diag = f"Strong measured alpha; max drawdown {sym_mdd}% over the period."
            else:
                status_badge = "HEALTHY"
                diag = "Consistent baseline performance within target operating tolerances."

        roc = round((net_pnl / alloc_cap) * 100.0, 2) if alloc_cap > 0 else 0.0

        bot_records.append(
            BotPerformanceRecord(
                bot_id=bot_id,
                symbol=sym,
                strategy=strategy,
                trading_mode=sym_mode,
                status=sym_status,
                allocated_capital=alloc_cap,
                trades_count=trades_count,
                legs_count=legs_count,
                partial_only_count=partial_only_count,
                partial_only_pnl=partial_only_pnl,
                winning_trades=wins,
                losing_trades=losses,
                win_rate_pct=win_rate,
                profit_factor=pf,
                gross_profit_factor=bot_gross_pf,
                payoff_ratio=payoff,
                expectancy_dollars=expectancy_dollars,
                expectancy_pct=expectancy_pct,
                gross_pnl=round(gross_wins + gross_losses, 2),
                commissions=round(sym_commissions, 2),
                net_pnl=round(net_pnl, 2),
                realized_pnl=round(realized_pnl, 2),
                unrealized_pnl=round(unrealized_pnl, 2),
                roc_pct=roc,
                sharpe_ratio=sym_sharpe,
                sortino_ratio=sym_sortino,
                calmar_ratio=sym_calmar,
                max_drawdown_pct=sym_mdd,
                avg_slippage_per_share=avg_slippage_sh,
                slippage_sample_size=sym_reported_slippage_trades,
                cost_drag_pct=cost_drag,
                fill_confirmation_rate_pct=fill_conf_rate,
                reconciliation_rate_pct=recon_rate,
                rating_grade=bot_grade,
                rating_score=bot_grade_score,
                status_badge=status_badge,
                diagnostic_finding=diag,
            )
        )

    # -----------------------------------------------------------------------
    # Portfolio or Single-Bot Scoped Aggregation
    # -----------------------------------------------------------------------
    target_scope = (bot_scope or "ALL").upper().strip()
    # Resolve the requested scope against both the ticker symbol and the bot id,
    # case-insensitively, so a bot can be selected by either identifier. Bots
    # are added and removed over time, so an unresolvable scope must never
    # silently blend every bot's trades into what the caller believes is a
    # single-bot view: we fall back to the full portfolio *and* flag it.
    scoped_bot: Optional[BotPerformanceRecord] = None
    unresolved_scope = False
    if target_scope and target_scope != "ALL":
        scoped_bot = next(
            (
                b for b in bot_records
                if b.symbol.upper() == target_scope
                or (b.bot_id or "").upper() == target_scope
            ),
            None,
        )
        if scoped_bot is None:
            unresolved_scope = True

    scope_symbols = [scoped_bot.symbol] if scoped_bot else [b.symbol for b in bot_records]
    # Echo the scope that was actually applied (an unresolved request collapses
    # to ALL) so the response never claims a single-bot view it did not produce.
    resolved_scope = scoped_bot.symbol if scoped_bot else "ALL"

    # Aggregate only the in-scope symbols so a single-bot view never blends in
    # other bots' trades, drawdown, or execution integrity.
    total_gross_wins = 0.0
    total_gross_losses = 0.0
    total_commissions = 0.0
    total_net_pnl = 0.0
    total_unrealized = 0.0
    total_slippage_dollars = 0.0
    total_slippage_shares = 0.0
    total_fill_confirmed = 0
    total_fill_provenance_known = 0
    total_validated = 0
    total_matched = 0
    total_trades_count = 0
    total_legs_count = 0
    total_partial_only_count = 0
    total_partial_only_pnl = 0.0
    total_gross_wins_pre = 0.0
    total_gross_losses_pre = 0.0
    total_gross_pre_ok = True
    total_wins = 0
    total_losses = 0
    daily_portfolio_pnl: Dict[str, float] = {}

    for sym in scope_symbols:
        agg = sym_aggregates.get(sym, {})
        total_gross_wins += agg.get("gross_wins", 0.0)
        total_gross_losses += agg.get("gross_losses", 0.0)
        total_commissions += agg.get("commissions", 0.0)
        total_net_pnl += agg.get("net_pnl", 0.0)
        total_unrealized += agg.get("unrealized_pnl", 0.0)
        total_slippage_dollars += agg.get("slippage", 0.0)
        total_slippage_shares += agg.get("slippage_shares", 0.0)
        total_fill_confirmed += agg.get("fill_confirmed", 0)
        total_fill_provenance_known += agg.get("fill_provenance_known", 0)
        total_validated += agg.get("validated", 0)
        total_matched += agg.get("matched", 0)
        total_trades_count += agg.get("trades_count", 0)
        total_legs_count += agg.get("legs_count", 0)
        total_partial_only_count += agg.get("partial_only_count", 0)
        total_partial_only_pnl += agg.get("partial_only_pnl", 0.0)
        if agg.get("trades_count", 0) > 0 and not agg.get("gross_pre_ok", False):
            total_gross_pre_ok = False
        total_gross_wins_pre += agg.get("gross_wins_pre", 0.0)
        total_gross_losses_pre += agg.get("gross_losses_pre", 0.0)
        total_wins += agg.get("wins", 0)
        total_losses += agg.get("losses", 0)
        for day, value in sym_daily_pnl.get(sym, {}).items():
            daily_portfolio_pnl[day] = daily_portfolio_pnl.get(day, 0.0) + value

    _total_winloss_count = total_wins + total_losses
    overall_win_rate = (
        round((total_wins / _total_winloss_count) * 100.0, 1) if _total_winloss_count > 0 else 0.0
    )
    overall_pf = calculate_profit_factor(total_gross_wins, total_gross_losses)
    overall_gross_pf = (
        calculate_profit_factor(total_gross_wins_pre, total_gross_losses_pre)
        if total_trades_count > 0 and total_gross_pre_ok else None
    )
    avg_total_win = (total_gross_wins / total_wins) if total_wins > 0 else 0.0
    avg_total_loss = (abs(total_gross_losses) / total_losses) if total_losses > 0 else 0.0
    overall_payoff = round(avg_total_win / avg_total_loss, 2) if avg_total_loss > 0 else None

    tot_p_win = total_wins / _total_winloss_count if _total_winloss_count > 0 else 0.0
    tot_p_loss = total_losses / _total_winloss_count if _total_winloss_count > 0 else 0.0
    overall_expectancy = round(
        (tot_p_win * avg_total_win) - (tot_p_loss * avg_total_loss),
        2
    )

    # Shadow bots place no orders: their configured bucket capital is not
    # deployed capital and must not dilute return/risk denominators.
    total_allocated = sum(
        next((b.allocated_capital for b in bot_records if b.symbol == s), 0.0)
        for s in scope_symbols
        if next((b.status for b in bot_records if b.symbol == s), "") != "SHADOW"
    )
    current_nav = total_allocated + total_net_pnl
    # Account-level NAV only applies to the whole-portfolio view, never a single bot.
    if not scoped_bot:
        resolved_nav = _resolve_account_nav(account_overview_data, norm_mode)
        if resolved_nav is not None:
            current_nav = resolved_nav

    # Continuous daily series from the first traded session (quiet days
    # after it zero-filled, #146 F4), with open positions marked to market on
    # the final session. ``distinct_days`` keeps its original meaning:
    # calendar days that traded, used for sample confidence. Ratio gating
    # uses the weekday-session count.
    portfolio_daily_returns, active_sessions = build_continuous_daily_returns(
        daily_portfolio_pnl, total_allocated,
        _series_start_for(daily_portfolio_pnl, period_start), now,
    )
    distinct_days = len(daily_portfolio_pnl)
    if portfolio_daily_returns and total_unrealized:
        portfolio_daily_returns[-1] += total_unrealized / total_allocated

    # Portfolio Sharpe & Sortino - only with enough real observations (no fallbacks)
    if active_sessions >= MIN_OBSERVATIONS_FOR_RATIOS:
        overall_sharpe, overall_sortino = calculate_sharpe_and_sortino(portfolio_daily_returns)
    else:
        overall_sharpe, overall_sortino = None, None

    # Overall Drawdown
    overall_mdd: Optional[float] = None
    if portfolio_daily_returns:
        all_nav_curve = [total_allocated]
        c_nav = total_allocated
        for r in portfolio_daily_returns:
            c_nav *= (1.0 + r)
            all_nav_curve.append(c_nav)
        overall_mdd = calculate_max_drawdown(all_nav_curve)

    # Overall Calmar
    overall_calmar: Optional[float] = None
    if overall_mdd is not None and abs(overall_mdd) > 0 and active_sessions >= MIN_OBSERVATIONS_FOR_RATIOS:
        ann_portfolio_return = compute_annualized_return_pct(portfolio_daily_returns)
        if ann_portfolio_return is not None:
            overall_calmar = round(ann_portfolio_return / abs(overall_mdd), 2)

    # Trim the benchmark to the traded window (first active session onward)
    # when dated closes are available, so buy-and-hold drawdown/volatility
    # cover the same exposure period as the engine instead of including
    # months before the first trade.
    benchmark_window_trimmed = False
    if benchmark_series_dates and daily_portfolio_pnl:
        _bm, _bv = _benchmark_metrics_since(
            benchmark_price_series, benchmark_series_dates, min(daily_portfolio_pnl)
        )
        if _bm is not None:
            benchmark_mdd, benchmark_volatility = _bm, _bv
            benchmark_window_trimmed = True

    # Benchmark-relative drawdown reduction
    mdd_reduction_pct: Optional[float] = None
    if overall_mdd is not None and benchmark_mdd is not None and abs(benchmark_mdd) > 0:
        mdd_reduction_pct = round(
            ((abs(benchmark_mdd) - abs(overall_mdd)) / abs(benchmark_mdd)) * 100.0, 1
        )

    # Overall execution metrics (measured)
    overall_fill_confirmation: Optional[float] = None
    if total_fill_provenance_known > 0:
        overall_fill_confirmation = round((total_fill_confirmed / total_fill_provenance_known) * 100.0, 1)
    overall_reconciliation: Optional[float] = None
    if total_validated > 0:
        overall_reconciliation = round((total_matched / total_validated) * 100.0, 1)

    avg_portfolio_slippage: Optional[float] = None
    if total_slippage_shares > 0:
        avg_portfolio_slippage = round(total_slippage_dollars / total_slippage_shares, 3)

    portfolio_cost_drag: Optional[float] = None
    if total_gross_wins > 0:
        portfolio_cost_drag = round(
            ((total_commissions + total_slippage_dollars) / total_gross_wins) * 100.0, 1
        )

    realized_volatility = compute_annualized_volatility_pct(portfolio_daily_returns)

    sample_confidence = compute_sample_confidence(total_trades_count, distinct_days)

    # -----------------------------------------------------------------------
    # Scoring the overall engine
    # -----------------------------------------------------------------------
    exec_score = score_execution_quality(overall_fill_confirmation, overall_reconciliation, portfolio_cost_drag)
    risk_score = score_risk_adjusted_returns(overall_sharpe, overall_sortino, overall_calmar)
    _port_notional_sum = sum(
        float(sym_aggregates.get(s, {}).get("notional_sum", 0.0) or 0.0) for s in scope_symbols
    )
    _port_notional_count = sum(
        int(sym_aggregates.get(s, {}).get("notional_count", 0) or 0) for s in scope_symbols
    )
    portfolio_avg_notional = (
        _port_notional_sum / _port_notional_count if _port_notional_count > 0 else None
    )
    edge_score = score_expectancy_and_edge(
        overall_pf, overall_win_rate, overall_payoff, overall_expectancy,
        average_notional=portfolio_avg_notional,
    ) if total_trades_count > 0 else None
    cap_score = score_capital_preservation(overall_mdd, mdd_reduction_pct)

    overall_score = _cap_score_without_risk(
        _renormalized_score(
            [(exec_score, 0.25), (risk_score, 0.25), (edge_score, 0.25), (cap_score, 0.25)]
        ),
        risk_score,
    )

    # Suppress a letter grade entirely when the sample is too thin. A scoped
    # bot uses the same 5-trade threshold as the per-bot table so the hero and
    # the table never disagree (Issue #146 F7); when the stricter engine-wide
    # sample is not met the grade is explicitly labelled provisional.
    scope_label = f"Bot {scoped_bot.symbol}" if scoped_bot else "Trading engine"
    if scoped_bot:
        has_grade_sample = total_trades_count >= MIN_TRADES_PER_BOT_FOR_GRADE
        provisional_note = (
            " (provisional - below the full-engine minimum of "
            f"{MIN_TRADES_FOR_GRADE} trades / {MIN_DAYS_FOR_GRADE} days)"
            if sample_confidence == "INSUFFICIENT" else ""
        )
    else:
        has_grade_sample = sample_confidence != "INSUFFICIENT"
        provisional_note = ""

    if not has_grade_sample or overall_score is None:
        overall_grade = "N/A"
        overall_score = None
        summary_text = (
            f"Insufficient data to grade {scope_label.lower() if scoped_bot else 'the engine'}: "
            f"{total_trades_count} closed position(s) across {distinct_days} trading day(s) in {period}. "
            f"A rating requires at least {MIN_TRADES_PER_BOT_FOR_GRADE} trade(s) in this scope "
            f"and {MIN_TRADES_FOR_GRADE} trades across {MIN_DAYS_FOR_GRADE} days engine-wide. "
            f"Metrics below are shown only where they could be measured."
        )
    else:
        overall_grade = compute_grade_from_score(overall_score)
        cap_clause = (
            f"Max drawdown of {overall_mdd}% vs {benchmark_symbol} buy-and-hold {benchmark_mdd}%."
            if overall_mdd is not None and benchmark_mdd is not None
            else f"{benchmark_symbol} benchmark drawdown unavailable for comparison."
        )
        if scoped_bot:
            summary_text = (
                f"Bot {scoped_bot.symbol} ({scoped_bot.strategy}) operating at Grade {overall_grade} "
                f"({overall_score}/100){provisional_note} in {scoped_bot.trading_mode} mode on "
                f"{total_trades_count} closed position(s) across {distinct_days} days "
                f"({sample_confidence} confidence). {cap_clause}"
            )
        else:
            summary_text = (
                f"Trading engine operating at Grade {overall_grade} ({overall_score}/100) on "
                f"{total_trades_count} closed position(s) across {distinct_days} days "
                f"({sample_confidence} confidence). {cap_clause}"
            )

    scorecard = EngineScorecard(
        overall_grade=overall_grade,
        overall_score=overall_score,
        execution_score=exec_score,
        risk_adjusted_score=risk_score,
        expectancy_score=edge_score,
        capital_preservation_score=cap_score,
        sample_confidence=sample_confidence,
        summary_assessment=summary_text,
    )

    # Summarize execution metrics (Issue #300 / Wave 0). Mode is honoured so a
    # paper/live view never displays the other mode's machinery/order metrics.
    effective_over_quoted_ratio_pct, rejection_rate_pct, fill_rate_pct, machinery_report = _summarize_execution_metrics(
        execution_metrics_data, bot_scope=resolved_scope,
        period_start=(None if period.upper() == "ALL" else period_start),
        mode=norm_mode, orders_data=execution_orders_data,
    )

    metrics_basis = {
        "execution.fill_confirmation": _sample_basis(
            overall_fill_confirmation, total_fill_provenance_known,
            MIN_EXECUTION_ORDERS_FOR_VERDICT,
        ),
        "execution.reconciliation": _sample_basis(
            overall_reconciliation, total_validated,
            MIN_EXECUTION_ORDERS_FOR_VERDICT,
        ),
        "execution.slippage": "measured" if avg_portfolio_slippage is not None else "unavailable",
        "execution.effective_over_quoted": _sample_basis(
            effective_over_quoted_ratio_pct, machinery_report.eq_sample_size,
            MIN_EXECUTION_ORDERS_FOR_VERDICT,
        ),
        "execution.rejection_rate": _sample_basis(
            rejection_rate_pct, machinery_report.fill_sample_size,
            MIN_EXECUTION_ORDERS_FOR_VERDICT,
        ),
        "execution.fill_rate": _sample_basis(
            fill_rate_pct, machinery_report.fill_sample_size,
            MIN_EXECUTION_ORDERS_FOR_VERDICT,
        ),
        "risk.sharpe": "measured" if overall_sharpe is not None else "unavailable",
        "risk.sortino": "measured" if overall_sortino is not None else "unavailable",
        "risk.calmar": "measured" if overall_calmar is not None else "unavailable",
        "capital.max_drawdown": "measured" if overall_mdd is not None else "unavailable",
        "capital.benchmark_mdd": benchmark_basis,
        "capital.realized_volatility": "measured" if realized_volatility is not None else "unavailable",
        "capital.benchmark_volatility": benchmark_basis,
        "edge.profit_factor": "measured" if overall_pf is not None else "unavailable",
        "edge.gross_profit_factor": "measured" if overall_gross_pf is not None else "unavailable",
    }

    executive_kpis = ExecutivePerformanceKPIs(
        nav=round(current_nav, 2),
        total_net_pnl=round(total_net_pnl, 2),
        total_trades=total_trades_count,
        total_legs=total_legs_count,
        partial_only_count=total_partial_only_count,
        partial_only_pnl=round(total_partial_only_pnl, 2),
        win_rate_pct=overall_win_rate,
        profit_factor=overall_pf,
        gross_profit_factor=overall_gross_pf,
        payoff_ratio=overall_payoff,
        expectancy_dollars=overall_expectancy,
        annualized_sharpe=overall_sharpe,
        sortino_ratio=overall_sortino,
        calmar_ratio=overall_calmar,
        max_drawdown_pct=overall_mdd,
        avg_slippage_per_share=avg_portfolio_slippage,
        effective_over_quoted_ratio_pct=effective_over_quoted_ratio_pct,
        fill_rate_pct=fill_rate_pct,
        rejection_rate_pct=rejection_rate_pct,
        fill_confirmation_rate_pct=overall_fill_confirmation,
        reconciliation_rate_pct=overall_reconciliation,
        transaction_cost_drag_pct=portfolio_cost_drag,
        realized_volatility_pct=realized_volatility,
        benchmark_mdd_pct=benchmark_mdd,
        benchmark_volatility_pct=benchmark_volatility,
        mdd_reduction_vs_benchmark_pct=mdd_reduction_pct,
        sample_confidence=sample_confidence,
        sample_trading_days=distinct_days,
        metrics_basis=metrics_basis,
    )

    # -----------------------------------------------------------------------
    # Public Benchmark Comparisons
    # -----------------------------------------------------------------------
    benchmarks = PublicBenchmarkReport(
        benchmark_source=benchmark_basis,
        sec_rule_605=[
            BenchmarkComparisonMetric(
                name="Fill Confirmation Rate",
                category="EXECUTION",
                engine_value=overall_fill_confirmation,
                engine_formatted=_format_value(overall_fill_confirmation, "%", 1),
                benchmark_name="IBKR Execution-Backed Fill Standard",
                benchmark_value=95.0,
                benchmark_formatted="> 95.0%",
                status=_gated_status(
                    overall_fill_confirmation, 95.0, True,
                    total_fill_provenance_known, MIN_EXECUTION_ORDERS_FOR_VERDICT,
                ),
                data_basis=_sample_basis(
                    overall_fill_confirmation, total_fill_provenance_known,
                    MIN_EXECUTION_ORDERS_FOR_VERDICT,
                ),
                description="Share of exits whose price came from a real IBKR execution rather than a signal-price fallback.",
                sample_size=total_fill_provenance_known,
            ),
            BenchmarkComparisonMetric(
                name="P&L Reconciliation Rate",
                category="EXECUTION",
                engine_value=overall_reconciliation,
                engine_formatted=_format_value(overall_reconciliation, "%", 1),
                benchmark_name="Bot-vs-Broker Reconciliation Standard",
                benchmark_value=99.0,
                benchmark_formatted="> 99.0%",
                status=_gated_status(
                    overall_reconciliation, 99.0, True,
                    total_validated, MIN_EXECUTION_ORDERS_FOR_VERDICT,
                ),
                data_basis=_sample_basis(
                    overall_reconciliation, total_validated,
                    MIN_EXECUTION_ORDERS_FOR_VERDICT,
                ),
                description="Share of validated trades whose bot-computed P&L matched the IBKR realized P&L.",
                sample_size=total_validated,
            ),
            BenchmarkComparisonMetric(
                name="Effective-over-Quoted (E/Q) Spread Ratio",
                category="EXECUTION",
                engine_value=effective_over_quoted_ratio_pct,
                engine_formatted=_format_value(effective_over_quoted_ratio_pct, "%", 1) if effective_over_quoted_ratio_pct is not None else "N/A",
                benchmark_name="SEC Rule 605 Industry Standard",
                benchmark_value=100.0,
                benchmark_formatted="< 100.0%",
                status=_gated_status(
                    effective_over_quoted_ratio_pct, 100.0, False,
                    machinery_report.eq_sample_size, MIN_EXECUTION_ORDERS_FOR_VERDICT,
                ) if effective_over_quoted_ratio_pct is not None else "UNMEASURED",
                data_basis=_sample_basis(
                    effective_over_quoted_ratio_pct, machinery_report.eq_sample_size,
                    MIN_EXECUTION_ORDERS_FOR_VERDICT,
                ),
                description="Ratio of effective spread to quoted spread at execution (SEC Rule 605). < 100% indicates execution inside the quote." if effective_over_quoted_ratio_pct is not None else "Requires per-order bid/ask quote capture, which the trade log does not currently store.",
                sample_size=machinery_report.eq_sample_size,
            ),
            BenchmarkComparisonMetric(
                name="Order Rejection Rate",
                category="EXECUTION",
                engine_value=rejection_rate_pct,
                engine_formatted=_format_value(rejection_rate_pct, "%", 2) if rejection_rate_pct is not None else "N/A",
                benchmark_name="Institutional DMA Benchmark",
                benchmark_value=0.10,
                benchmark_formatted="< 0.10%",
                status=_gated_status(
                    rejection_rate_pct, 0.10, False,
                    machinery_report.fill_sample_size, MIN_EXECUTION_ORDERS_FOR_VERDICT,
                ) if rejection_rate_pct is not None else "UNMEASURED",
                data_basis=_sample_basis(
                    rejection_rate_pct, machinery_report.fill_sample_size,
                    MIN_EXECUTION_ORDERS_FOR_VERDICT,
                ),
                description="Share of submitted orders rejected by the broker or not filled (pre-submit failures excluded; market-fallback fills are fills)." if rejection_rate_pct is not None else "Requires broker order-reject events, which the trade log does not currently store.",
                sample_size=machinery_report.fill_sample_size,
            ),
            BenchmarkComparisonMetric(
                name="Order Fill Rate",
                category="EXECUTION",
                engine_value=fill_rate_pct,
                engine_formatted=_format_value(fill_rate_pct, "%", 1) if fill_rate_pct is not None else "N/A",
                benchmark_name="Institutional Execution Standard",
                benchmark_value=98.0,
                benchmark_formatted="> 98.0%",
                status=_gated_status(
                    fill_rate_pct, 98.0, True,
                    machinery_report.fill_sample_size, MIN_EXECUTION_ORDERS_FOR_VERDICT,
                ) if fill_rate_pct is not None else "UNMEASURED",
                data_basis=_sample_basis(
                    fill_rate_pct, machinery_report.fill_sample_size,
                    MIN_EXECUTION_ORDERS_FOR_VERDICT,
                ),
                description="Share of submitted orders successfully filled." if fill_rate_pct is not None else "Requires execution attempt records vs fills, which the trade log does not currently store.",
                sample_size=machinery_report.fill_sample_size,
            ),
        ],
        institutional_cta=[
            BenchmarkComparisonMetric(
                name="Annualized Sharpe Ratio",
                category="RISK_ADJUSTED",
                engine_value=overall_sharpe,
                engine_formatted=_format_value(overall_sharpe, "", 2),
                benchmark_name="Barclay CTA Index Median",
                benchmark_value=1.10,
                benchmark_formatted="1.10",
                status=_compare_status(overall_sharpe, 1.10, higher_is_better=True),
                data_basis="measured" if overall_sharpe is not None else "unavailable",
                description="Excess return per unit of volatility vs Barclay CTA systematic fund benchmark.",
            ),
            BenchmarkComparisonMetric(
                name="Sortino Ratio (Downside Risk)",
                category="RISK_ADJUSTED",
                engine_value=overall_sortino,
                engine_formatted=_format_value(overall_sortino, "", 2),
                benchmark_name="HFRX Systematic Diversified Benchmark",
                benchmark_value=1.50,
                benchmark_formatted="1.50",
                status=_compare_status(overall_sortino, 1.50, higher_is_better=True),
                data_basis="measured" if overall_sortino is not None else "unavailable",
                description="Risk-adjusted return penalizing only downside volatility.",
            ),
            BenchmarkComparisonMetric(
                name="Calmar Ratio (Return / Max DD)",
                category="CAPITAL_PRESERVATION",
                engine_value=overall_calmar,
                engine_formatted=_format_value(overall_calmar, "", 2),
                benchmark_name="Barclay Quantitative Traders Benchmark",
                benchmark_value=1.00,
                benchmark_formatted="> 1.00",
                status=_compare_status(overall_calmar, 1.00, higher_is_better=True),
                data_basis="measured" if overall_calmar is not None else "unavailable",
                description="Annualized compound return divided by maximum historical drawdown.",
            ),
            BenchmarkComparisonMetric(
                name="Profit Factor (Gross Wins / Losses)",
                category="RISK_ADJUSTED",
                engine_value=overall_pf,
                engine_formatted=_format_value(overall_pf, "", 2),
                benchmark_name="Systematic Trading Standard",
                benchmark_value=1.40,
                benchmark_formatted="> 1.40",
                status=_compare_status(overall_pf, 1.40, higher_is_better=True),
                data_basis="measured" if overall_pf is not None else "unavailable",
                description="Ratio of gross trading profits to gross trading losses across completed cycles.",
            ),
        ],
        buy_and_hold=[
            BenchmarkComparisonMetric(
                name="Max Drawdown Protection",
                category="CAPITAL_PRESERVATION",
                engine_value=overall_mdd,
                engine_formatted=_format_value(overall_mdd, "%", 2),
                benchmark_name=f"{benchmark_symbol} Buy & Hold Max DD",
                benchmark_value=benchmark_mdd,
                benchmark_formatted=_format_value(benchmark_mdd, "%", 2),
                status=_compare_status(
                    abs(overall_mdd) if overall_mdd is not None else None,
                    abs(benchmark_mdd) if benchmark_mdd is not None else None,
                    higher_is_better=False,
                ),
                data_basis="measured" if (overall_mdd is not None and benchmark_mdd is not None) else "unavailable",
                description=(
                    f"Engine reduced maximum drawdown by {mdd_reduction_pct}% relative to holding "
                    f"{benchmark_symbol}." if mdd_reduction_pct is not None
                    else f"Requires {benchmark_symbol} price history and engine drawdown data."
                ),
            ),
            BenchmarkComparisonMetric(
                name="Realized Volatility",
                category="CAPITAL_PRESERVATION",
                engine_value=realized_volatility,
                engine_formatted=_format_value(realized_volatility, "% vol", 1),
                benchmark_name=f"{benchmark_symbol} Realized Volatility",
                benchmark_value=benchmark_volatility,
                benchmark_formatted=_format_value(benchmark_volatility, "% vol", 1),
                status=_compare_status(realized_volatility, benchmark_volatility, higher_is_better=False),
                data_basis="measured" if (realized_volatility is not None and benchmark_volatility is not None) else "unavailable",
                description="Annualized realized volatility of engine daily returns vs the buy-and-hold benchmark.",
            ),
        ],
    )

    # -----------------------------------------------------------------------
    # Automated Diagnostic Findings & Actionable Next Levers
    # -----------------------------------------------------------------------
    diagnostics: List[EngineDiagnosticFinding] = []

    if sample_confidence == "INSUFFICIENT":
        diagnostics.append(
            EngineDiagnosticFinding(
                id="diag-insufficient-sample",
                level="INFO",
                category="SIGNAL_FUNNEL",
                title="Insufficient Sample to Rate the Engine",
                detail=(
                    f"{total_trades_count} closed position(s) across {distinct_days} trading day(s) in {period}. "
                    f"A letter grade requires at least {MIN_TRADES_FOR_GRADE} trades across "
                    f"{MIN_DAYS_FOR_GRADE} days, and risk ratios require "
                    f"{MIN_OBSERVATIONS_FOR_RATIOS} daily observations."
                ),
                recommended_action="Allow the engine to accumulate a larger live/paper sample before drawing conclusions.",
                guide_reference="guides/TRADING_ENGINE_EVALUATION_AND_BENCHMARKING_GUIDE.md#3-pillar-2-quantitative--strategy-rating-parameters",
            )
        )
    if mdd_reduction_pct is not None and mdd_reduction_pct >= 30.0:
        diagnostics.append(
            EngineDiagnosticFinding(
                id="diag-cap-preservation",
                level="SUCCESS",
                category="RISK_PRESERVATION",
                title="Drawdown Suppression vs Benchmark",
                detail=(
                    f"Engine Max Drawdown is contained at {overall_mdd}%, a {mdd_reduction_pct}% "
                    f"reduction in peak-to-trough pain compared to holding {benchmark_symbol} "
                    f"over the {'same traded window' if benchmark_window_trimmed else 'full period'}."
                ),
                recommended_action="Maintain current ATR-based stop floor and break-even lock mechanisms.",
                guide_reference="guides/TRADING_ENGINE_EVALUATION_AND_BENCHMARKING_GUIDE.md#3-pillar-2-quantitative--strategy-rating-parameters",
            )
        )
    elif mdd_reduction_pct is not None and mdd_reduction_pct < 0.0:
        diagnostics.append(
            EngineDiagnosticFinding(
                id="diag-cap-underperform",
                level="WARNING",
                category="RISK_PRESERVATION",
                title="Drawdown Exceeds Buy-and-Hold",
                detail=(
                    f"Engine Max Drawdown ({overall_mdd}%) is deeper than {benchmark_symbol} "
                    f"buy-and-hold ({benchmark_mdd}%) over the "
                    f"{'same traded window' if benchmark_window_trimmed else 'full period'}."
                ),
                recommended_action="Tighten position sizing or ATR stop distance to reduce peak-to-trough exposure.",
                guide_reference="guides/TRADING_ENGINE_EVALUATION_AND_BENCHMARKING_GUIDE.md#c-capital--risk-preservation",
            )
        )

    if overall_fill_confirmation is not None and overall_fill_confirmation < 98.0:
        _unconfirmed = total_fill_provenance_known - total_fill_confirmed
        _unmeasured = total_trades_count - total_fill_provenance_known
        diagnostics.append(
            EngineDiagnosticFinding(
                id="diag-unconfirmed-fills",
                level="WARNING",
                category="EXECUTION",
                title="Unconfirmed Fill Prices Detected",
                detail=(
                    f"{_unconfirmed} of {total_fill_provenance_known} provenance-known exits "
                    f"({round(100.0 - overall_fill_confirmation, 1)}%) used a signal-price fallback "
                    f"rather than a logged IBKR execution, which can distort slippage and P&L."
                    + (f" {max(_unmeasured, 0)} trade(s) have no recorded provenance and are excluded from this rate."
                       if _unmeasured > 0 else "")
                ),
                recommended_action="Investigate async fill capture timeouts so exit prices are taken from IBKR executions.",
                guide_reference="guides/TRADING_ENGINE_EVALUATION_AND_BENCHMARKING_GUIDE.md#a-execution-quality-benchmarks-sec-rule-605--606-data",
            )
        )

    if overall_reconciliation is not None and overall_reconciliation < 99.0:
        diagnostics.append(
            EngineDiagnosticFinding(
                id="diag-reconciliation",
                level="WARNING",
                category="EXECUTION",
                title="Bot / Broker P&L Reconciliation Gaps",
                detail=(
                    f"Only {overall_reconciliation}% of validated trades matched IBKR realized P&L."
                ),
                recommended_action="Review P&L calculator inputs (fees, partial fills) for the mismatched trades.",
                guide_reference="guides/TRADING_ENGINE_EVALUATION_AND_BENCHMARKING_GUIDE.md#a-execution-quality-benchmarks-sec-rule-605--606-data",
            )
        )

    if overall_sharpe is not None:
        diagnostics.append(
            EngineDiagnosticFinding(
                id="diag-risk-adjusted",
                level="INFO" if overall_sharpe >= 1.0 else "WARNING",
                category="RISK_PRESERVATION",
                title=f"Annualized Sharpe of {overall_sharpe}",
                detail=(
                    f"Measured over {len(portfolio_daily_returns)} sessions in {period} "
                    f"({distinct_days} active trade day(s), zero-filled from the first traded session) "
                    f"against a 4.5% risk-free hurdle. Returns are measured against allocated "
                    f"capital including undeployed allocations, so treat the magnitude as directional."
                ),
                recommended_action="Compare against the Barclay CTA median (1.10) when rebalancing risk exposure.",
                guide_reference="guides/TRADING_ENGINE_EVALUATION_AND_BENCHMARKING_GUIDE.md#3-pillar-2-quantitative--strategy-rating-parameters",
            )
        )

    if overall_pf is not None and overall_pf < 1.0 and total_trades_count >= MIN_TRADES_FOR_GRADE:
        diagnostics.append(
            EngineDiagnosticFinding(
                id="diag-negative-expectancy",
                level="WARNING",
                category="EDGE",
                title=f"Negative Expectancy: Profit Factor {overall_pf}",
                detail=(
                    f"Gross losses exceed gross wins across {total_trades_count} closed position(s) in {period}: "
                    f"expectancy is ${overall_expectancy} per position at a {overall_win_rate}% win rate"
                    + (f" and a {overall_payoff} payoff ratio." if overall_payoff is not None else ".")
                ),
                recommended_action="Review per-bot expectancy below; a sub-1.0 profit factor means the entry/exit rules lose money in aggregate — fix the losing bots' exit behaviour rather than relying on win rate alone.",
                guide_reference="guides/TRADING_ENGINE_EVALUATION_AND_BENCHMARKING_GUIDE.md#3-pillar-2-quantitative--strategy-rating-parameters",
            )
        )

    # I1: make the reconstructed-equity limitation explicit. Max Drawdown and
    # the risk-adjusted ratios are derived from a daily series rebuilt from
    # closed-trade P&L (+ the current unrealized mark), NOT from a per-tick
    # equity snapshot, so they are approximations. Backtest proposal JSON files
    # are produced by a separate subsystem and are never consumed here.
    if overall_mdd is not None or overall_sharpe is not None:
        _quality_notes = [
            "the daily series is rebuilt from closed-trade P&L plus the latest "
            "unrealized mark, not a per-tick equity snapshot"
        ]
        if history_truncated:
            _quality_notes.append(
                f"only the most recent {history_limit} trades were evaluated, so "
                f"older trades may be missing"
            )
        _active_span = (
            f"{min(daily_portfolio_pnl)} to {max(daily_portfolio_pnl)} "
            f"({active_sessions} active session(s))"
            if daily_portfolio_pnl else "no active sessions"
        )
        diagnostics.append(
            EngineDiagnosticFinding(
                id="diag-reconstructed-equity",
                level="INFO",
                category="DATA_QUALITY",
                title="Risk Ratios Use a Reconstructed Equity Curve",
                detail=(
                    "Max Drawdown, Sharpe, Sortino and Calmar are approximations: "
                    + "; ".join(_quality_notes)
                    + f". The traded span is {_active_span} in {period} "
                    f"({len(portfolio_daily_returns)} sessions including zero-filled quiet days)."
                ),
                recommended_action=(
                    "Treat these figures as directional. For exchange-grade drawdown "
                    "and volatility, snapshot the engine's per-tick equity to a bar "
                    "series and feed it to this scorecard; backtest proposal files "
                    "are not an input to this view."
                ),
                guide_reference="guides/TRADING_ENGINE_EVALUATION_AND_BENCHMARKING_GUIDE.md#data-integrity-measured-vs-unavailable-metrics",
            )
        )

    # Warning: the requested bot scope could not be resolved (bot removed or
    # renamed since the page was opened). Report the fallback explicitly.
    if unresolved_scope:
        diagnostics.append(
            EngineDiagnosticFinding(
                id="diag-unresolved-scope",
                level="WARNING",
                category="ATTRIBUTION",
                title=f"Bot '{target_scope}' not found",
                detail=(
                    f"No configured or traded bot matches '{target_scope}' in {period}. "
                    f"The view fell back to the full portfolio (ALL)."
                ),
                recommended_action="Pick a bot that still exists, or refresh the page so the bot list matches the current configuration.",
                guide_reference="guides/TRADING_ENGINE_EVALUATION_AND_BENCHMARKING_GUIDE.md",
            )
        )

    # Opportunity: idle *active* bots / thin signal funnel (data-driven).
    # PAUSED and REMOVED bots are not expected to trade, so recommending filter
    # tuning for them is misleading (Issue #146 F9).
    idle_records = [
        b for b in bot_records
        # legs_count (not trades_count): a bot with only partial trim legs
        # traded — it is incomplete, not idle. SHADOW bots are not ACTIVE.
        if b.legs_count == 0 and b.status == "ACTIVE"
    ]
    idle_symbols = [b.symbol for b in idle_records]
    if idle_symbols:
        _idle_capital = sum(b.allocated_capital for b in idle_records)
        diagnostics.append(
            EngineDiagnosticFinding(
                id="diag-idle-bots",
                level="OPPORTUNITY",
                category="SIGNAL_FUNNEL",
                title="Idle Configured Bots",
                detail=(
                    f"{len(idle_symbols)} configured bot(s) generated no trades in {period}: "
                    f"{', '.join(idle_symbols[:6])}{'...' if len(idle_symbols) > 6 else ''}."
                    + (f" ${_idle_capital:,.0f} of allocated capital was undeployed."
                       if _idle_capital > 0 else "")
                ),
                recommended_action="Review Opportunity Engine candidate flow and shadow-label quality; change adaptive entry bands only when outcome evidence supports it.",
                guide_reference="guides/TRADING_ENGINE_EVALUATION_AND_BENCHMARKING_GUIDE.md#1-slippage--order-routing-optimization-highest-immediate-impact",
            )
        )

    # Loss concentration: a single bot driving most of a losing portfolio's
    # net loss. Portfolio view only (a scoped bot is its own portfolio).
    if not scoped_bot and total_net_pnl < 0:
        for b in bot_records:
            if (
                b.net_pnl < 0
                and b.trades_count >= MIN_TRADES_PER_BOT_FOR_GRADE
                and abs(b.net_pnl) >= 0.5 * abs(total_net_pnl)
            ):
                _share = round(abs(b.net_pnl) / abs(total_net_pnl) * 100.0, 1)
                diagnostics.append(
                    EngineDiagnosticFinding(
                        id=f"diag-loss-concentration-{b.symbol.lower()}",
                        level="WARNING",
                        category="EDGE",
                        title=f"Loss Concentration in {b.symbol}",
                        detail=(
                            f"{b.symbol} lost ${abs(b.net_pnl):,.2f} over {b.trades_count} trade(s) in {period} "
                            f"— {_share}% of the portfolio net loss of ${abs(total_net_pnl):,.2f}"
                            + (f" (profit factor {b.profit_factor})." if b.profit_factor is not None else ".")
                        ),
                        recommended_action=f"Review {b.symbol}'s largest losing exit reasons first; consider reducing its allocated capital until its expectancy is positive.",
                        guide_reference="guides/TRADING_ENGINE_EVALUATION_AND_BENCHMARKING_GUIDE.md#3-pillar-2-quantitative--strategy-rating-parameters",
                    )
                )

    # Per-bot friction warnings (only where measured)
    for b in bot_records:
        if b.cost_drag_pct is not None and b.cost_drag_pct > 25.0 and b.trades_count >= MIN_TRADES_PER_BOT_FOR_GRADE:
            diagnostics.append(
                EngineDiagnosticFinding(
                    id=f"diag-cost-drag-{b.symbol.lower()}",
                    level="WARNING",
                    category="EXECUTION",
                    title=f"Elevated Friction Drag on {b.symbol}",
                    detail=(
                        f"{b.symbol} shows transaction cost drag of {b.cost_drag_pct}% of gross wins "
                        f"(commissions + signed adverse slippage vs the arrival midpoint, where measured). "
                        f"Arrival-mid slippage is measured on {b.slippage_sample_size} of {b.trades_count} trades. "
                        f"This is already reflected in realised P&L — a diagnostic of execution quality, "
                        f"not an additional deduction."
                    ),
                    recommended_action="Review order types (patient limit orders) where adverse slippage vs the arrival mid is persistent.",
                    guide_reference="guides/TRADING_ENGINE_EVALUATION_AND_BENCHMARKING_GUIDE.md#1-slippage--order-routing-optimization-highest-immediate-impact",
                )
            )

    # Under an insufficient sample, measured warnings still surface so they can
    # be seen and later clear once the metric improves. Tag them as ungraded so
    # they are never mistaken for a rated verdict (Issue #146 F8).
    if sample_confidence == "INSUFFICIENT":
        for finding in diagnostics:
            if finding.id == "diag-insufficient-sample":
                continue
            finding.title = f"[UNGRADED] {finding.title}"
            finding.detail = f"{finding.detail} (Provisional: sample below grading thresholds.)"

    response = EnginePerformanceResponse(
        scorecard=scorecard,
        executive_kpis=executive_kpis,
        benchmarks=benchmarks,
        bots=bot_records,
        diagnostics=diagnostics,
        machinery=machinery_report,
        period=period,
        mode=norm_mode,
        bot_scope=resolved_scope,
        cached=False,
        cache_age_seconds=0.0,
        data_as_of=data_as_of,
        data_oldest=data_oldest,
        history_truncated=history_truncated,
        manual_trades_excluded=manual_trades_excluded,
        manual_trades_excluded_pnl=round(manual_trades_excluded_pnl, 2),
    )

    with _perf_cache_lock:
        _prune_perf_cache(now)
        _perf_cache[cache_key] = {"data": response, "timestamp": now}

    return response

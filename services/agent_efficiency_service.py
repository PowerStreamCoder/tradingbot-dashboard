"""
Agent Efficiency Measurement & Regular Monitoring Service

Computes quantitative efficiency metrics across all 9 autonomous agents:
- AgentOrchestrator
- MLExitArbitrator (#646 scorecard: model status/policy/invocations from bot_overview)
- MarketForecastAgent (#873 scorecard: shadow status + per-day candidate coverage from bot_overview/opportunity_candidates)
- AdaptiveEntryAgent
- AdaptivePnLAgent
- AdaptiveCoveredCallAgent
- AdaptiveFeedbackEngine
- LearningEngine
- TradeLogAuditor

Aggregates telemetry from Firestore collections:
- adaptive_action_log
- applied_changes
- execution_metrics
- entry_decisions
- opportunity_candidates
- trades
- learning_candidates
- audit_findings
- bot_overview
- exit_telemetry_snapshots

Provides:
- Rolling effectiveness scores (S-score in [-1.0, 1.0])
- R-multiple retention and giveback savings
- Computational runtime & SLA monitoring (cascade phases p50, p95, p99, max)
- Proactive alert detection (SLA breaches, circuit breakers, parameter pinning)
- Thread-safe caching with configurable TTL
"""

import logging
import math
import re
from datetime import datetime, timezone, timedelta
from threading import Lock
from typing import Dict, List, Optional, Any, Union, Tuple

from pydantic import BaseModel, Field

# Registered Trade Log Auditor checks (tradingbot-tools/auditor/check_registry.json
# v1.1.0: 11 INTEGRITY + 9 ANOMALY + 5 TRADE_LOGIC + 2 GOOD_PRACTICE = 27 enabled;
# tools#225 added missed_flat_trend_episode + entry_snapshot_completeness).
# The TradeLogAuditor pass-rate denominator MUST track the registry — a unit test
# pins this constant against the sibling registry when that checkout is present.
REGISTERED_AUDITOR_CHECKS = 27

logger = logging.getLogger(__name__)

# Constants
DEFAULT_CACHE_TTL_SECONDS = 60.0
SLA_P99_THRESHOLD_MS = 500.0
SLA_MAX_THRESHOLD_MS = 2000.0
NEGATIVE_ALPHA_THRESHOLD = -0.20
CIRCUIT_BREAKER_PF_DELTA = -0.15
GOVERNANCE_UNRESOLVED_RATE_THRESHOLD = 0.25
GOVERNANCE_CF_COVERAGE_MIN = 0.50
GOVERNANCE_CF_COVERAGE_DROP_DELTA = 0.25
GOVERNANCE_ALERT_MIN_ACTIONS = 5

# Pre-#582 adaptive_action_log documents used timestamped doc IDs with no
# dedup_key (e.g. "NVDA_20261130_161019_scale_out_pos_nvda_b37ed1d8") and
# random synthetic UUIDs that can never be matched on position close.
_LEGACY_TIMESTAMPED_DOC_ID_RE = re.compile(r"^[A-Za-z0-9._-]+_\d{8}_\d{6}_")

ACTIVE_SYMBOLS = ["NVDA", "IWM", "MSFT", "CAT", "QQQ", "AFRM", "INSW", "SMCI", "SOFI", "SPY"]


def _manifest_enabled_symbols() -> List[str]:
    """Enabled symbols from the canonical bots.json manifest, in order.

    Canonical config lives in tradingbot-bots/config (single source of
    truth): sibling checkout first (local workspace), then the
    build-injected bundled copy (Cloud Run image / CI overlay). Returns
    [] when no manifest is readable.
    """
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    candidates = [
        root.parent / "tradingbot-bots" / "config" / "bots.json",
        root / "config" / "bots.json",
    ]
    for candidate in candidates:
        try:
            bots = json.loads(candidate.read_text(encoding="utf-8")).get("bots", [])
        except Exception:
            continue
        symbols = [
            str(b.get("symbol")).upper()
            for b in bots
            if isinstance(b, dict) and b.get("enabled") and b.get("symbol")
        ]
        if symbols:
            return symbols
    return []


def active_symbols() -> List[str]:
    """ACTIVE_SYMBOLS (legacy fallback) union manifest-enabled symbols."""
    merged = list(ACTIVE_SYMBOLS)
    for sym in _manifest_enabled_symbols():
        if sym not in merged:
            merged.append(sym)
    return merged

HARD_SAFETY_CLAMPS = {
    "break_even_lock_r_multiple": (0.5, 2.0),
    "scale_out_target_r": (0.8, 3.0),
    "pyramid_trigger_r_multiple": (0.8, 2.5),
    "time_decay_max_days": (1.0, 15.0),
    "peak_giveback_min_r": (0.5, 3.0),
    "gap_fade_shield_arm": (0.0, 1.0),
}


# ---------------------------------------------------------------------------
# Data Models / Schemas
# ---------------------------------------------------------------------------

class LatencyStats(BaseModel):
    p50_ms: float = 0.0
    p95_ms: float = 0.0
    p99_ms: float = 0.0
    max_ms: float = 0.0
    count: int = 0
    sla_breaches: int = 0


class EfficiencyAlert(BaseModel):
    alert_id: str
    severity: str  # "CRITICAL", "HIGH", "MEDIUM", "WARNING"
    agent: str
    symbol: Optional[str] = None
    message: str
    metric: str
    value: Any
    threshold: Any
    timestamp: str


class ParameterState(BaseModel):
    parameter_name: str
    current_value: float
    baseline_value: float
    min_clamp: float
    max_clamp: float
    drift_pct: float
    is_pinned: bool


class AgentScoreCard(BaseModel):
    agent_name: str
    status: str = "HEALTHY"  # HEALTHY, DEGRADED, STALLED, PAUSED
    headline_metric_name: str
    headline_metric_value: Union[float, str, int]
    metrics: Dict[str, Any] = Field(default_factory=dict)
    summary: str = ""


# ---------------------------------------------------------------------------
# Core Service
# ---------------------------------------------------------------------------

class AgentEfficiencyService:
    """
    Core aggregator service for evaluating agent performance, alpha efficiency,
    and runtime SLA compliance.
    """

    def __init__(
        self,
        db: Optional[Any] = None,
        cache_ttl: float = DEFAULT_CACHE_TTL_SECONDS,
        max_cache_entries: int = 128,
    ):
        self._db = db
        self.cache_ttl = cache_ttl
        self.max_cache_entries = max(16, max_cache_entries)
        self._cache: Dict[str, Tuple[datetime, Any]] = {}
        self._lock = Lock()

    def _get_db(self):
        if self._db is None:
            try:
                from google.cloud import firestore
                self._db = firestore.Client()
            except Exception as e:
                logger.error(f"Failed to initialize Firestore client: {e}")
                raise
        return self._db


    def _get_from_cache(self, key: str) -> Optional[Any]:
        with self._lock:
            if key in self._cache:
                ts, val = self._cache[key]
                if (datetime.now(timezone.utc) - ts).total_seconds() < self.cache_ttl:
                    return val
                del self._cache[key]
        return None

    def _set_in_cache(self, key: str, val: Any):
        with self._lock:
            now = datetime.now(timezone.utc)
            # Evict if at capacity
            if len(self._cache) >= self.max_cache_entries and key not in self._cache:
                # 1. Evict expired keys
                expired = [
                    k for k, (ts, _) in self._cache.items()
                    if (now - ts).total_seconds() >= self.cache_ttl
                ]
                for k in expired:
                    del self._cache[k]

                # 2. If still at capacity, evict oldest entry (LRU/FIFO)
                if len(self._cache) >= self.max_cache_entries:
                    oldest = min(self._cache.keys(), key=lambda k: self._cache[k][0])
                    del self._cache[oldest]

            self._cache[key] = (now, val)

    # -----------------------------------------------------------------------
    # Data Fetching Helpers
    # -----------------------------------------------------------------------

    @staticmethod
    def _is_suppressed_learning_candidate(
        candidate: Dict[str, Any],
        audit_status_by_key: Optional[Dict[str, str]] = None,
    ) -> bool:
        """Mirror the review queue's auditor suppression without importing main.

        With ``audit_status_by_key`` (live audit_findings status by dedup
        key), the live source status wins over snapshot markers — the same
        rule as main._is_resolved_auditor_observation.
        """
        evidence = candidate.get("evidence") or {}
        if not isinstance(evidence, dict):
            evidence = {}
        from_auditor = (
            str(evidence.get("source") or "").lower() == "trade_log_auditor"
            or str(candidate.get("source_agent") or "").lower() == "trade_log_auditor"
            or str(candidate.get("finding_id") or "").startswith("audit_")
        )
        if not from_auditor:
            return False
        if audit_status_by_key:
            dedup_key = evidence.get("dedup_key")
            live = audit_status_by_key.get(str(dedup_key)) if dedup_key else None
            if live is not None:
                return live in ("resolved", "dismissed")
        if candidate.get("suppressed_by_audit"):
            suppressed_at = str(candidate.get("suppressed_at") or "")
            restored_at = str(candidate.get("restored_at") or "")
            if restored_at <= suppressed_at:
                return True
        if str(evidence.get("status") or "").lower() in (
            "resolved", "dismissed"
        ):
            return True
        return str(candidate.get("title") or "").startswith(("[RESOLVED]", "[DISMISSED]"))

    def _fetch_collection_docs(
        self,
        collection_name: str,
        limit: int = 500,
        order_by_field: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        try:
            db = self._get_db()
            coll = db.collection(collection_name)
            docs = []
            stream = None
            if order_by_field:
                try:
                    from google.cloud import firestore
                    stream = coll.order_by(order_by_field, direction=firestore.Query.DESCENDING).limit(limit).stream()
                except Exception as ex:
                    logger.debug(f"Native order_by on {collection_name}.{order_by_field} failed ({ex}); using fallback stream.")
                    stream = None

            if stream is None:
                try:
                    stream = coll.limit(limit).stream()
                except Exception:
                    stream = coll.stream()

            for doc in stream:
                d = doc.to_dict() or {}
                d.setdefault("doc_id", doc.id)
                docs.append(d)

            # In-memory sorting fallback if order_by_field was requested
            if order_by_field and docs:
                docs.sort(
                    key=lambda x: str(
                        x.get(order_by_field)
                        or x.get("applied_at")
                        or x.get("created_at")
                        or x.get("timestamp")
                        or x.get("ts")
                        or ""
                    ),
                    reverse=True
                )
                docs = docs[:limit]

            return docs
        except Exception as e:
            logger.warning(f"Error fetching collection {collection_name}: {e}")
            return []

    # -----------------------------------------------------------------------
    # Computational Runtime & SLA Calculations
    # -----------------------------------------------------------------------

    @staticmethod
    def calculate_latency_percentiles(durations_ms: List[float]) -> LatencyStats:
        """Calculates p50, p95, p99, max and breach counts from durations in ms."""
        if not durations_ms:
            return LatencyStats()

        sorted_ms = sorted(durations_ms)
        n = len(sorted_ms)

        def get_p(pct: float) -> float:
            idx = int(math.ceil(pct / 100.0 * n)) - 1
            return round(sorted_ms[max(0, min(idx, n - 1))], 2)

        p50 = get_p(50)
        p95 = get_p(95)
        p99 = get_p(99)
        max_ms = round(sorted_ms[-1], 2)
        breaches = sum(1 for x in sorted_ms if x > SLA_P99_THRESHOLD_MS)

        return LatencyStats(
            p50_ms=p50,
            p95_ms=p95,
            p99_ms=p99,
            max_ms=max_ms,
            count=n,
            sla_breaches=breaches
        )

    @staticmethod
    def _extract_field_param(change: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
        """Extract ``(param_name, regime_key)`` from a ledger entry.

        Supports both the canonical ``field`` dotted path written by
        ``correction_ledger.record_change`` (``adaptive_pnl.<attr>`` or
        ``adaptive_pnl.effective_thresholds.<attr>.<regime>``) and legacy
        ``parameter`` / ``param`` keys.
        """
        field = change.get("field")
        if isinstance(field, str) and field.strip():
            parts = field.strip().split(".")
            if len(parts) >= 4 and parts[0] == "adaptive_pnl" and parts[1] == "effective_thresholds":
                return parts[2], ".".join(parts[3:])
            if len(parts) >= 2 and parts[0] == "adaptive_pnl":
                return parts[1], None
            return parts[-1], None
        legacy = change.get("parameter") or change.get("param")
        return (str(legacy), None) if legacy else (None, None)

    @staticmethod
    def _is_rollback_change(change: Dict[str, Any]) -> bool:
        """True when a ledger entry records a rollback/revert."""
        status = str(change.get("status") or "").strip().lower()
        decision = str(change.get("decision") or "").strip().lower()
        return (
            status == "reverted"
            or decision == "rollback"
            or bool(change.get("circuit_breaker_trip"))
            or change.get("reason") == "circuit_breaker_rollback"
        )

    @staticmethod
    def _extract_pf_evidence(change: Dict[str, Any]) -> Dict[str, Optional[float]]:
        """Extract PF pullback evidence fields from an applied_changes record."""
        ev = change.get("evidence") or {}
        if not isinstance(ev, dict):
            ev = {}

        def _num(val: Any) -> Optional[float]:
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                return None
            return float(val)

        measured_pf = _num(ev.get("measured_pf"))
        floor_pf = _num(ev.get("floor_pf"))
        baseline_pf = _num(ev.get("baseline_pf"))
        if baseline_pf is None:
            baseline_pf = _num(ev.get("pullback_baseline_pf"))
        delta_pf = _num(change.get("delta_pf"))
        if delta_pf is None and measured_pf is not None and baseline_pf is not None:
            delta_pf = round(measured_pf - baseline_pf, 4)
        return {
            "measured_pf": measured_pf,
            "floor_pf": floor_pf,
            "baseline_pf": baseline_pf,
            "delta_pf": delta_pf,
        }

    @classmethod
    def _extract_operator_feedback(cls, change: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Extract or normalize the machine-readable operator_feedback contract (bots#582 Item 7)."""
        ev = change.get("evidence") or {}
        if not isinstance(ev, dict):
            ev = {}
        raw_fb = ev.get("operator_feedback")
        engine = str(change.get("engine") or "").strip().lower()
        if not isinstance(raw_fb, dict) and engine != "adaptive":
            return None

        param_name, regime_key = cls._extract_field_param(change)
        pf_ev = cls._extract_pf_evidence(change)
        is_reverted = cls._is_rollback_change(change)
        status_str = str(change.get("status") or "applied").strip().lower()
        decision_str = str(change.get("decision") or "").strip().lower()
        applied_at = change.get("applied_at") or change.get("checkpoint") or change.get("timestamp")

        if isinstance(raw_fb, dict):
            fb = dict(raw_fb)
        else:
            old_v = change.get("old_value")
            new_v = change.get("new_value")
            delta_v = (
                round(float(new_v) - float(old_v), 4)
                if isinstance(old_v, (int, float)) and not isinstance(old_v, bool)
                and isinstance(new_v, (int, float)) and not isinstance(new_v, bool)
                else None
            )
            bucket = ev.get("bucket")
            fork_key = ev.get("fork_key") or regime_key
            if bucket is None and isinstance(fork_key, str) and "|" in fork_key:
                bucket = fork_key.split("|", 1)[1]
            score_val = ev.get("score")
            verdict = None
            if isinstance(score_val, (int, float)) and not isinstance(score_val, bool):
                verdict = "helped" if float(score_val) >= 0 else "hurt"
            fb = {
                "schema_version": "1.0",
                "symbol": change.get("symbol"),
                "action": ev.get("action_type") or param_name,
                "threshold_attr": param_name,
                "regime": ev.get("regime") or regime_key or "UNKNOWN",
                "bucket": bucket,
                "fork_key": fork_key,
                "before": old_v,
                "after": new_v,
                "delta": delta_v,
                "direction": decision_str or None,
                "score": score_val,
                "n": ev.get("n"),
                "cf_coverage": ev.get("cf_coverage"),
                "cf_confidence_avg": ev.get("cf_confidence_avg"),
                "top_contributing_outcomes": list(ev.get("top_contributing_outcomes") or []),
                "verdict": verdict,
                "why": ev.get("why") if isinstance(ev.get("why"), dict) else None,
                "rollback_state": {
                    "status": "reverted" if is_reverted else "pending_verification",
                    "baseline_pf": pf_ev["baseline_pf"],
                    "floor_pf": pf_ev["floor_pf"],
                    "measured_pf": pf_ev["measured_pf"],
                    "pending": not is_reverted,
                    "reverted": is_reverted,
                },
                "expected_effect": ev.get("expected_effect") if isinstance(ev.get("expected_effect"), dict) else None,
                "summary_text": change.get("reason") or "",
            }

        rb = dict(fb.get("rollback_state") or {})
        if is_reverted:
            rb["status"] = "reverted"
            rb["pending"] = False
            rb["reverted"] = True
        elif decision_str in ("persist_refused", "gate_rejected", "revert_persist_unpersisted"):
            # #688: a blocked write was never applied — do not present it as
            # pending PF verification.
            rb["status"] = "blocked"
            rb["pending"] = False
            rb["reverted"] = False
        for k in ("baseline_pf", "floor_pf", "measured_pf"):
            if pf_ev.get(k) is not None and rb.get(k) is None:
                rb[k] = pf_ev[k]
        fb["rollback_state"] = rb
        fb.setdefault("schema_version", "1.0")
        fb.setdefault("symbol", change.get("symbol"))
        fb["doc_id"] = change.get("doc_id")
        fb["applied_at"] = applied_at
        fb["status"] = status_str
        fb["decision"] = decision_str or fb.get("direction")
        return fb

    @classmethod
    def _build_operator_feedback_list(
        cls,
        applied_changes: List[Dict[str, Any]],
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        """Build newest-first structured operator feedback records from applied_changes."""
        out: List[Dict[str, Any]] = []
        for change in applied_changes:
            fb = cls._extract_operator_feedback(change)
            if fb is not None:
                out.append(fb)
                if len(out) >= limit:
                    break
        return out

    # -----------------------------------------------------------------------
    # Rolling Effectiveness & S-Score Calculation
    # -----------------------------------------------------------------------

    @classmethod
    def _chronological_resolved_actions(
        cls,
        actions: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Return resolved actions sorted oldest-to-newest when timestamps exist.

        Firestore queries return ``adaptive_action_log`` newest-first (DESC),
        while rolling ``[-window:]`` slices expect oldest-to-newest order.
        Untimestamped inputs (such as synthetic unit-test lists) preserve their
        input order.
        """
        resolved = [a for a in actions if cls._action_is_resolved(a)]
        if not any(a.get("created_at") or a.get("timestamp") for a in resolved):
            return resolved

        epoch = datetime.min.replace(tzinfo=timezone.utc)

        def _sort_key(action: Dict[str, Any]) -> Tuple[int, datetime, str]:
            raw_ts = action.get("created_at") or action.get("timestamp")
            dt = cls._parse_iso_datetime(raw_ts)
            if dt is not None:
                return (1, dt, "")
            return (0, epoch, str(raw_ts or ""))

        return sorted(resolved, key=_sort_key)

    @classmethod
    def calculate_raw_pnl_sign_rate(cls, actions: List[Dict[str, Any]], window: int = 20) -> float:
        """
        Calculates raw trade P&L sign rate in [-1.0, 1.0] across the newest
        ``window`` resolved actions.
        Each resolved action produces:
          +1.0 if final_pnl > 0 or realized_r > 0
          -1.0 if final_pnl < 0 or realized_r < 0
           0.0 if neutral / flat
        """
        resolved_actions = cls._chronological_resolved_actions(actions)
        target_actions = resolved_actions[-window:] if len(resolved_actions) > window else resolved_actions
        if not target_actions:
            return 0.0

        scores = []
        for a in target_actions:
            outcome = a.get("outcome") or {}
            raw_pnl = a.get("final_pnl") if a.get("final_pnl") is not None else outcome.get("final_pnl")
            pnl = 0.0 if raw_pnl is None else float(raw_pnl)
            raw_r = a.get("realized_r") if a.get("realized_r") is not None else outcome.get("realized_r")
            r = None if raw_r is None else float(raw_r)
            score = 0.0
            if pnl > 0.0 or (r is not None and r > 0.0):
                score = 1.0
            elif pnl < 0.0 or (r is not None and r < 0.0):
                score = -1.0
            scores.append(score)

        return round(sum(scores) / len(scores), 3)

    @classmethod
    def calculate_counterfactual_effectiveness(
        cls,
        actions: List[Dict[str, Any]],
        window: int = 20,
    ) -> Dict[str, Any]:
        """
        Compute true engine effectiveness from counterfactual attribution
        (``outcome.counterfactual_r`` weighted by ``outcome.cf_confidence``)
        over the newest ``window`` resolved actions, separate from raw trade
        P&L sign rate.
        """
        resolved_actions = cls._chronological_resolved_actions(actions)
        target = resolved_actions[-window:] if len(resolved_actions) > window else resolved_actions
        resolved_count = len(target)

        weighted_sum = 0.0
        weight_total = 0.0
        cf_helped = 0
        cf_hurt = 0
        cf_neutral = 0
        cf_exact = 0
        cf_model_based = 0
        cf_coupled = 0
        conf_sum = 0.0
        reconciled_count = 0
        with_pnl_breakdown = 0

        for a in target:
            outcome = a.get("outcome") or {}
            if outcome.get("reconciled") is True:
                reconciled_count += 1
            if isinstance(outcome.get("pnl_breakdown"), dict) and outcome.get("pnl_breakdown"):
                with_pnl_breakdown += 1
            cf_r = a.get("counterfactual_r") if a.get("counterfactual_r") is not None else outcome.get("counterfactual_r")
            if isinstance(cf_r, bool) or not isinstance(cf_r, (int, float)):
                continue
            raw_conf = a.get("cf_confidence") if a.get("cf_confidence") is not None else outcome.get("cf_confidence")
            conf = float(raw_conf) if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool) else 1.0
            conf = max(0.0, min(1.0, conf))
            if conf <= 0.0:
                conf = 1.0
            is_model = bool(
                a.get("cf_model_based")
                or outcome.get("cf_model_based")
                or str(outcome.get("cf_attribution_mode") or "").lower() == "model_based"
            )
            is_coupled = bool(a.get("cf_coupled") or outcome.get("cf_coupled"))
            if is_model:
                cf_model_based += 1
            else:
                cf_exact += 1
            if is_coupled:
                cf_coupled += 1
            conf_sum += conf

            cf_val = float(cf_r)
            if cf_val > 0.0:
                sign = 1.0
                cf_helped += 1
            elif cf_val < 0.0:
                sign = -1.0
                cf_hurt += 1
            else:
                sign = 0.0
                cf_neutral += 1
            weighted_sum += sign * conf
            weight_total += conf

        cf_count = cf_helped + cf_hurt + cf_neutral
        cf_coverage = round(cf_count / resolved_count, 3) if resolved_count else 0.0
        cf_confidence_avg = round(conf_sum / cf_count, 3) if cf_count > 0 else None
        score = round(weighted_sum / weight_total, 3) if weight_total > 0.0 else None
        return {
            "score": score,
            "cf_coverage": cf_coverage,
            "cf_count": cf_count,
            "resolved_count": resolved_count,
            "cf_helped_count": cf_helped,
            "cf_hurt_count": cf_hurt,
            "cf_neutral_count": cf_neutral,
            "cf_exact_count": cf_exact,
            "cf_model_based_count": cf_model_based,
            "cf_coupled_count": cf_coupled,
            "unattributed_count": max(0, resolved_count - cf_count),
            "cf_confidence_avg": cf_confidence_avg,
            "reconciled_count": reconciled_count,
            "actions_with_pnl_breakdown": with_pnl_breakdown,
        }

    @classmethod
    def _extract_provenance_summary(
        cls,
        applied_changes: List[Dict[str, Any]],
        actions: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Extract latest audit provenance across applied_changes and action logs (bots#582 Item 8)."""
        config_fp = None
        outcome_doc_ids = None
        seed_pool_prov = None
        pnl_breakdown = None

        for change in applied_changes:
            ev = change.get("evidence") or {}
            if not isinstance(ev, dict):
                ev = {}
            if not config_fp:
                fp = change.get("config_fingerprint") or ev.get("config_fingerprint")
                if fp:
                    config_fp = str(fp)
            if outcome_doc_ids is None and isinstance(ev.get("outcome_doc_ids"), list):
                outcome_doc_ids = list(ev["outcome_doc_ids"])
            if seed_pool_prov is None and isinstance(ev.get("seed_pool_provenance"), dict):
                seed_pool_prov = dict(ev["seed_pool_provenance"])
            elif seed_pool_prov is None and ev.get("synthetic_seed_n") is not None:
                seed_pool_prov = {"synthetic_seed_n": ev.get("synthetic_seed_n")}
            if pnl_breakdown is None and isinstance(ev.get("pnl_breakdown"), dict):
                pnl_breakdown = dict(ev["pnl_breakdown"])

        if not config_fp:
            for a in actions:
                outcome = a.get("outcome") or {}
                fp = a.get("config_fingerprint") or outcome.get("config_fingerprint")
                if fp:
                    config_fp = str(fp)
                    break

        return {
            "config_fingerprint": config_fp,
            "outcome_doc_ids": outcome_doc_ids or [],
            "seed_pool_provenance": seed_pool_prov,
            "pnl_breakdown": pnl_breakdown,
        }

    @staticmethod
    def _cf_provenance_from_stats(cf_stats: Dict[str, Any]) -> Dict[str, Any]:
        """Extract CF attribution provenance breakdown from calculated CF stats."""
        return {
            "cf_coverage": cf_stats["cf_coverage"],
            "cf_count": cf_stats["cf_count"],
            "resolved_count": cf_stats["resolved_count"],
            "cf_exact_count": cf_stats["cf_exact_count"],
            "cf_model_based_count": cf_stats["cf_model_based_count"],
            "cf_coupled_count": cf_stats["cf_coupled_count"],
            "unattributed_count": cf_stats["unattributed_count"],
            "cf_confidence_avg": cf_stats["cf_confidence_avg"],
            "reconciled_count": cf_stats["reconciled_count"],
            "actions_with_pnl_breakdown": cf_stats["actions_with_pnl_breakdown"],
        }

    @staticmethod
    def _parse_iso_datetime(value: Any) -> Optional[datetime]:
        """Parse an ISO-8601 string or datetime into a UTC-aware datetime."""
        if isinstance(value, datetime):
            return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        if not isinstance(value, str) or not value.strip():
            return None
        try:
            text = value.strip()
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            dt = datetime.fromisoformat(text)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except Exception:
            return None

    @staticmethod
    def _action_is_resolved(action: Dict[str, Any]) -> bool:
        """Return True if an action record has been resolved with a trade outcome."""
        outcome = action.get("outcome") or {}
        return bool(action.get("resolved") or outcome.get("resolved"))

    @classmethod
    def _is_legacy_orphan_action(cls, action: Dict[str, Any]) -> bool:
        """Return True for archived rows or pre-#582 unlinked timestamped orphans."""
        outcome = action.get("outcome") or {}
        if action.get("archived") or outcome.get("archived"):
            return True
        if cls._action_is_resolved(action) or action.get("dedup_key"):
            return False
        doc_id = str(action.get("doc_id") or "")
        return bool(_LEGACY_TIMESTAMPED_DOC_ID_RE.match(doc_id))

    @classmethod
    def _expand_overview_docs(
        cls, overview_docs: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Normalize bot_overview docs to one payload per bot for aggregation.

        Production shape is a single ``current`` doc:
        ``{"data": {"bot1": {symbol, bucket*, mc_*, ml_*, ...}, ...}}``.
        Flat per-symbol docs (tests/legacy) pass through unchanged. Pre-fix
        publishers wrote shared ``data.mc_*``/``data.ml_*`` scalars
        (last-writer-wins); those surface once as a pseudo-doc only when no
        per-bot payload carries mc_/ml_ keys, so stale flat keys left in
        the doc can never double-count after bots move to per-bot writes.
        """
        expanded: List[Dict[str, Any]] = []
        legacy: Dict[str, Any] = {}
        for doc in overview_docs or []:
            if not isinstance(doc, dict):
                continue
            data = doc.get("data")
            if isinstance(data, list):
                expanded.extend(item for item in data if isinstance(item, dict))
            elif isinstance(data, dict) and data.get("symbol"):
                expanded.append(dict(data))
            elif isinstance(data, dict):
                for key, val in data.items():
                    if isinstance(val, dict):
                        expanded.append(dict(val))
                    elif isinstance(key, str) and key.startswith(("mc_", "ml_", "forecast_")):
                        legacy[key] = val
            else:
                expanded.append(doc)
        if legacy and not any(
            any(k.startswith(("mc_", "ml_", "forecast_")) for k in item) for item in expanded
        ):
            expanded.append(legacy)
        return expanded

    @classmethod
    def _extract_open_position_buckets(
        cls,
        overview_docs: List[Dict[str, Any]],
        status_docs: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Build a symbol -> open bucket list map from bot_overview and bot_status."""
        active_counts: Dict[str, int] = {}
        for st in status_docs or []:
            sym = str(st.get("symbol") or st.get("doc_id") or "").strip().upper()
            if not sym:
                continue
            raw_count = st.get("active_buckets")
            if isinstance(raw_count, (int, float)) and not isinstance(raw_count, bool):
                active_counts[sym] = int(raw_count)

        sym_items: List[Dict[str, Any]] = []
        for doc in overview_docs or []:
            data = doc.get("data")
            if isinstance(data, list):
                sym_items.extend(item for item in data if isinstance(item, dict))
            elif isinstance(data, dict):
                bots = data.get("bots")
                if isinstance(bots, list):
                    sym_items.extend(item for item in bots if isinstance(item, dict))
                elif data.get("symbol"):
                    sym_items.append(data)
                else:
                    sym_items.extend(v for v in data.values() if isinstance(v, dict))
            elif doc.get("symbol"):
                sym_items.append(doc)

        open_by_symbol: Dict[str, List[Dict[str, Any]]] = {}
        for item in sym_items:
            sym = str(item.get("symbol") or "").strip().upper()
            if not sym:
                continue
            # Live bot_status overrides stale bot_overview snapshots after restarts/closes.
            if sym in active_counts and active_counts[sym] <= 0:
                continue
            for key, val in item.items():
                if not (isinstance(key, str) and key.startswith("bucket") and isinstance(val, dict)):
                    continue
                if val.get("entryPrice") is None and not val.get("active"):
                    continue
                group = val.get("group")
                bucket_id = val.get("bucket_id")
                alias = (
                    f"{str(group).strip().lower()}:{bucket_id}"
                    if group is not None and bucket_id is not None
                    else None
                )
                open_by_symbol.setdefault(sym, []).append({
                    "alias": alias,
                    "entry_time": cls._parse_iso_datetime(val.get("entryTime")),
                    "entry_price": val.get("entryPrice"),
                })
        return open_by_symbol

    @classmethod
    def _is_open_position_action(
        cls,
        action: Dict[str, Any],
        open_buckets_by_symbol: Optional[Dict[str, List[Dict[str, Any]]]],
    ) -> bool:
        """Return True if an unresolved action belongs to a currently open bucket."""
        if not open_buckets_by_symbol or cls._action_is_resolved(action):
            return False
        sym = str(action.get("symbol") or "").strip().upper()
        open_buckets = open_buckets_by_symbol.get(sym) or []
        if not open_buckets:
            return False

        ctx = action.get("context") or {}
        aliases = {
            str(a).strip().lower()
            for a in (action.get("position_aliases") or ctx.get("position_aliases") or [])
            if a is not None and str(a).strip()
        }
        if not aliases:
            return False

        action_dt = cls._parse_iso_datetime(action.get("created_at") or action.get("timestamp"))
        for bucket in open_buckets:
            alias = bucket.get("alias")
            if not alias or alias not in aliases:
                continue
            entry_dt = bucket.get("entry_time")
            if action_dt is not None and entry_dt is not None:
                if action_dt < entry_dt - timedelta(seconds=60):
                    continue
            return True
        return False

    def _fetch_open_position_buckets(
        self,
        overview_docs: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Fetch live bot_status + bot_overview docs and return open buckets per symbol."""
        if overview_docs is None:
            overview_docs = self._fetch_collection_docs("bot_overview", limit=50)
        status_docs = self._fetch_collection_docs("bot_status", limit=50)
        return self._extract_open_position_buckets(overview_docs, status_docs)

    @classmethod
    def _evaluate_governance_summary(
        cls,
        actions: List[Dict[str, Any]],
        applied_changes: List[Dict[str, Any]],
        window: int = 10,
        open_buckets_by_symbol: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    ) -> Dict[str, Any]:
        """Compute unresolved-rate, CF coverage drop, shadow/blocked counts, and alert candidates."""
        eligible_actions: List[Dict[str, Any]] = []
        legacy_orphans_excluded = 0
        open_position_actions_excluded = 0
        for a in actions:
            if cls._is_legacy_orphan_action(a):
                legacy_orphans_excluded += 1
                continue
            if cls._is_open_position_action(a, open_buckets_by_symbol):
                open_position_actions_excluded += 1
                continue
            eligible_actions.append(a)

        total_actions = len(eligible_actions)
        chron = cls._chronological_resolved_actions(eligible_actions)
        unresolved_count = max(0, total_actions - len(chron))
        unresolved_rate = round(unresolved_count / total_actions, 4) if total_actions else 0.0

        if len(chron) >= 2 * GOVERNANCE_ALERT_MIN_ACTIONS:
            split_idx = max(GOVERNANCE_ALERT_MIN_ACTIONS, len(chron) - min(window, len(chron) // 2))
            prior_slice = chron[:split_idx]
            recent_slice = chron[split_idx:]
        else:
            prior_slice = []
            recent_slice = chron[-window:] if len(chron) > window else chron

        recent_cf = cls.calculate_counterfactual_effectiveness(recent_slice, window=max(window, len(recent_slice)))
        recent_cf_cov = recent_cf["cf_coverage"]
        prior_cf_cov = (
            cls.calculate_counterfactual_effectiveness(prior_slice, window=len(prior_slice))["cf_coverage"]
            if prior_slice
            else None
        )
        cf_drop = (
            round(max(0.0, float(prior_cf_cov) - float(recent_cf_cov)), 4)
            if prior_cf_cov is not None and prior_cf_cov > 0.0
            else 0.0
        )

        recommended_count = 0
        blocked_changes = []
        for c in applied_changes:
            status_str = str(c.get("status") or "").strip().lower()
            ev = c.get("evidence") or {}
            if status_str == "recommended" or (isinstance(ev, dict) and ev.get("shadow_mode")):
                recommended_count += 1
            elif status_str == "blocked" or str(c.get("decision") or "").strip().lower() == "gate_rejected":
                blocked_changes.append(c)

        unresolved_alert = (
            total_actions >= GOVERNANCE_ALERT_MIN_ACTIONS
            and unresolved_rate > GOVERNANCE_UNRESOLVED_RATE_THRESHOLD
        )
        partial_cf_drop = (
            len(recent_slice) >= GOVERNANCE_ALERT_MIN_ACTIONS
            and 0.0 < recent_cf_cov < GOVERNANCE_CF_COVERAGE_MIN
        )
        historical_cf_drop = (
            len(recent_slice) >= GOVERNANCE_ALERT_MIN_ACTIONS
            and prior_cf_cov is not None
            and prior_cf_cov > 0.0
            and (cf_drop >= GOVERNANCE_CF_COVERAGE_DROP_DELTA or recent_cf_cov < GOVERNANCE_CF_COVERAGE_MIN)
        )
        cf_drop_alert = bool(partial_cf_drop or historical_cf_drop)

        return {
            "total_actions": total_actions,
            "resolved_actions": len(chron),
            "unresolved_actions": unresolved_count,
            "unresolved_action_rate": unresolved_rate,
            "legacy_orphans_excluded": legacy_orphans_excluded,
            "open_position_actions_excluded": open_position_actions_excluded,
            "cf_coverage": recent_cf_cov,
            "prior_cf_coverage": prior_cf_cov,
            "cf_coverage_drop": cf_drop,
            "recommended_only_count": recommended_count,
            "blocked_writes_count": len(blocked_changes),
            "blocked_changes": blocked_changes,
            "unresolved_rate_alert": unresolved_alert,
            "cf_coverage_drop_alert": cf_drop_alert,
            "healthy": not (unresolved_alert or cf_drop_alert or len(blocked_changes) > 0),
        }

    @staticmethod
    def _categorize_entry_block_reason(decision: Dict[str, Any]) -> str:
        """Map an entry_decisions block snapshot to a concise attribution bucket."""
        lowered = str(decision.get("reason") or "").lower()
        if "portfolio" in lowered or "cluster_exposure" in lowered:
            return "portfolio_budget"
        if "rvol" in lowered:
            # Live relative-volume floor gate (RVolFloorFilter).
            return "rvol_too_low"
        if "insufficient" in lowered:
            return "insufficient_15min_data"
        if "displacement" in lowered:
            return "net_displacement"
        if "mtf" in lowered:
            # Retain attribution for archived entry_decisions only. The MTF
            # veto no longer runs in the current strategy entry path.
            return "legacy_mtf_blocked"
        filter_name = str(decision.get("filter_name") or "").strip()
        if filter_name == "MinEdgeFilter":
            # Retired opt-in gate; keep the historical label explicit.
            return "legacy_min_edge_gate"
        return filter_name or "entry_blocked"

    @staticmethod
    def _extract_execution_entry_blocks(exec_metrics: List[Dict[str, Any]]) -> Dict[str, int]:
        """Aggregate pre-queue `entry_blocked_*` counters from execution_metrics snapshots."""
        blocks: Dict[str, int] = {}
        for em in exec_metrics:
            snap = em.get("snapshot")
            counters = snap.get("counters") if isinstance(snap, dict) else em.get("counters")
            if not isinstance(counters, dict):
                continue
            for key, val in counters.items():
                if (
                    isinstance(key, str)
                    and key.startswith("entry_blocked_")
                    and isinstance(val, (int, float))
                    and not isinstance(val, bool)
                    and val > 0
                ):
                    if key == "entry_blocked_mtf_blocked":
                        # Historical counter name; current code no longer emits it.
                        key = "legacy_entry_blocked_mtf"
                    blocks[key] = blocks.get(key, 0) + int(val)
        return blocks

    _MANUAL_TRADE_REASONS = frozenset({
        "manual_dashboard",
        "manual",
        "manual_close",
        "exit_close_all",
        "exit_close_profitable",
        "cli_close_all",
        "fleet_kill_flatten_all",
    })

    @classmethod
    def _match_admitted_trade_pnls(
        cls,
        trades: List[Dict[str, Any]],
        allowed_symbols: Optional[set] = None,
        earliest_ts: Optional[datetime] = None,
    ) -> List[float]:
        """Extract realized PnL values for engine-executed trades matching the entry window."""
        window_start = earliest_ts - timedelta(seconds=60) if earliest_ts is not None else None
        pnls: List[float] = []
        for t in trades:
            entry_source = str(t.get("entrySource") or t.get("entry_source") or "").strip().lower()
            reason_lower = str(t.get("reason") or "").strip().lower()
            if entry_source == "manual_dashboard" or reason_lower in cls._MANUAL_TRADE_REASONS:
                continue
            raw_pnl = t.get("profitLoss")
            if raw_pnl is None:
                raw_pnl = t.get("pnl") if t.get("pnl") is not None else t.get("final_pnl")
            if isinstance(raw_pnl, bool) or not isinstance(raw_pnl, (int, float)):
                continue
            pnl_val = float(raw_pnl)
            if not math.isfinite(pnl_val):
                continue
            sym = str(t.get("symbol") or "").strip().upper()
            if allowed_symbols and sym and sym not in allowed_symbols:
                continue
            if window_start is not None:
                trade_ts = cls._parse_iso_datetime(
                    t.get("entryTime") or t.get("timestamp") or t.get("exitTime")
                )
                if trade_ts is not None and trade_ts < window_start:
                    continue
            pnls.append(pnl_val)
        return pnls

    @classmethod
    def _evaluate_entry_agent(
        cls,
        entry_decisions: List[Dict[str, Any]],
        trades: List[Dict[str, Any]],
        exec_metrics: List[Dict[str, Any]],
        actions: List[Dict[str, Any]],
        opportunity_candidates: Optional[List[Dict[str, Any]]] = None,
    ) -> AgentScoreCard:
        """Score current opportunity thresholds and retain archived funnel telemetry.

        Current agent decisions are recorded in ``opportunity_candidates.features``.
        Archived ``entry_decisions`` and ``adaptive_action_log`` rows remain
        readable for historical dashboards; they are not current MTF-gate events.
        """
        opportunity_candidates = opportunity_candidates or []
        rejected_candidates = 0
        admitted_candidates = 0
        admitted_wins = 0
        resolved_admitted = 0
        net_admitted_pnl = 0.0
        pre_queue_blocks: Dict[str, int] = {}
        exec_blocks = cls._extract_execution_entry_blocks(exec_metrics)
        quality_bands: Dict[str, int] = {}
        quality_reasons: Dict[str, int] = {}
        candidate_confidences: List[float] = []
        latest_quality_thresholds: Dict[str, Any] = {}
        latest_quality_at: Optional[datetime] = None

        for candidate in opportunity_candidates:
            raw_features = candidate.get("features")
            features = raw_features if isinstance(raw_features, dict) else {}
            band = str(features.get("entry_quality_band") or "unreported")
            reason = str(features.get("entry_quality_reason") or "unreported")
            quality_bands[band] = quality_bands.get(band, 0) + 1
            quality_reasons[reason] = quality_reasons.get(reason, 0) + 1
            confidence = candidate.get("confidence")
            if (
                not isinstance(confidence, bool)
                and isinstance(confidence, (int, float))
                and math.isfinite(float(confidence))
            ):
                candidate_confidences.append(float(confidence))
            candidate_at = cls._parse_iso_datetime(candidate.get("generated_at"))
            if candidate_at is not None and (
                latest_quality_at is None or candidate_at >= latest_quality_at
            ):
                latest_quality_at = candidate_at
                latest_quality_thresholds = {
                    key.replace("entry_quality_", "", 1): features.get(key)
                    for key in (
                        "entry_quality_min_confidence",
                        "entry_quality_rvol_floor",
                        "entry_quality_adx_soft_floor",
                        "entry_quality_breakout_atr_mult",
                    )
                    if features.get(key) is not None
                }

        if entry_decisions:
            allowed_symbols = set()
            earliest_allowed_ts: Optional[datetime] = None
            inline_wins = 0
            inline_resolved = 0
            inline_pnl_sum = 0.0

            for d in entry_decisions:
                res_str = str(d.get("result") or "").strip().upper()
                if res_str in ("BLOCKED", "REJECTED"):
                    rejected_candidates += 1
                    bucket = cls._categorize_entry_block_reason(d)
                    pre_queue_blocks[bucket] = pre_queue_blocks.get(bucket, 0) + 1
                elif res_str in ("ALLOWED", "ADMITTED"):
                    admitted_candidates += 1
                    sym = str(d.get("symbol") or "").strip().upper()
                    if sym:
                        allowed_symbols.add(sym)
                    dt = cls._parse_iso_datetime(d.get("timestamp") or d.get("created_at"))
                    if dt is not None and (earliest_allowed_ts is None or dt < earliest_allowed_ts):
                        earliest_allowed_ts = dt
                    raw_outcome = d.get("outcome")
                    outcome = raw_outcome if isinstance(raw_outcome, dict) else {}
                    inline_pnl = d.get("final_pnl") if d.get("final_pnl") is not None else outcome.get("final_pnl")
                    if (
                        not isinstance(inline_pnl, bool)
                        and isinstance(inline_pnl, (int, float))
                        and math.isfinite(float(inline_pnl))
                    ):
                        pnl_val = float(inline_pnl)
                        inline_resolved += 1
                        inline_pnl_sum += pnl_val
                        if pnl_val > 0:
                            inline_wins += 1

            for key, cnt in exec_blocks.items():
                pre_queue_blocks[key] = pre_queue_blocks.get(key, 0) + cnt

            if inline_resolved > 0:
                admitted_wins = inline_wins
                resolved_admitted = inline_resolved
                net_admitted_pnl = inline_pnl_sum
            elif admitted_candidates > 0 and trades:
                matched_pnls = cls._match_admitted_trade_pnls(
                    trades,
                    allowed_symbols=allowed_symbols or None,
                    earliest_ts=earliest_allowed_ts,
                )
                resolved_admitted = len(matched_pnls)
                admitted_wins = sum(1 for p in matched_pnls if p > 0)
                net_admitted_pnl = sum(matched_pnls)
        else:
            legacy_entry_actions = [
                a for a in actions
                if a.get("action_type", "").startswith("entry_") or "entry" in a.get("action_type", "")
            ]
            if legacy_entry_actions:
                for a in legacy_entry_actions:
                    a_type = a.get("action_type", "")
                    raw_ctx = a.get("context")
                    ctx = raw_ctx if isinstance(raw_ctx, dict) else {}
                    sub = ctx.get("block_reason", a_type)
                    if "mtf" in str(sub).lower():
                        sub = "legacy_mtf_blocked"
                    elif "minedge" in str(sub).lower():
                        sub = "legacy_min_edge_gate"
                    pre_queue_blocks[sub] = pre_queue_blocks.get(sub, 0) + 1
                    if "block" in a_type or "reject" in a_type:
                        rejected_candidates += 1
                    else:
                        admitted_candidates += 1
                        resolved_admitted += 1
                        raw_outcome = a.get("outcome")
                        outcome = raw_outcome if isinstance(raw_outcome, dict) else {}
                        pnl = outcome.get("final_pnl", 0)
                        if not isinstance(pnl, bool) and isinstance(pnl, (int, float)) and math.isfinite(float(pnl)):
                            net_admitted_pnl += float(pnl)
                            if float(pnl) > 0:
                                admitted_wins += 1
            elif exec_blocks:
                rejected_candidates = sum(exec_blocks.values())
                pre_queue_blocks.update(exec_blocks)
                matched_pnls = cls._match_admitted_trade_pnls(trades)
                admitted_candidates = len(matched_pnls)
                resolved_admitted = len(matched_pnls)
                admitted_wins = sum(1 for p in matched_pnls if p > 0)
                net_admitted_pnl = sum(matched_pnls)

        total_entry_signals = rejected_candidates + admitted_candidates
        selectivity_ratio = round(rejected_candidates / total_entry_signals, 3) if total_entry_signals else 0.0
        admitted_win_rate = round(admitted_wins / resolved_admitted, 3) if resolved_admitted else None
        entry_status = (
            "DEGRADED"
            if (
                admitted_win_rate is not None
                and resolved_admitted >= 5
                and admitted_win_rate < 0.35
                and net_admitted_pnl < 0
            )
            else "HEALTHY"
        )
        has_opportunity_telemetry = bool(opportunity_candidates)
        headline_name = "Opportunity Candidates" if has_opportunity_telemetry else "Legacy Filter Selectivity"
        headline_value = (
            str(len(opportunity_candidates))
            if has_opportunity_telemetry
            else f"{round(selectivity_ratio * 100, 1)}%"
        )

        return AgentScoreCard(
            agent_name="AdaptiveEntryAgent",
            status=entry_status,
            headline_metric_name=headline_name,
            headline_metric_value=headline_value,
            metrics={
                "selectivity_ratio": selectivity_ratio,
                "admitted_win_rate": admitted_win_rate,
                "pre_queue_blocks": pre_queue_blocks,
                "total_signals_evaluated": total_entry_signals,
                "rejected_candidates": rejected_candidates,
                "admitted_candidates": admitted_candidates,
                "opportunity_candidate_count": len(opportunity_candidates),
                "opportunity_quality_bands": quality_bands,
                "opportunity_quality_reasons": quality_reasons,
                "mean_opportunity_confidence": (
                    round(sum(candidate_confidences) / len(candidate_confidences), 3)
                    if candidate_confidences else None
                ),
                "latest_quality_thresholds": latest_quality_thresholds,
            },
            summary=(
                "Tunes Opportunity Engine entry-quality thresholds; portfolio risk and sizing "
                "remain allocator-owned."
                if has_opportunity_telemetry
                else "Historical filter selectivity only; the MTF entry veto is retired."
            )
        )

    @classmethod
    def calculate_effectiveness_score(cls, actions: List[Dict[str, Any]], window: int = 20) -> float:
        """
        Backward-compatible rolling effectiveness score S in [-1.0, 1.0].
        Uses counterfactual attribution when available; otherwise falls back to
        the raw P&L sign rate so legacy callers/tests without CF data remain valid.
        """
        cf_stats = cls.calculate_counterfactual_effectiveness(actions, window=window)
        if cf_stats["score"] is not None:
            return cf_stats["score"]
        return cls.calculate_raw_pnl_sign_rate(actions, window=window)

    # -----------------------------------------------------------------------
    # Main Aggregate Methods
    # -----------------------------------------------------------------------

    @staticmethod
    def _forecast_daily_summary(docs: List[Dict[str, Any]], date_et) -> Dict[str, Any]:
        """Per-day MarketForecastAgent situation from candidate docs (#873).

        Pure aggregation over ``opportunity_candidates`` docs whose
        ``generated_at`` falls on ``date_et`` (America/New_York calendar
        day): totals, forecast coverage, mean p_up/expected_r/uncertainty,
        and the same split by symbol. Docs without a parseable
        ``generated_at`` are ignored (never guessed into a day).
        """
        from zoneinfo import ZoneInfo

        et_zone = ZoneInfo("America/New_York")
        total = 0
        with_forecast = 0
        p_ups: List[float] = []
        exp_rs: List[float] = []
        uncerts: List[float] = []
        by_symbol: Dict[str, Dict[str, Any]] = {}

        def _num(value):
            return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

        for doc in docs or []:
            if not isinstance(doc, dict):
                continue
            raw_ts = doc.get("generated_at")
            if not isinstance(raw_ts, str) or not raw_ts:
                continue
            try:
                parsed = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            except ValueError:
                continue
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            if parsed.astimezone(et_zone).date() != date_et:
                continue
            total += 1
            symbol = str(doc.get("symbol") or "UNKNOWN").upper()
            bucket = by_symbol.setdefault(
                symbol, {"total": 0, "with_forecast": 0, "p_ups": []}
            )
            bucket["total"] += 1
            features = doc.get("features") if isinstance(doc.get("features"), dict) else {}
            forecast = features.get("market_forecast") if isinstance(features, dict) else None
            if isinstance(forecast, dict):
                with_forecast += 1
                bucket["with_forecast"] += 1
                for key, acc in (("p_up", p_ups), ("expected_r", exp_rs), ("uncertainty", uncerts)):
                    val = _num(forecast.get(key))
                    if val is not None:
                        acc.append(val)
                p_up = _num(forecast.get("p_up"))
                if p_up is not None:
                    bucket["p_ups"].append(p_up)

        def _mean(vals):
            return round(sum(vals) / len(vals), 4) if vals else None

        return {
            "date": date_et.isoformat(),
            "total": total,
            "with_forecast": with_forecast,
            "coverage_pct": round(100.0 * with_forecast / total, 1) if total else None,
            "mean_p_up": _mean(p_ups),
            "mean_expected_r": _mean(exp_rs),
            "mean_uncertainty": _mean(uncerts),
            "by_symbol": {
                sym: {
                    "total": b["total"],
                    "with_forecast": b["with_forecast"],
                    "coverage_pct": (
                        round(100.0 * b["with_forecast"] / b["total"], 1) if b["total"] else None
                    ),
                    "mean_p_up": _mean(b["p_ups"]),
                }
                for sym, b in sorted(by_symbol.items())
            },
        }

    def _fetch_forecast_candidates_for_date(self, date_et, fallback_docs):
        """Range-query candidates for one ET day; fail-open to fallback docs."""
        from zoneinfo import ZoneInfo

        try:
            db = self._get_db()
            et_zone = ZoneInfo("America/New_York")
            start = datetime(date_et.year, date_et.month, date_et.day, tzinfo=et_zone)
            end = start + timedelta(days=1)
            start_iso = start.astimezone(timezone.utc).isoformat()
            end_iso = end.astimezone(timezone.utc).isoformat()
            stream = (
                db.collection("opportunity_candidates")
                .where("generated_at", ">=", start_iso)
                .where("generated_at", "<", end_iso)
                .limit(5000)
                .stream()
            )
            docs = []
            for doc in stream:
                data = doc.to_dict() if hasattr(doc, "to_dict") else None
                if isinstance(data, dict):
                    data.setdefault("doc_id", getattr(doc, "id", None))
                    docs.append(data)
            return docs
        except Exception as ex:
            logger.debug(f"forecast daily range query failed ({ex}); using fetched population")
            return list(fallback_docs or [])

    def get_summary(self, date_str: Optional[str] = None) -> Dict[str, Any]:
        """
        Returns high-level fleet overview, health status, and KPI scorecard
        across all autonomous agents. ``date_str`` (YYYY-MM-DD, ET) selects
        the day for the MarketForecastAgent daily situation (#873); invalid
        or omitted values fall back to today (America/New_York).
        """
        from zoneinfo import ZoneInfo

        try:
            _forecast_date = (
                datetime.strptime(str(date_str), "%Y-%m-%d").date()
                if date_str
                else datetime.now(ZoneInfo("America/New_York")).date()
            )
        except (TypeError, ValueError):
            _forecast_date = datetime.now(ZoneInfo("America/New_York")).date()
        _summary_cache_key = "summary" if not date_str else f"summary:{_forecast_date.isoformat()}"
        cached = self._get_from_cache(_summary_cache_key)
        if cached is not None:
            return cached

        # Fetch telemetry using canonical bot Firestore timestamp fields.
        actions = self._fetch_collection_docs("adaptive_action_log", limit=500, order_by_field="created_at")
        applied_changes = self._fetch_collection_docs("applied_changes", limit=200, order_by_field="applied_at")
        exec_metrics = self._fetch_collection_docs("execution_metrics", limit=500, order_by_field="timestamp")
        entry_decisions = self._fetch_collection_docs("entry_decisions", limit=500, order_by_field="timestamp")
        opportunity_candidates = self._fetch_collection_docs(
            "opportunity_candidates", limit=500, order_by_field="generated_at"
        )
        trades = self._fetch_collection_docs("trades", limit=500, order_by_field="timestamp")
        learning_cands = self._fetch_collection_docs("learning_candidates", limit=100, order_by_field="created_at")
        # Live audit status wins over fold-time snapshots (same rule as the
        # /api/learning-candidates list): closures that bypass /audit-review
        # (aged_out etc.) otherwise leave closed rows in the population.
        audit_status_by_key = {
            str(d.get("key")): str(d.get("status") or "").lower()
            for d in self._fetch_collection_docs("audit_findings", limit=500)
            if d.get("key")
        }
        # Use the same population as /api/learning-candidates: suppressed auditor
        # rows and retained archived/expired history are not pending proposals.
        learning_cands = [
            c for c in learning_cands
            if str(c.get("status") or "pending_review") not in ("archived", "expired")
            and not self._is_suppressed_learning_candidate(c, audit_status_by_key)
        ]
        audit_findings = self._fetch_collection_docs("audit_findings", limit=100, order_by_field="created_at")
        overview_docs = self._fetch_collection_docs("bot_overview", limit=50)
        # Production bot_overview is one `current` doc with per-bot payloads
        # nested under data.botN; expand once so intent/ML/MC aggregation
        # below reads per-bot fields instead of the wrapper doc.
        overview_docs = self._expand_overview_docs(overview_docs)

        # 1. Runtime & Latency Metrics
        adaptive_latencies_ms = []
        marks_latencies_ms = []
        orders_latencies_ms = []
        throttle_bypasses = 0
        total_ticks = 0

        for em in exec_metrics:
            total_ticks += 1
            if em.get("proximity_throttled"):
                throttle_bypasses += 1
            
            # Nanoseconds to milliseconds
            ns_a = em.get("cascade_phase_adaptive_ns")
            if ns_a is not None and isinstance(ns_a, (int, float)):
                adaptive_latencies_ms.append(ns_a / 1e6)
            
            ns_m = em.get("cascade_phase_marks_ns")
            if ns_m is not None and isinstance(ns_m, (int, float)):
                marks_latencies_ms.append(ns_m / 1e6)
            
            ns_o = em.get("cascade_phase_orders_ns")
            if ns_o is not None and isinstance(ns_o, (int, float)):
                orders_latencies_ms.append(ns_o / 1e6)

        sla_adaptive = self.calculate_latency_percentiles(adaptive_latencies_ms)
        sla_marks = self.calculate_latency_percentiles(marks_latencies_ms)
        sla_orders = self.calculate_latency_percentiles(orders_latencies_ms)

        # 2. Agent 1: AgentOrchestrator
        # Intent-to-regime match and conflict resolution
        total_regime_checks = 0
        intent_matches = 0
        conflict_arbitrations = 0
        shadowed_exits = 0
        total_evals = 0

        for b in overview_docs:
            regime = b.get("regime_status") or b.get("macro_regime")
            intent = b.get("strategy_intent")
            if regime and intent:
                total_regime_checks += 1
                if (regime == "BULL" and "GROWTH" in intent) or \
                   (regime in ("NEUTRAL", "RANGE") and "RANGE" in intent or "INCOME" in intent) or \
                   (regime in ("BEAR", "HIGH_VIX") and "DEFENSIVE" in intent):
                    intent_matches += 1

        orchestrator_match_rate = round(intent_matches / total_regime_checks, 3) if total_regime_checks else 1.0

        # #646: fleet ML-exit status. The bundled model is fleet-identical, so
        # sample_count/trained_at aggregate by max; resolved policy prefers
        # the strongest non-parity policy any bot resolved to; model status
        # is "approved" if any bot reports it, else the most common status.
        _policy_rank = {"parity": 0, "ml_shadow": 1, "ml_advisory": 2, "ml_weighted": 3}
        _resolved_policy = "parity"
        for _b in overview_docs:
            _p = str(_b.get("ml_exit_arbitration_resolved_policy") or "parity")
            if _policy_rank.get(_p, 0) > _policy_rank.get(_resolved_policy, 0):
                _resolved_policy = _p
        _statuses = [
            str(_b.get("ml_exit_model_status"))
            for _b in overview_docs
            if _b.get("ml_exit_model_status")
        ]
        if "approved" in _statuses:
            _model_status = "approved"
        elif _statuses:
            _model_status = sorted(
                _statuses, key=lambda s: (-_statuses.count(s), s)
            )[0]
        else:
            _model_status = None
        _trained_candidates = [
            float(_b.get("ml_exit_model_trained_at"))
            for _b in overview_docs
            if isinstance(_b.get("ml_exit_model_trained_at"), (int, float))
        ]

        _ml_metrics = {
            "ml_exit_arbitration_enabled": any(
                b.get("ml_exit_arbitration_enabled", False) for b in overview_docs
            ),
            "ml_arbitration_invocations": sum(
                (b.get("ml_arbitration_invocations") or 0) for b in overview_docs
            ),
            "ml_critical_bypass_count": sum(
                (b.get("ml_critical_bypass_count") or 0) for b in overview_docs
            ),
            "ml_exit_arbitration_resolved_policy": _resolved_policy,
            "ml_exit_model_status": _model_status,
            "ml_exit_model_trained_at": max(_trained_candidates) if _trained_candidates else None,
            "ml_exit_model_sample_count": max(
                [
                    int(_b.get("ml_exit_model_sample_count") or 0)
                    for _b in overview_docs
                ] + [0]
            ),
            "ml_exit_model_profit_head_count": max(
                [
                    int(_b.get("ml_exit_model_profit_head_count") or 0)
                    for _b in overview_docs
                ] + [0]
            ),
            "ml_exit_model_validation_approved": any(
                b.get("ml_exit_model_validation_approved", False) for b in overview_docs
            ),
        }

        # #544: fleet pre-trade Monte Carlo status (bots#544). Counts sum
        # across bots; last-probabilities are per-symbol snapshots, so the
        # fleet card shows the max (labelled "Max ..."), never a pretend
        # average. Gate-active wins over shadow, mirroring the strongest-
        # policy rule above: one TOTAL_RETURN bot in gate mode must not be
        # hidden behind other bots still shadowing.
        def _mc_num(value):
            return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

        _mc_gate_active = any(
            bool(b.get("mc_enabled", False)) and b.get("mc_shadow_mode", True) is False
            for b in overview_docs
        )
        _mc_p_assign = [
            _v for _v in (_mc_num(b.get("mc_last_p_assignment")) for b in overview_docs)
            if _v is not None
        ]
        _mc_p_stop = [
            _v for _v in (_mc_num(b.get("mc_last_p_stop_hit")) for b in overview_docs)
            if _v is not None
        ]
        _mc_metrics = {
            "mc_enabled": any(b.get("mc_enabled", False) for b in overview_docs),
            "mc_shadow_mode": not _mc_gate_active,
            "mc_gate_active": _mc_gate_active,
            "mc_evaluations": sum(
                int(b.get("mc_evaluations") or 0)
                if isinstance(b.get("mc_evaluations"), (int, float)) else 0
                for b in overview_docs
            ),
            "mc_gate_defers": sum(
                int(b.get("mc_gate_defers") or 0)
                if isinstance(b.get("mc_gate_defers"), (int, float)) else 0
                for b in overview_docs
            ),
            "mc_last_p_assignment": max(_mc_p_assign) if _mc_p_assign else None,
            "mc_last_p_stop_hit": max(_mc_p_stop) if _mc_p_stop else None,
        }

        # #873: fleet MarketForecastAgent status (bots#854 shadow test).
        # Mode prefers the strongest any bot resolved to (off<shadow<
        # advisory<live) so one live bot is never hidden behind shadow
        # peers; approval requires any bot's published validation flag.
        # The daily situation aggregates opportunity_candidates for the
        # requested ET date — coverage is the week-1 plumbing check in #873.
        _fc_modes = [
            str(_b.get("forecast_mode"))
            for _b in overview_docs
            if _b.get("forecast_mode")
        ]
        _fc_rank = {"off": 0, "shadow": 1, "advisory": 2, "live": 3}
        _fc_mode = (
            max(_fc_modes, key=lambda m: _fc_rank.get(m, 0)) if _fc_modes else "off"
        )
        _fc_statuses = [
            str(_b.get("forecast_model_status"))
            for _b in overview_docs
            if _b.get("forecast_model_status")
        ]
        _fc_approved = any(
            bool(_b.get("forecast_model_approved", False)) for _b in overview_docs
        )
        if _fc_approved:
            _fc_status = "approved"
        elif _fc_statuses:
            _fc_status = sorted(
                _fc_statuses, key=lambda s: (-_fc_statuses.count(s), s)
            )[0]
        else:
            _fc_status = None
        _fc_versions = [
            str(_b.get("forecast_model_version"))
            for _b in overview_docs
            if _b.get("forecast_model_version")
        ]
        _fc_version = (
            sorted(_fc_versions, key=lambda s: (-_fc_versions.count(s), s))[0]
            if _fc_versions
            else None
        )
        _fc_daily_docs = (
            self._fetch_forecast_candidates_for_date(_forecast_date, opportunity_candidates)
            if date_str
            else opportunity_candidates
        )
        _fc_daily = self._forecast_daily_summary(_fc_daily_docs, _forecast_date)
        _fc_metrics = {
            "forecast_mode": _fc_mode,
            "forecast_model_version": _fc_version,
            "forecast_model_status": _fc_status,
            "forecast_model_approved": _fc_approved,
            "forecast_candidates_scored": sum(
                int(_b.get("forecast_candidates_scored") or 0)
                if isinstance(_b.get("forecast_candidates_scored"), (int, float))
                else 0
                for _b in overview_docs
            ),
            "forecast_bots_reporting": len(_fc_modes),
            "forecast_daily_date": _fc_daily["date"],
            "forecast_daily_total": _fc_daily["total"],
            "forecast_daily_with_forecast": _fc_daily["with_forecast"],
            "forecast_daily_coverage_pct": _fc_daily["coverage_pct"],
            "forecast_daily_mean_p_up": _fc_daily["mean_p_up"],
            "forecast_daily_mean_expected_r": _fc_daily["mean_expected_r"],
            "forecast_daily_mean_uncertainty": _fc_daily["mean_uncertainty"],
            "forecast_daily_by_symbol": _fc_daily["by_symbol"],
        }

        orchestrator_score = AgentScoreCard(
            agent_name="AgentOrchestrator",
            status="HEALTHY" if orchestrator_match_rate >= 0.8 else "DEGRADED",
            headline_metric_name="Intent Match Rate",
            headline_metric_value=f"{round(orchestrator_match_rate * 100, 1)}%",
            metrics={
                "intent_match_rate": orchestrator_match_rate,
                "intent_matches": intent_matches,
                "total_regime_checks": total_regime_checks,
                "conflict_arbitration_count": conflict_arbitrations,
                "shadowed_rule_ratio": 0.0,
                **_ml_metrics,
                **_mc_metrics,
            },
            summary="Arbitrates high-level regime posture and resolves exit conflicts. "
                    "ML exit arbitration metrics reflect Pillar 1 dynamic learned precedence; "
                    "MC metrics reflect #544 pre-trade Monte Carlo simulation (shadow recording "
                    "vs TOTAL_RETURN gate)."
        )

        # #646 visualization: dedicated MLExitArbitrator scorecard. Dormant-
        # but-known states (stub/stale/no profit heads) are PAUSED so the
        # expected stub does not permanently degrade fleet health; a revoked
        # or unloadable model needs operator action, so it is DEGRADED.
        if _model_status == "approved":
            _ml_card_status = "HEALTHY"
        elif _model_status in ("validation_revoked", "load_error"):
            _ml_card_status = "DEGRADED"
        else:
            _ml_card_status = "PAUSED"
        ml_exit_score = AgentScoreCard(
            agent_name="MLExitArbitrator",
            status=_ml_card_status,
            headline_metric_name="Model Status",
            headline_metric_value=_model_status or "unknown",
            metrics=dict(_ml_metrics),
            summary=(
                "Dynamic ML exit arbitration (#264/#646): ranks simultaneously "
                "fireable discretionary exits only; critical branches always "
                f"bypass. Model status={_model_status or 'unknown'}, resolved "
                f"policy={_resolved_policy}, invocations={_ml_metrics['ml_arbitration_invocations']}."
            ),
        )

        # #873 visualization: MarketForecastAgent situation card. Shadow
        # collection (unapproved artifact) is PAUSED, never a bare Enabled;
        # load errors need operator action (DEGRADED), mirroring ML exit.
        if not _fc_modes:
            _fc_card_status = "PAUSED"
            _fc_headline = "Not reporting"
        elif _fc_status == "approved":
            _fc_card_status = "HEALTHY"
            _fc_headline = _fc_mode
        elif _fc_status in ("load_error", "validation_revoked"):
            _fc_card_status = "DEGRADED"
            _fc_headline = _fc_mode
        else:
            _fc_card_status = "PAUSED"
            _fc_headline = _fc_mode
        forecast_score = AgentScoreCard(
            agent_name="MarketForecastAgent",
            status=_fc_card_status,
            headline_metric_name="Forecast Mode",
            headline_metric_value=_fc_headline,
            metrics=dict(_fc_metrics),
            summary=(
                "Shadow-first market forecast (#854/#873): telemetry only in "
                "shadow mode; offline experiment failed all promotion gates "
                f"(finding F21). Mode={_fc_mode}, model={_fc_version or 'none'}, "
                f"status={_fc_status or 'unknown'}, scored="
                f"{_fc_metrics['forecast_candidates_scored']}, "
                f"daily({ _fc_daily['date']}) coverage="
                f"{_fc_daily['coverage_pct']}% "
                f"({_fc_daily['with_forecast']}/{_fc_daily['total']} candidates)."
            ),
        )

        # 3. Agent 2: AdaptiveEntryAgent
        entry_agent_score = self._evaluate_entry_agent(
            entry_decisions=entry_decisions,
            trades=trades,
            exec_metrics=exec_metrics,
            actions=actions,
            opportunity_candidates=opportunity_candidates,
        )

        # 4. Agent 3: AdaptivePnLAgent
        # R-Multiple retention, giveback saved, break-even conversion
        r_multiples = []
        giveback_saved_total = 0.0
        breakeven_locks_activated = 0
        breakeven_green_closes = 0
        # Card-parity verification fields (same fetched actions, no new queries):
        # how many R samples back the mean, how many actually gave back peak
        # profit, and the largest single save — so the headline R and the
        # giveback total can be sanity-checked at a glance.
        giveback_events_count = 0
        total_peak_unrealized_pnl = 0.0
        max_single_giveback_saved = 0.0

        for a in actions:
            a_type = a.get("action_type", "")
            outcome = a.get("outcome") or {}
            r = a.get("realized_r") if a.get("realized_r") is not None else outcome.get("realized_r")
            if isinstance(r, (int, float)) and not isinstance(r, bool):
                r_multiples.append(float(r))

            peak_unrealized = (a.get("context") or {}).get("peak_unrealized_pnl", 0.0)
            final_pnl = a.get("final_pnl") if a.get("final_pnl") is not None else outcome.get("final_pnl", 0.0)
            if isinstance(peak_unrealized, (int, float)) and not isinstance(peak_unrealized, bool):
                total_peak_unrealized_pnl += max(0.0, float(peak_unrealized))
                if peak_unrealized > 0 and final_pnl is not None:
                    saved = max(0.0, float(peak_unrealized) - float(final_pnl))
                    giveback_saved_total += saved
                    max_single_giveback_saved = max(max_single_giveback_saved, saved)
                    if saved > 0:
                        giveback_events_count += 1

            if "break_even" in a_type:
                breakeven_locks_activated += 1
                if final_pnl is not None and final_pnl >= 0:
                    breakeven_green_closes += 1

        mean_r = round(sum(r_multiples) / len(r_multiples), 2) if r_multiples else 0.0
        be_conversion = round(breakeven_green_closes / breakeven_locks_activated, 3) if breakeven_locks_activated else None
        positive_r_rate = (
            round(sum(1 for v in r_multiples if v > 0) / len(r_multiples), 3)
            if r_multiples else None
        )

        pnl_agent_score = AgentScoreCard(
            agent_name="AdaptivePnLAgent",
            status="HEALTHY" if mean_r >= 0.0 else "DEGRADED",
            headline_metric_name="Average Realized R",
            headline_metric_value=f"{mean_r}R",
            metrics={
                "realized_r_mean": mean_r,
                "r_sample_count": len(r_multiples),
                "positive_r_count": sum(1 for v in r_multiples if v > 0),
                "positive_r_rate": positive_r_rate,
                "giveback_saved_total": round(giveback_saved_total, 2),
                "giveback_events_count": giveback_events_count,
                "total_peak_unrealized_pnl": round(total_peak_unrealized_pnl, 2),
                "max_single_giveback_saved": round(max_single_giveback_saved, 2),
                "breakeven_conversion_rate": be_conversion,
                "breakeven_locks_count": breakeven_locks_activated,
                "breakeven_green_closes": breakeven_green_closes,
            },
            summary="Manages in-flight risk, locks break-even stops, and guards peak unrealized profits."
        )

        # 5. Agent 4: AdaptiveCoveredCallAgent
        # Net yield captured, opportunity cost delta
        option_premium_harvested = 0.0
        opportunity_cost_delta = 0.0
        assignments_avoided = 0
        assignments_total = 0
        # Card-parity verification fields: the capped-upside total behind the
        # opportunity-cost delta, explicit assigned count, and mean premium
        # per event so the harvested total can be reconciled at a glance.
        equity_upside_capped_total = 0.0
        assigned_count = 0

        for a in actions:
            if "covered_call" in a.get("action_type", "") or "option" in a.get("action_type", ""):
                ctx = a.get("context") or {}
                prem = ctx.get("premium_harvested", 0.0)
                capped_gain = ctx.get("equity_upside_capped", 0.0)
                prem_val = float(prem) if isinstance(prem, (int, float)) and not isinstance(prem, bool) else 0.0
                capped_val = float(capped_gain) if isinstance(capped_gain, (int, float)) and not isinstance(capped_gain, bool) else 0.0
                option_premium_harvested += prem_val
                equity_upside_capped_total += capped_val
                opportunity_cost_delta += (prem_val - capped_val)
                if ctx.get("assigned") is False:
                    assignments_avoided += 1
                elif ctx.get("assigned") is True:
                    assigned_count += 1
                assignments_total += 1

        cc_avoidance_rate = round(assignments_avoided / assignments_total, 3) if assignments_total else 1.0

        cc_agent_score = AgentScoreCard(
            agent_name="AdaptiveCoveredCallAgent",
            status="HEALTHY",
            headline_metric_name="Premium Harvested",
            headline_metric_value=f"${round(option_premium_harvested, 2)}",
            metrics={
                "premium_harvested_total": round(option_premium_harvested, 2),
                "opportunity_cost_delta": round(opportunity_cost_delta, 2),
                "assignment_avoidance_rate": cc_avoidance_rate,
                "covered_call_events_count": assignments_total,
                "assignments_total": assignments_total,
                "assignments_avoided": assignments_avoided,
                "assigned_count": assigned_count,
                "equity_upside_capped_total": round(equity_upside_capped_total, 2),
                "mean_premium_per_event": (
                    round(option_premium_harvested / assignments_total, 2)
                    if assignments_total else None
                ),
            },
            summary="Harvests options premium in neutral regimes and protects downside basis."
        )

        # 6. Agent 5: AdaptiveFeedbackEngine
        # Separate raw P&L sign rate from counterfactual engine effectiveness,
        # and parse canonical applied/reverted ledger entries.
        raw_pnl_sign_rate = self.calculate_raw_pnl_sign_rate(actions, window=20)
        cf_stats = self.calculate_counterfactual_effectiveness(actions, window=20)
        engine_effectiveness = cf_stats["score"]
        rolling_s = engine_effectiveness if engine_effectiveness is not None else raw_pnl_sign_rate

        raw_helped_count = 0
        raw_hurt_count = 0
        for a in actions:
            outcome = a.get("outcome") or {}
            raw_pnl = a.get("final_pnl") if a.get("final_pnl") is not None else outcome.get("final_pnl")
            pnl = 0.0 if raw_pnl is None else float(raw_pnl)
            if pnl > 0:
                raw_helped_count += 1
            elif pnl < 0:
                raw_hurt_count += 1

        helped_count = cf_stats["cf_helped_count"] if cf_stats["cf_count"] > 0 else raw_helped_count
        hurt_count = cf_stats["cf_hurt_count"] if cf_stats["cf_count"] > 0 else raw_hurt_count

        applied_changes_count = 0
        reverted_changes_count = 0
        for c in applied_changes:
            if self._is_rollback_change(c):
                reverted_changes_count += 1
            elif str(c.get("status") or "applied").strip().lower() == "applied":
                applied_changes_count += 1

        circuit_breaker_trips = reverted_changes_count
        operator_feedback = self._build_operator_feedback_list(applied_changes, limit=20)
        audit_provenance = self._extract_provenance_summary(applied_changes, actions)
        cf_provenance = self._cf_provenance_from_stats(cf_stats)
        open_buckets = self._fetch_open_position_buckets(overview_docs=overview_docs)
        governance_raw = self._evaluate_governance_summary(
            actions, applied_changes, open_buckets_by_symbol=open_buckets
        )
        governance_summary = {
            k: v for k, v in governance_raw.items() if k != "blocked_changes"
        }

        feedback_status = "HEALTHY"
        if (
            rolling_s < NEGATIVE_ALPHA_THRESHOLD
            or circuit_breaker_trips > 2
            or governance_raw["unresolved_rate_alert"]
            or governance_raw["cf_coverage_drop_alert"]
        ):
            feedback_status = "DEGRADED"

        feedback_engine_score = AgentScoreCard(
            agent_name="AdaptiveFeedbackEngine",
            status=feedback_status,
            headline_metric_name="Rolling S-Score",
            headline_metric_value=f"{rolling_s:+0.2f}",
            metrics={
                "rolling_score": rolling_s,
                "engine_effectiveness": engine_effectiveness,
                "raw_pnl_sign_rate": raw_pnl_sign_rate,
                "cf_coverage": cf_stats["cf_coverage"],
                "cf_helped_actions_count": cf_stats["cf_helped_count"],
                "cf_hurt_actions_count": cf_stats["cf_hurt_count"],
                "cf_exact_count": cf_stats["cf_exact_count"],
                "cf_model_based_count": cf_stats["cf_model_based_count"],
                "cf_coupled_count": cf_stats["cf_coupled_count"],
                "unattributed_count": cf_stats["unattributed_count"],
                "cf_confidence_avg": cf_stats["cf_confidence_avg"],
                "config_fingerprint": audit_provenance["config_fingerprint"],
                "cf_provenance": cf_provenance,
                "audit_provenance": audit_provenance,
                "governance": governance_summary,
                "raw_pnl_helped_count": raw_helped_count,
                "raw_pnl_hurt_count": raw_hurt_count,
                "helped_actions_count": helped_count,
                "hurt_actions_count": hurt_count,
                "applied_changes_count": applied_changes_count,
                "reverted_changes_count": reverted_changes_count,
                "circuit_breaker_trips": circuit_breaker_trips,
                "operator_feedback_count": len(operator_feedback),
                "latest_operator_feedback": operator_feedback[0] if operator_feedback else None,
            },
            summary="Tunes active thresholds in response to trade outcomes and enforces rollback bounds."
        )

        # 7. Agent 6: LearningEngine
        # Proposal acceptance rate, predicted vs realized Sharpe
        total_candidates = len(learning_cands)
        # `modified` is an accepted-with-edits outcome offered by the review UI;
        # excluding it understated adoption while still counting it as a proposal.
        accepted_candidates = sum(
            1 for c in learning_cands
            if c.get("status") in ("approved", "accepted", "applied", "modified")
        )
        adoption_rate = round(accepted_candidates / total_candidates, 3) if total_candidates else None
        # Card-parity verification fields: full status mix over the same
        # (archived/expired/suppressed-filtered) population used above, so
        # pending/rejected/modified queues are visible, not just adoption.
        candidates_by_status: Dict[str, int] = {}
        for c in learning_cands:
            status_key = str(c.get("status") or "pending_review")
            candidates_by_status[status_key] = candidates_by_status.get(status_key, 0) + 1

        learning_score = AgentScoreCard(
            agent_name="LearningEngine",
            status="HEALTHY",
            headline_metric_name="Candidate Adoption Rate",
            headline_metric_value=f"{round(adoption_rate * 100, 1)}%" if adoption_rate is not None else "N/A",
            metrics={
                "candidates_generated": total_candidates,
                "candidates_accepted": accepted_candidates,
                "adoption_rate": adoption_rate,
                "candidates_by_status": candidates_by_status,
                "pending_review_count": candidates_by_status.get("pending_review", 0),
                "rejected_count": candidates_by_status.get("rejected", 0),
                "modified_count": candidates_by_status.get("modified", 0),
            },
            summary="Generates offline optimization proposals and parameter recommendations."
        )

        # 8. Agent 8: TradeLogAuditor
        # Pass rate over the registered check set (registry v1.1.0 = 25 checks),
        # anomaly severity. (Was hardcoded /14.0 when the registry had 14 checks.)
        total_findings = len(audit_findings)
        critical_anomalies = sum(1 for f in audit_findings if f.get("severity") in ("CRITICAL", "HIGH"))
        auditor_pass_rate = round(max(0.0, 1.0 - (critical_anomalies / float(REGISTERED_AUDITOR_CHECKS))), 2)
        # Card-parity verification fields: severity mix behind the combined
        # critical_findings count (kept name-compatible), so CRITICAL vs HIGH
        # vs lower severities can be verified without opening the audit tab.
        severity_counts: Dict[str, int] = {}
        for f in audit_findings:
            sev_key = str(f.get("severity") or "UNKNOWN").strip().upper() or "UNKNOWN"
            severity_counts[sev_key] = severity_counts.get(sev_key, 0) + 1

        auditor_score = AgentScoreCard(
            agent_name="TradeLogAuditor",
            status="HEALTHY" if critical_anomalies == 0 else "DEGRADED",
            headline_metric_name=f"{REGISTERED_AUDITOR_CHECKS}-Check Pass Rate",
            headline_metric_value=f"{round(auditor_pass_rate * 100, 1)}%",
            metrics={
                "pass_rate": auditor_pass_rate,
                "registered_checks": REGISTERED_AUDITOR_CHECKS,
                "total_findings": total_findings,
                "critical_findings": critical_anomalies,
                "severity_counts": severity_counts,
                "critical_severity_count": severity_counts.get("CRITICAL", 0),
                "high_severity_count": severity_counts.get("HIGH", 0),
                "non_critical_findings": max(0, total_findings - critical_anomalies),
            },
            summary=f"Reconciles broker fills with internal logs across {REGISTERED_AUDITOR_CHECKS} registered deterministic checks."
        )

        # Alerts count
        alerts = self.get_alerts()["alerts"]

        # Fleet overall health
        agent_statuses = [
            orchestrator_score.status, ml_exit_score.status, entry_agent_score.status,
            pnl_agent_score.status, cc_agent_score.status, feedback_engine_score.status,
            learning_score.status, auditor_score.status, forecast_score.status
        ]
        if any(s == "DEGRADED" for s in agent_statuses) or sla_adaptive.sla_breaches > 0:
            fleet_health = "DEGRADED"
        else:
            fleet_health = "HEALTHY"

        _agent_scores = {
            "AgentOrchestrator": orchestrator_score.model_dump(),
            "MLExitArbitrator": ml_exit_score.model_dump(),
            "MarketForecastAgent": forecast_score.model_dump(),
            "AdaptiveEntryAgent": entry_agent_score.model_dump(),
            "AdaptivePnLAgent": pnl_agent_score.model_dump(),
            "AdaptiveCoveredCallAgent": cc_agent_score.model_dump(),
            "AdaptiveFeedbackEngine": feedback_engine_score.model_dump(),
            "LearningEngine": learning_score.model_dump(),
            "TradeLogAuditor": auditor_score.model_dump(),
        }
        result = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "active_bots": active_symbols(),
            "agent_count": len(_agent_scores),
            "fleet_health": fleet_health,
            "aggregate_alpha": {
                "rolling_effectiveness": rolling_s,
                "engine_effectiveness": engine_effectiveness,
                "raw_pnl_sign_rate": raw_pnl_sign_rate,
                "cf_coverage": cf_stats["cf_coverage"],
                "cf_provenance": cf_provenance,
                "net_giveback_saved": round(giveback_saved_total, 2),
                "premium_harvested": round(option_premium_harvested, 2),
                "mean_r_multiple": mean_r,
                "total_actions_evaluated": len(actions),
                "helped_actions": helped_count,
                "hurt_actions": hurt_count,
                "raw_pnl_helped_actions": raw_helped_count,
                "raw_pnl_hurt_actions": raw_hurt_count,
            },
            "agent_scores": _agent_scores,
            "sla_metrics": {
                "cascade_phase_adaptive": sla_adaptive.model_dump(),
                "cascade_phase_marks": sla_marks.model_dump(),
                "cascade_phase_orders": sla_orders.model_dump(),
                "proximity_throttle_bypass_rate": round(throttle_bypasses / total_ticks, 3) if total_ticks else 0.0,
            },
            "active_alerts_count": len(alerts),
            "operator_feedback": operator_feedback,
        }

        self._set_in_cache(_summary_cache_key, result)
        return result

    def get_bot_efficiency(self, symbol: str) -> Dict[str, Any]:
        """
        Returns granular efficiency scorecard and parameter states for a specific symbol.
        """
        sym = symbol.upper()
        cache_key = f"bot_{sym}"
        cached = self._get_from_cache(cache_key)
        if cached is not None:
            return cached

        actions = self._fetch_collection_docs("adaptive_action_log", limit=500, order_by_field="created_at")
        bot_actions = [a for a in actions if a.get("symbol", "").upper() == sym]

        # Calculate symbol-specific effectiveness (separating CF engine score vs raw sign rate)
        raw_pnl_sign_rate = self.calculate_raw_pnl_sign_rate(bot_actions, window=10)
        cf_stats = self.calculate_counterfactual_effectiveness(bot_actions, window=10)
        engine_effectiveness = cf_stats["score"]
        rolling_s = engine_effectiveness if engine_effectiveness is not None else raw_pnl_sign_rate

        # Applied changes & parameter drift (newest-first by applied_at, reading `field`)
        applied = self._fetch_collection_docs("applied_changes", limit=200, order_by_field="applied_at")
        bot_changes = [c for c in applied if c.get("symbol", "").upper() == sym]

        param_states = {}
        for param, (c_min, c_max) in HARD_SAFETY_CLAMPS.items():
            matching_changes = [
                c for c in bot_changes
                if self._extract_field_param(c)[0] == param
                and str(c.get("status") or "applied").strip().lower() in ("applied", "reverted")
                and isinstance(c.get("new_value"), (int, float))
                and not isinstance(c.get("new_value"), bool)
            ]
            # Prefer scalar (non-regime-fork) entries when present, otherwise newest entry.
            scalar_matches = [c for c in matching_changes if self._extract_field_param(c)[1] is None]
            effective_matches = scalar_matches or matching_changes
            curr_val = (c_min + c_max) / 2.0
            baseline_val = curr_val
            if effective_matches:
                # Data is newest-first: [0] is the latest state, [-1] is the oldest baseline.
                latest = effective_matches[0]
                earliest = effective_matches[-1]
                curr_val = float(latest["new_value"])
                raw_base = earliest.get("baseline_value", earliest.get("old_value", curr_val))
                baseline_val = float(raw_base) if raw_base is not None else curr_val

            drift_pct = round(((curr_val - baseline_val) / baseline_val * 100.0) if baseline_val else 0.0, 1)
            is_pinned = (curr_val <= c_min or curr_val >= c_max)

            param_states[param] = ParameterState(
                parameter_name=param,
                current_value=curr_val,
                baseline_value=baseline_val,
                min_clamp=c_min,
                max_clamp=c_max,
                drift_pct=drift_pct,
                is_pinned=is_pinned
            ).model_dump()

        bot_operator_feedback = self._build_operator_feedback_list(bot_changes, limit=20)
        bot_provenance = self._extract_provenance_summary(bot_changes, bot_actions)
        bot_cf_provenance = self._cf_provenance_from_stats(cf_stats)
        open_buckets = self._fetch_open_position_buckets()
        bot_governance_raw = self._evaluate_governance_summary(
            bot_actions, bot_changes, open_buckets_by_symbol=open_buckets
        )
        bot_governance = {
            k: v for k, v in bot_governance_raw.items() if k != "blocked_changes"
        }

        result = {
            "symbol": sym,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "status": (
                "DEGRADED"
                if (
                    rolling_s < NEGATIVE_ALPHA_THRESHOLD
                    or bot_governance_raw["unresolved_rate_alert"]
                    or bot_governance_raw["cf_coverage_drop_alert"]
                )
                else "HEALTHY"
            ),
            "rolling_score": rolling_s,
            "engine_effectiveness": engine_effectiveness,
            "raw_pnl_sign_rate": raw_pnl_sign_rate,
            "cf_coverage": cf_stats["cf_coverage"],
            "cf_provenance": bot_cf_provenance,
            "provenance": bot_provenance,
            "governance": bot_governance,
            "actions_count": len(bot_actions),
            "recent_actions": bot_actions[:50],
            "parameter_states": param_states,
            "operator_feedback": bot_operator_feedback,
        }

        self._set_in_cache(cache_key, result)
        return result

    def get_history(self, agent: str = "all", window_days: int = 7) -> Dict[str, Any]:
        """
        Returns time-series telemetry for rendering rolling effectiveness
        and latency charts.
        """
        cache_key = f"hist_{agent}_{window_days}"
        cached = self._get_from_cache(cache_key)
        if cached is not None:
            return cached

        # Fetch actions, execution metrics, and pre-aggregated daily rollups
        actions = self._fetch_collection_docs("adaptive_action_log", limit=500, order_by_field="created_at")
        exec_metrics = self._fetch_collection_docs("execution_metrics", limit=500, order_by_field="timestamp")
        rollups = self._fetch_collection_docs("agent_efficiency_rollups", limit=window_days + 5, order_by_field="date")
        rollups_by_date = {r.get("date"): r for r in rollups if r.get("date")}

        now = datetime.now(timezone.utc)
        start_date = now - timedelta(days=window_days)

        # Bucket by day
        buckets: Dict[str, Dict[str, Any]] = {}
        for d in range(window_days + 1):
            day_str = (start_date + timedelta(days=d)).strftime("%Y-%m-%d")
            buckets[day_str] = {
                "date": day_str,
                "rolling_score": 0.0,
                "p99_latency_ms": 0.0,
                "actions_count": 0,
                "giveback_saved": 0.0,
                "raw_actions": [],
                "raw_latencies": [],
            }

        # Populate actions
        for a in actions:
            ts_str = a.get("created_at") or a.get("timestamp") or ""
            day = ts_str[:10]
            if day in buckets:
                buckets[day]["raw_actions"].append(a)
                outcome = a.get("outcome") or {}
                peak = a.get("context", {}).get("peak_unrealized_pnl", 0.0)
                final_pnl = a.get("final_pnl") if a.get("final_pnl") is not None else outcome.get("final_pnl", 0.0)
                if peak > 0 and final_pnl is not None:
                    buckets[day]["giveback_saved"] += max(0.0, float(peak) - float(final_pnl))

        # Populate latencies
        for em in exec_metrics:
            ts_str = em.get("timestamp") or em.get("ts") or ""
            day = ts_str[:10]
            if day in buckets:
                ns_a = em.get("cascade_phase_adaptive_ns")
                if ns_a is not None and isinstance(ns_a, (int, float)):
                    buckets[day]["raw_latencies"].append(ns_a / 1e6)

        series = []
        for day in sorted(buckets.keys()):
            b = buckets[day]
            if b["raw_actions"]:
                b["actions_count"] = len(b["raw_actions"])
                b["rolling_score"] = self.calculate_effectiveness_score(b["raw_actions"])
            elif day in rollups_by_date:
                r = rollups_by_date[day]
                b["actions_count"] = r.get("actions_count", 0)
                b["rolling_score"] = r.get("rolling_score", 0.0)
                b["giveback_saved"] = r.get("net_giveback_saved", 0.0)

            if b["raw_latencies"]:
                sorted_lats = sorted(b["raw_latencies"])
                idx = int(math.ceil(0.99 * len(sorted_lats))) - 1
                b["p99_latency_ms"] = round(sorted_lats[max(0, min(idx, len(sorted_lats) - 1))], 2)
            elif day in rollups_by_date:
                b["p99_latency_ms"] = rollups_by_date[day].get("p99_latency_ms", 0.0)

            series.append({
                "date": b["date"],
                "rolling_score": b["rolling_score"],
                "p99_latency_ms": b["p99_latency_ms"],
                "actions_count": b["actions_count"],
                "giveback_saved": round(b["giveback_saved"], 2),
            })

        result = {
            "agent": agent,
            "window_days": window_days,
            "series": series
        }

        self._set_in_cache(cache_key, result)
        return result

    def get_alerts(self) -> Dict[str, Any]:
        """
        Returns active alerts for SLA violations, sustained negative alpha,
        circuit breaker rollbacks, and parameter pinning.
        """
        cached = self._get_from_cache("alerts")
        if cached is not None:
            return cached

        alerts: List[Dict[str, Any]] = []

        # 1. Check Latency SLAs
        exec_metrics = self._fetch_collection_docs("execution_metrics", limit=200, order_by_field="timestamp")
        adaptive_ms = []
        for em in exec_metrics:
            ns = em.get("cascade_phase_adaptive_ns")
            if ns is not None and isinstance(ns, (int, float)):
                adaptive_ms.append(ns / 1e6)

        stats = self.calculate_latency_percentiles(adaptive_ms)
        if stats.p99_ms > SLA_P99_THRESHOLD_MS:
            alerts.append(EfficiencyAlert(
                alert_id=f"sla_p99_{int(datetime.now(timezone.utc).timestamp())}",
                severity="HIGH",
                agent="AdaptivePnLAgent",
                message=f"Cascade adaptive phase p99 latency {stats.p99_ms}ms exceeds 500ms SLA threshold.",
                metric="p99_latency_ms",
                value=stats.p99_ms,
                threshold=SLA_P99_THRESHOLD_MS,
                timestamp=datetime.now(timezone.utc).isoformat()
            ).model_dump())

        if stats.max_ms > SLA_MAX_THRESHOLD_MS:
            alerts.append(EfficiencyAlert(
                alert_id=f"sla_max_{int(datetime.now(timezone.utc).timestamp())}",
                severity="CRITICAL",
                agent="AdaptivePnLAgent",
                message=f"Cascade adaptive phase max latency {stats.max_ms}ms exceeds 2000ms max threshold.",
                metric="max_latency_ms",
                value=stats.max_ms,
                threshold=SLA_MAX_THRESHOLD_MS,
                timestamp=datetime.now(timezone.utc).isoformat()
            ).model_dump())

        # 2. Check Sustained Negative Alpha (S-score < -0.20)
        actions = self._fetch_collection_docs("adaptive_action_log", limit=200, order_by_field="created_at")
        s_score = self.calculate_effectiveness_score(actions, window=20)
        if s_score < NEGATIVE_ALPHA_THRESHOLD:
            alerts.append(EfficiencyAlert(
                alert_id=f"alpha_neg_{int(datetime.now(timezone.utc).timestamp())}",
                severity="CRITICAL",
                agent="AdaptiveFeedbackEngine",
                message=f"Agent rolling effectiveness score {s_score:+.2f} is in hurting territory (below {NEGATIVE_ALPHA_THRESHOLD:+.2f}).",
                metric="rolling_score",
                value=s_score,
                threshold=NEGATIVE_ALPHA_THRESHOLD,
                timestamp=datetime.now(timezone.utc).isoformat()
            ).model_dump())

        # 3. Check Circuit Breaker / PF Pullback Rollbacks
        applied = self._fetch_collection_docs("applied_changes", limit=50, order_by_field="applied_at")
        for c in applied:
            if self._is_rollback_change(c):
                param_name, regime_key = self._extract_field_param(c)
                field_label = f"{param_name}[{regime_key}]" if (param_name and regime_key) else (param_name or c.get("field") or "unknown")
                pf_ev = self._extract_pf_evidence(c)
                measured_pf = pf_ev["measured_pf"]
                floor_pf = pf_ev["floor_pf"]
                baseline_pf = pf_ev["baseline_pf"]
                if measured_pf is not None and floor_pf is not None:
                    pf_note = (
                        f" (measured_pf={measured_pf:.2f} < floor_pf={floor_pf:.2f}, "
                        f"baseline_pf={baseline_pf:.2f})"
                        if baseline_pf is not None
                        else f" (measured_pf={measured_pf:.2f} < floor_pf={floor_pf:.2f})"
                    )
                else:
                    pf_note = ""
                alert_val = pf_ev["delta_pf"] if pf_ev["delta_pf"] is not None else CIRCUIT_BREAKER_PF_DELTA
                alert_thresh = floor_pf if floor_pf is not None else CIRCUIT_BREAKER_PF_DELTA
                alerts.append(EfficiencyAlert(
                    alert_id=f"cb_{c.get('doc_id', 'trip')}",
                    severity="CRITICAL",
                    agent="AdaptiveFeedbackEngine",
                    symbol=c.get("symbol"),
                    message=f"Rollback triggered on {c.get('symbol')}: {field_label}{pf_note}.",
                    metric="circuit_breaker_trip",
                    value=alert_val,
                    threshold=alert_thresh,
                    timestamp=c.get("applied_at") or c.get("checkpoint") or c.get("timestamp") or datetime.now(timezone.utc).isoformat(),
                ).model_dump())

        # 4. Governance Health Alerts (bots#582 Item 9): unresolved-action rate,
        # CF coverage drops, and blocked learned threshold writes.
        open_buckets = self._fetch_open_position_buckets()
        gov = self._evaluate_governance_summary(
            actions, applied, open_buckets_by_symbol=open_buckets
        )
        now_iso = datetime.now(timezone.utc).isoformat()
        if gov["unresolved_rate_alert"]:
            rate = gov["unresolved_action_rate"]
            alerts.append(EfficiencyAlert(
                alert_id=f"gov_unresolved_{int(datetime.now(timezone.utc).timestamp())}",
                severity="CRITICAL" if rate >= 0.50 else "WARNING",
                agent="AdaptiveFeedbackEngine",
                message=(
                    f"Unresolved adaptive action rate {rate:.1%} exceeds "
                    f"{GOVERNANCE_UNRESOLVED_RATE_THRESHOLD:.1%} ({gov['unresolved_actions']}/{gov['total_actions']} unresolved)."
                ),
                metric="unresolved_action_rate",
                value=rate,
                threshold=GOVERNANCE_UNRESOLVED_RATE_THRESHOLD,
                timestamp=now_iso,
            ).model_dump())

        if gov["cf_coverage_drop_alert"]:
            cov = gov["cf_coverage"]
            prior_cov = gov["prior_cf_coverage"]
            drop_note = f", prior={prior_cov:.1%}" if prior_cov is not None else ""
            alerts.append(EfficiencyAlert(
                alert_id=f"gov_cf_drop_{int(datetime.now(timezone.utc).timestamp())}",
                severity="CRITICAL" if cov == 0.0 or gov["cf_coverage_drop"] >= 0.40 else "WARNING",
                agent="AdaptiveFeedbackEngine",
                message=(
                    f"Counterfactual coverage dropped to {cov:.1%} "
                    f"(floor={GOVERNANCE_CF_COVERAGE_MIN:.1%}{drop_note})."
                ),
                metric="cf_coverage_drop",
                value=cov,
                threshold=GOVERNANCE_CF_COVERAGE_MIN,
                timestamp=now_iso,
            ).model_dump())

        for bc in gov["blocked_changes"]:
            param_name, _ = self._extract_field_param(bc)
            alerts.append(EfficiencyAlert(
                alert_id=f"gov_blocked_{bc.get('doc_id', 'gate')}",
                severity="WARNING",
                agent="AdaptiveFeedbackEngine",
                symbol=bc.get("symbol"),
                message=f"Learned write blocked on {bc.get('symbol')}: {param_name or bc.get('field')} ({bc.get('reason') or 'gate_rejected'}).",
                metric="governance_write_blocked",
                value=1.0,
                threshold=0.0,
                timestamp=bc.get("applied_at") or now_iso,
            ).model_dump())

        result = {"alerts": alerts}
        self._set_in_cache("alerts", result)
        return result

    def generate_daily_rollup(self, date_str: Optional[str] = None) -> Dict[str, Any]:
        """
        Generates and persists a consolidated daily efficiency rollup document
        in Firestore collection 'agent_efficiency_rollups' keyed by 'YYYY-MM-DD'.
        """
        target_date = date_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        summary = self.get_summary()
        alerts = self.get_alerts().get("alerts", [])
        alpha = summary.get("aggregate_alpha", {})
        sla = summary.get("sla_metrics", {})
        adaptive_sla = sla.get("cascade_phase_adaptive", {})

        rollup = {
            "date": target_date,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "fleet_health": summary.get("fleet_health", "HEALTHY"),
            "rolling_score": alpha.get("rolling_effectiveness", 0.0),
            "net_giveback_saved": alpha.get("net_giveback_saved", 0.0),
            "premium_harvested": alpha.get("premium_harvested", 0.0),
            "mean_r_multiple": alpha.get("mean_r_multiple", 0.0),
            "actions_count": alpha.get("total_actions_evaluated", 0),
            "p99_latency_ms": adaptive_sla.get("p99_ms", 0.0),
            "active_alerts_count": len(alerts),
            "agent_scores": {
                agent: data.get("headline_metric_value")
                for agent, data in summary.get("agent_scores", {}).items()
            },
        }

        try:
            db = self._get_db()
            coll = db.collection("agent_efficiency_rollups")
            coll.document(target_date).set(rollup)
        except Exception as e:
            logger.warning(f"Could not persist daily rollup for {target_date}: {e}")

        return rollup

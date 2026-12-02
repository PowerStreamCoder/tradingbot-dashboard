"""
In-Flight Thesis Sentinel & Downstream Adaptive Gateway (Phase 6).

Implements Section 8 of the QUIVERQUANT_STOCKPICKER_ENHANCEMENT_DESIGN.md:
- Pre-market position health audit for all active bot symbols (08:30 AM ET).
- Signal half-life monitoring and mid-trade thesis degradation detection (ΔS = S_today - S_entry).
- Multi-tier response gateway:
    Tier 1 (Mild Decay, ΔS in [-10, -25]): TIGHTEN_STOPS (ATR trailing floor 2.5x -> 1.2x)
    Tier 2 (Severe Drop, S < 50 or ΔS <= -30): THESIS_INVALIDATION_EXIT
    Tier 3 (Acute Shock, 8-K / regulatory crisis): EMERGENCY_EXIT
- Track 2 Covered Call Downstream Protection:
    Volatility Spike: ATR/Price > 3.5% -> VOLATILITY_LOCKOUT (no new short calls)
    Earnings Collision: Earnings <= 10 days -> EARLY_CALL_HARVEST (buy back short call)
- Publishes telemetry directly to Firestore:
    `bots/bot_{client_id}` and updates `stock_picks/current`
"""

import json
import logging
import math
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)
UTC = timezone.utc

# Feature Toggle: In-Flight Thesis Sentinel & Downstream Adaptive Gateway (Phase 6)
# Switched off by default per operator preference. Can be enabled via env var SENTINEL_ENABLED=true
# or at runtime via set_sentinel_enabled(True) / POST /api/stock-picks/sentinel/toggle.
_SENTINEL_ENABLED = os.environ.get("SENTINEL_ENABLED", "false").lower() in ("true", "1", "yes")

# Thesis-decay thresholds (design doc Section 8). Single source of truth so the
# code, the module docstring, and the emitted flag text cannot drift apart again.
# (Previously the flag text said 50.0 while the comparison used 45.0.)
SENTINEL_INVALIDATION_SCORE = 50.0    # S_today < 50   -> THESIS_INVALIDATION_EXIT
SENTINEL_MILD_DECAY_SCORE = 60.0      # S_today < 60   -> TIGHTEN_STOPS
SENTINEL_INVALIDATION_DELTA = -30.0   # ΔS <= -30      -> THESIS_INVALIDATION_EXIT
SENTINEL_MILD_DECAY_DELTA_LOW = -25.0  # ΔS within [-25, -10] -> TIGHTEN_STOPS
SENTINEL_MILD_DECAY_DELTA_HIGH = -10.0
SENTINEL_STOP_TIGHTENING_FACTOR = 0.5  # 50% tighter ATR floor on mild decay


def _is_valid_sentinel_score(value: Any) -> bool:
    """Guard the baseline-50 / 0–100 invariant from core.compute_fundamental_score.

    The tier thresholds (50/60) are only meaningful on that scale. A malformed,
    NaN/Inf, or out-of-range score must never produce an action instruction.
    """
    try:
        score = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(score) and 0.0 <= score <= 100.0


def _expected_source_gate(symbol: str, score_data: Any, label: str) -> Tuple[bool, str, List[str], List[str]]:
    """Fail closed unless every *expected* source contributed real data.

    Returns ``(full, data_quality, missing_sources, structural_exclusions)``.

    A numeric score alone is not evidence of thesis decay: both scorers return
    a valid-looking baseline when feeds are down. ETFs are the one structural
    exception — they file no quarterly reports, so `SEC EDGAR` is inapplicable
    rather than missing. It is excluded for those symbols only; any other
    absent source, a synthetic-options fallback, or an explicit DEGRADED label
    fails the gate and produces no action instruction.
    """
    from stockpicker.income_screener import KNOWN_ETFS

    if not isinstance(score_data, dict):
        return False, "UNAVAILABLE", [f"{label} payload missing"], []

    missing = [str(m) for m in (score_data.get("missing_sources") or [])]
    quality = str(score_data.get("data_quality") or "").upper()
    excluded: List[str] = []
    if str(symbol).upper() in KNOWN_ETFS:
        excluded = [m for m in missing if "SEC EDGAR" in m]
        missing = [m for m in missing if "SEC EDGAR" not in m]

    full = (
        (quality == "FULL" or (quality == "PARTIAL" and bool(excluded)))
        and not missing
        and not bool(score_data.get("used_synthetic_options", False))
    )
    return full, quality or "UNKNOWN", missing, excluded


def is_sentinel_enabled() -> bool:
    """Check if the In-Flight Thesis Sentinel feature is currently enabled."""
    return _SENTINEL_ENABLED


def set_sentinel_enabled(enabled: bool) -> None:
    """Enable or disable the In-Flight Thesis Sentinel feature at runtime."""
    global _SENTINEL_ENABLED
    _SENTINEL_ENABLED = bool(enabled)
    logger.info(f"[SENTINEL] Feature state set to: {'ENABLED' if _SENTINEL_ENABLED else 'DISABLED'}")


def audit_in_flight_positions(db=None, force: bool = False) -> Dict[str, Any]:
    """
    Audit active trading bot positions for mid-trade thesis deterioration.

    Compares the current quantitative score (S_today) against the score at entry
    (S_entry) and generates action instructions for downstream trading bots.

    Args:
        db: Firestore client (optional, initialized if None)
        force: If True, execute audit regardless of feature flag state.

    Returns:
        Summary dict containing audited positions, action counts, and telemetry.
    """
    now_dt = datetime.now(UTC)
    now_iso = now_dt.isoformat()

    if not is_sentinel_enabled() and not force:
        logger.info("[SENTINEL] In-Flight Thesis Sentinel is currently DISABLED. Skipping audit.")
        return {
            "status": "disabled",
            "enabled": False,
            "message": "In-Flight Thesis Sentinel & Downstream Adaptive Gateway is currently switched off.",
            "audited_at": now_iso,
            "positions_checked": 0,
            "actions_summary": {
                "HOLD": 0,
                "TIGHTEN_STOPS": 0,
                "THESIS_INVALIDATION_EXIT": 0,
                "VOLATILITY_LOCKOUT": 0,
                "EARLY_CALL_HARVEST": 0,
                "EMERGENCY_EXIT": 0,
            },
            "results": [],
            "degraded": [],
            "unmapped": [],
            "suppressed_advisories": [],
        }

    summary = {
        "status": "success",
        "enabled": True,
        "audited_at": now_iso,
        "positions_checked": 0,
        "actions_summary": {
            "HOLD": 0,
            "TIGHTEN_STOPS": 0,
            "THESIS_INVALIDATION_EXIT": 0,
            "VOLATILITY_LOCKOUT": 0,
            "EARLY_CALL_HARVEST": 0,
            "EMERGENCY_EXIT": 0,
        },
        "results": [],
        "degraded": [],
        "unmapped": [],
        "suppressed_advisories": [],
    }

    # 1. Hydrate active bot positions
    active_positions = _hydrate_active_positions(db)
    if not active_positions:
        logger.info("[SENTINEL] No active bot positions to audit.")
        return summary

    from stockpicker.core import compute_fundamental_score
    from stockpicker.income_screener import evaluate_covered_call_candidate

    for pos in active_positions:
        symbol = pos.get("symbol", "").upper().strip()
        client_id = pos.get("client_id")
        if client_id is None:
            # No bots/bot_{client_id} document can be written for this symbol,
            # so it is visible in stock_picks/current but cannot drive a bot.
            summary["unmapped"].append({
                "symbol": symbol,
                "reason": "no client_id - no bot document for telemetry consumption",
            })
            logger.warning(
                f"[SENTINEL] {symbol} has no bot client_id; telemetry will be "
                "mirrored but cannot drive a bot action."
            )
        # Open-position state gates Tier-2 advisories only. Tier-1 posture is a
        # legitimate pre-market instruction for the coming session even when the
        # bot is flat (bots open positions after the 09:30 ET open).
        has_open_position = bool(pos.get("has_open_position", False))
        bot_id = pos.get("bot_id") or f"{symbol.lower()}_sma"
        # Canonical mode vocabulary is INCOME / TOTAL_RETURN (agent_orchestration_spec
        # §1). "GROWTH" was a third, non-authoritative term and made Track-2
        # protections unreachable for config bots; it must never be reintroduced.
        strategy_track = (pos.get("strategy_track") or "TOTAL_RETURN").upper()
        entry_score = pos.get("entry_score")
        if entry_score is None:
            entry_score = pos.get("initial_score")

        if not symbol:
            continue

        # ΔS requires a genuine entry score. There is no legitimate default, so
        # instead of scoring against a fabricated baseline (the old 75.0) we
        # skip the position and surface it for the operator.
        if entry_score is None:
            _publish_fresh_score_snapshot(db, client_id, symbol, now_iso)
            reason = "no initial_score on record - ΔS baseline unknown"
            if pos.get("entry_score_quality_rejected"):
                reason = "captured initial_score has no FULL-quality proof - ΔS baseline rejected"
            summary["degraded"].append({
                "symbol": symbol,
                "reason": reason,
            })
            logger.warning(f"[SENTINEL] Skipping {symbol}: entry score unknown; cannot compute ΔS")
            continue
        try:
            entry_score = float(entry_score)
        except (TypeError, ValueError):
            _publish_fresh_score_snapshot(db, client_id, symbol, now_iso)
            summary["degraded"].append({
                "symbol": symbol,
                "reason": f"entry_score {entry_score!r} is not numeric - ΔS baseline unknown",
            })
            logger.warning(f"[SENTINEL] Skipping {symbol}: unparseable entry score")
            continue
        if not _is_valid_sentinel_score(entry_score):
            _publish_fresh_score_snapshot(db, client_id, symbol, now_iso)
            summary["degraded"].append({
                "symbol": symbol,
                "reason": f"entry_score {entry_score!r} outside baseline-50 0-100 invariant",
            })
            logger.warning(f"[SENTINEL] Skipping {symbol}: entry score violates score invariant")
            continue

        flags: List[str] = []
        action = "HOLD"
        thesis_state = "HEALTHY"
        recommended_stop_tightening = 1.0

        # 2. Score symbol today (S_today). An outage is an outage, not a HOLD
        # signal: fabricating "no change" would hide a scorer failure behind a
        # plausible posture instruction. Degrade the audit instead.
        try:
            fund_data = compute_fundamental_score(symbol)
            today_score = float(fund_data.get("score"))
        except Exception as e:
            logger.warning(f"[SENTINEL] Fresh score unavailable for {symbol}: {e}")
            summary["degraded"].append({
                "symbol": symbol,
                "reason": "fresh score unavailable from dashboard scorer",
                "track": "fundamental",
                "data_quality": "UNAVAILABLE",
                "missing_sources": ["dashboard scorer call failed"],
                "excluded_structural_sources": [],
            })
            continue
        if not _is_valid_sentinel_score(today_score):
            summary["degraded"].append({
                "symbol": symbol,
                "reason": f"fresh score {today_score!r} outside baseline-50 0-100 invariant",
            })
            logger.warning(f"[SENTINEL] Skipping {symbol}: fresh score violates score invariant")
            continue

        # A baseline-looking number produced by missing feeds is not a thesis
        # signal. Require every expected source before scoring ΔS or publishing
        # a snapshot the bot could freeze as an entry baseline.
        fund_full, fund_quality, fund_missing, fund_excluded = _expected_source_gate(
            symbol, fund_data, "fundamental score")
        if not fund_full:
            summary["degraded"].append({
                "symbol": symbol,
                "reason": (
                    "fundamental score is not FULL quality for the expected "
                    "sources - no sentinel action"
                ),
                "track": "fundamental",
                "data_quality": fund_quality,
                "missing_sources": fund_missing,
                "excluded_structural_sources": fund_excluded,
                "score": today_score,
            })
            logger.warning(
                f"[SENTINEL] Skipping {symbol}: fundamental quality {fund_quality}, "
                f"missing {fund_missing}; no action taken"
            )
            continue

        # Refresh the entry-baseline source on every audit. The bot only freezes
        # it at the moment a new position opens.
        _persist_score_snapshot(
            db, client_id, symbol, today_score, now_iso,
            fund_quality, fund_missing, fund_excluded)

        delta_s = round(today_score - entry_score, 2)

        # 3. Track 1 & General Equity Evaluation: Thesis Decay Tiers
        if today_score < SENTINEL_INVALIDATION_SCORE or delta_s <= SENTINEL_INVALIDATION_DELTA:
            thesis_state = "INVALIDATED"
            action = "THESIS_INVALIDATION_EXIT"
            flags.append(
                f"Score collapsed by {delta_s} pts to {today_score:.1f} "
                f"(below invalidation threshold {SENTINEL_INVALIDATION_SCORE:.0f})")
        elif (SENTINEL_MILD_DECAY_DELTA_LOW <= delta_s <= SENTINEL_MILD_DECAY_DELTA_HIGH
              or today_score < SENTINEL_MILD_DECAY_SCORE):
            thesis_state = "MILD_DECAY"
            action = "TIGHTEN_STOPS"
            recommended_stop_tightening = SENTINEL_STOP_TIGHTENING_FACTOR
            flags.append(f"Mild fundamental momentum decay: ΔS={delta_s:+.1f} pts")
        else:
            thesis_state = "HEALTHY"
            action = "HOLD"

        # 4. Track 2: Covered Call Volatility & Earnings Collisions. The same
        # quality rule applies here: synthetic option chains, missing earnings
        # sources or a stale/past earnings date must not create an advisory.
        if strategy_track == "INCOME":
            try:
                inc_data = evaluate_covered_call_candidate(symbol)
                inc_full, inc_quality, inc_missing, inc_excluded = _expected_source_gate(
                    symbol, inc_data, "income screener")
                if not inc_full:
                    summary["degraded"].append({
                        "symbol": symbol,
                        "reason": (
                            "income screener is not FULL quality for the "
                            "expected sources - no sentinel action"
                        ),
                        "track": "income",
                        "data_quality": inc_quality,
                        "missing_sources": inc_missing,
                        "excluded_structural_sources": inc_excluded,
                    })
                    logger.warning(
                        f"[SENTINEL] Skipping {symbol}: income quality {inc_quality}, "
                        f"missing {inc_missing}; no action taken"
                    )
                    continue

                days_to_earnings = inc_data.get("days_to_earnings")
                # A cached date that has already passed is not an impending
                # collision. Only a future date inside the 10-day window counts.
                if (isinstance(days_to_earnings, (int, float))
                        and not isinstance(days_to_earnings, bool)
                        and 0 <= days_to_earnings <= 10):
                    thesis_state = "EARNINGS_HAZARD"
                    action = "EARLY_CALL_HARVEST"
                    flags.append(f"Impending earnings release in {days_to_earnings} days (<=10d collision window)")

                # The income screener reports ATR under "est_atr_pct" in
                # percent units (e.g. 4.2 == 4.2%). Do not default a missing
                # field to 0.0: under a FULL-quality gate it must be present.
                atr_pct = inc_data.get("est_atr_pct")
                if atr_pct is not None:
                    try:
                        atr_pct = float(atr_pct)
                    except (TypeError, ValueError):
                        atr_pct = None
                    if atr_pct is not None and atr_pct > 3.5:
                        thesis_state = "VOLATILITY_EXPANSION"
                        if action == "HOLD":
                            action = "VOLATILITY_LOCKOUT"
                        flags.append(f"Daily ATR expanded to {atr_pct:.1f}% (exceeds 3.5% income ceiling)")
            except Exception as e:
                logger.warning(f"[SENTINEL] Options suitability check failed for {symbol}: {e}")
                continue

        summary["positions_checked"] += 1

        # Tier-2 actions tell the operator to exit/harvest an existing holding.
        # With no open position (the normal 08:30 ET pre-market state) there is
        # nothing to act on, so do not deliver them to the bot. The finding is
        # still counted, mirrored into stock_picks/current and surfaced in the
        # summary. Tier-1 posture instructions are still delivered: they apply
        # to the position the bot opens later in the session.
        suppressed_advisory = None
        if (action in ("THESIS_INVALIDATION_EXIT", "EARLY_CALL_HARVEST")
                and not has_open_position):
            suppressed_advisory = action
            summary["suppressed_advisories"].append({
                "symbol": symbol,
                "action": action,
                "reason": "no open position in bot_overview/current at audit time",
            })
            flags.append("Advisory suppressed: no open position detected")
            logger.info(
                f"[SENTINEL] Suppressed {action} advisory for {symbol}: bot is flat"
            )

        # Update summary counters
        summary["actions_summary"][action] = summary["actions_summary"].get(action, 0) + 1

        telemetry = {
            "last_evaluated": now_iso,
            "entry_score": entry_score,
            "current_score": today_score,
            "score_delta": delta_s,
            "thesis_state": thesis_state,
            "invalidation_flags": flags,
            "action_instruction": action,
            "recommended_stop_tightening": recommended_stop_tightening,
            "has_open_position": has_open_position,
            "suppressed_advisory": suppressed_advisory,
            "score_data_quality": fund_quality,
            "score_quality_full": True,
            "score_missing_sources": list(fund_missing),
        }

        pos_result = {
            "symbol": symbol,
            "client_id": client_id,
            "bot_id": bot_id,
            "strategy_track": strategy_track,
            "thesis_telemetry": telemetry,
        }
        summary["results"].append(pos_result)

        # 5a. Persist per-bot telemetry (independent documents - no race).
        # Suppressed advisories are deliberately not written to the bot: writing
        # them would trigger the operator notification path for a flat bot.
        if db and not suppressed_advisory:
            _persist_bot_telemetry(db, pos_result)

    # 5b. Mirror all telemetry into stock_picks/current with a single write.
    if db and summary["results"]:
        _persist_current_telemetry(db, summary["results"])

    logger.info(f"[SENTINEL] Audit complete: checked {summary['positions_checked']} positions, "
                f"actions: {summary['actions_summary']}")
    return summary


def _persist_score_snapshot(db, client_id: Any, symbol: str, score: Any,
                            now_iso: str, data_quality: str = "UNKNOWN",
                            missing_sources: Optional[List[str]] = None,
                            structural_exclusions: Optional[List[str]] = None) -> None:
    """Publish today's dashboard score to the bot document for entry-time capture.

    The bot freezes this value as `initial_score` when it opens a position, so
    S_entry and S_today always come from the same scoring formula. A bot-local
    CFS score is deliberately NOT used: it is a different 0–100 model and would
    create a spurious ΔS even when the thesis has not moved.

    Only FULL-quality scores (after instrument-specific exclusions) are
    published, and the quality proof travels with the snapshot so the consumer
    can reject tampered or stale payloads without reimplementing the ETF rules.
    """
    if db is None or client_id is None or not symbol or not _is_valid_sentinel_score(score):
        return
    try:
        db.collection("bots").document(f"bot_{client_id}").set({
            "sentinel_score_snapshot": {
                "symbol": symbol,
                "score": float(score),
                "evaluated_at": now_iso,
                "source": "dashboard_stockpicker",
                "quality_full": True,
                "data_quality": data_quality,
                "missing_sources": list(missing_sources or []),
                "excluded_structural_sources": list(structural_exclusions or []),
            }
        }, merge=True)
    except Exception as e:
        logger.warning(f"[SENTINEL] Failed to publish score snapshot for {symbol}: {e}")


def _publish_fresh_score_snapshot(db, client_id: Any, symbol: str,
                                  now_iso: str) -> None:
    """Best-effort FULL-quality snapshot for an unbaselined candidate."""
    if db is None or client_id is None or not symbol:
        return
    try:
        from stockpicker.core import compute_fundamental_score
        fund_data = compute_fundamental_score(symbol)
        score = float(fund_data.get("score"))
    except Exception as e:
        logger.debug(f"[SENTINEL] No score snapshot available for {symbol}: {e}")
        return
    full, quality, missing, excluded = _expected_source_gate(
        symbol, fund_data, "fundamental score")
    if not full:
        logger.debug(
            f"[SENTINEL] No FULL-quality snapshot for {symbol} ({quality}, missing {missing})"
        )
        return
    _persist_score_snapshot(db, client_id, symbol, score, now_iso,
                            quality, missing, excluded)


def _bot_key_client_id(bot_key: Any) -> Optional[int]:
    """Extract a numeric client_id from a `bot_overview/current` key like `bot8`."""
    text = str(bot_key or "")
    if not text.lower().startswith("bot"):
        return None
    suffix = text[3:]
    return int(suffix) if suffix.isdigit() else None


def _info_has_open_position(info: Dict[str, Any]) -> bool:
    """Apply the dashboard flatness-gate rules to one bot_overview/current entry.

    Mirrors the checks used by the profile-switch safety gate in `main.py`: a
    non-zero share/quantity, a positive entry price, or an open short option
    counts as a live position. Stale bucket shells (entryPrice None, quantity 0)
    do not.
    """
    for key in ("shares", "quantity"):
        try:
            if abs(float(info.get(key) or 0.0)) > 0:
                return True
        except (TypeError, ValueError):
            pass

    for key, bucket in info.items():
        if not str(key).startswith("bucket") or not isinstance(bucket, dict):
            continue
        explicitly_cleared = (
            ("entryPrice" in bucket or "entry_price" in bucket)
            and bucket.get("entryPrice") is None
            and bucket.get("entry_price") is None
        )
        if not explicitly_cleared:
            for qty_key in ("shares", "quantity"):
                try:
                    if abs(float(bucket.get(qty_key) or 0.0)) > 0:
                        return True
                except (TypeError, ValueError):
                    pass
        entry = bucket.get("entryPrice") or bucket.get("entry_price")
        try:
            if entry is not None and float(entry) > 0:
                return True
        except (TypeError, ValueError):
            pass
        if bucket.get("optionSold") is True or bucket.get("option_sold") is True:
            return True
        if str(bucket.get("optionState") or bucket.get("option_state") or "").upper() in (
            "OPEN", "CLOSING", "RECONCILE_FAILED", "UNRECOVERABLE"
        ):
            return True
        for contracts_key in ("optionContracts", "option_contracts"):
            try:
                if float(bucket.get(contracts_key) or 0.0) > 0:
                    return True
            except (TypeError, ValueError):
                pass
    return False


def _load_position_snapshot(db) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, int]]:
    """Read `bot_overview/current` once for open-position state and symbol→client_id.

    Returns ``(state_by_symbol, client_id_by_symbol)``. A Firestore failure is
    non-fatal: the caller falls back to "no open position" and logs a warning.
    """
    state_by_symbol: Dict[str, Dict[str, Any]] = {}
    client_id_by_symbol: Dict[str, int] = {}
    if db is None:
        return state_by_symbol, client_id_by_symbol
    try:
        doc = db.collection("bot_overview").document("current").get()
        data = (doc.to_dict() or {}).get("data") or {}
        if not isinstance(data, dict):
            return state_by_symbol, client_id_by_symbol
        for bot_key, info in data.items():
            if not isinstance(info, dict):
                continue
            symbol = str(info.get("symbol") or "").upper().strip()
            client_id = _bot_key_client_id(bot_key)
            if symbol and client_id is not None:
                client_id_by_symbol.setdefault(symbol, client_id)
            if not symbol:
                continue
            has_open = _info_has_open_position(info)
            previous = state_by_symbol.get(symbol) or {}
            state_by_symbol[symbol] = {
                "has_open_position": bool(has_open or previous.get("has_open_position")),
                "source": "bot_overview/current",
            }
    except Exception as e:
        logger.warning(f"[SENTINEL] Could not read bot_overview/current position snapshot: {e}")
    return state_by_symbol, client_id_by_symbol


def _hydrate_active_positions(db) -> List[Dict[str, Any]]:
    """Load bot candidates from bots.json and/or Firestore, enriched with live state.

    Configured bots with `enabled: false` are skipped — a disabled bot cannot
    consume telemetry, so auditing it would only create stale advisories.
    Open-position state comes from the canonical `bot_overview/current` snapshot
    and is used downstream to decide whether a Tier-2 advisory is applicable.
    """
    positions = []
    seen_symbols = set()
    state_by_symbol, client_id_by_symbol = _load_position_snapshot(db)

    def _base_fields(sym: str, client_id: Any) -> Dict[str, Any]:
        state = state_by_symbol.get(sym) or {}
        return {
            "symbol": sym,
            "client_id": (client_id if client_id is not None
                          else client_id_by_symbol.get(sym)),
            "has_open_position": bool(state.get("has_open_position", False)),
            "position_source": state.get("source", "unavailable"),
        }

    # Priority 1: Check bots.json config
    bots_config_path = _find_bots_config()
    if bots_config_path and os.path.exists(bots_config_path):
        try:
            with open(bots_config_path, "r") as f:
                cfg = json.load(f)
            for b in cfg.get("bots", []):
                if not isinstance(b, dict):
                    continue
                enabled = b.get("enabled", True)
                if enabled is False or str(enabled).strip().lower() in ("false", "0", "no"):
                    logger.info(
                        f"[SENTINEL] Skipping disabled bot {b.get('name') or b.get('symbol')}"
                    )
                    continue
                sym = str(b.get("symbol") or "").upper().strip()
                if sym and sym not in seen_symbols:
                    seen_symbols.add(sym)
                    entry = _base_fields(sym, b.get("client_id"))
                    entry.update({
                        "bot_id": b.get("name"),
                        "strategy_track": b.get("strategy_track"),
                        "entry_score": b.get("initial_score"),
                    })
                    positions.append(entry)
        except Exception as e:
            logger.warning(f"[SENTINEL] Could not read bots config at {bots_config_path}: {e}")

    # Priority 2: Augment from Firestore stock_picks/current already_accepted.
    # Index all records first so a PROVISIONED record's client_id can be reused
    # for a symbol whose first accepted record predates provisioning.
    if db:
        try:
            doc = db.collection("stock_picks").document("current").get()
            if doc.exists:
                data = doc.to_dict() or {}
                accepted = data.get("already_accepted", [])
                if isinstance(accepted, list):
                    best_by_symbol: Dict[str, Dict[str, Any]] = {}
                    for acc in accepted:
                        if not isinstance(acc, dict):
                            continue
                        sym = str(acc.get("symbol") or acc.get("ticker") or "").upper().strip()
                        if not sym:
                            continue
                        current = best_by_symbol.get(sym)
                        if current is None or (
                            acc.get("client_id") is not None and current.get("client_id") is None
                        ):
                            best_by_symbol[sym] = acc
                    for sym, acc in best_by_symbol.items():
                        if sym in seen_symbols:
                            continue
                        seen_symbols.add(sym)
                        entry = _base_fields(sym, acc.get("client_id"))
                        entry.update({
                            "bot_id": acc.get("bot_id"),
                            "strategy_track": acc.get("strategy_track") or acc.get("track"),
                            "entry_score": (acc.get("initial_score")
                                            or acc.get("composite_score")
                                            or acc.get("fundamental_score")
                                            or acc.get("score")),
                        })
                        positions.append(entry)
        except Exception as e:
            logger.warning(f"[SENTINEL] Could not read already_accepted from Firestore: {e}")

    # Priority 3: an entry-time baseline captured by the bot itself. Only accept
    # a dashboard-sourced score, so a bot-local CFS value can never be compared
    # against the dashboard's S_today. An explicit config stamp still wins.
    if db:
        for pos in positions:
            if pos.get("entry_score") is not None or pos.get("client_id") is None:
                continue
            try:
                doc = db.collection("bots").document(f"bot_{pos['client_id']}").get()
                data = doc.to_dict() or {}
                score = data.get("initial_score")
                if data.get("initial_score_source") != "dashboard_stockpicker":
                    continue
                if data.get("initial_score_quality_full") is not True:
                    # A legacy or manually written baseline has no proof that
                    # its feeds were healthy. Reject it rather than let a
                    # fabricated baseline drive ΔS.
                    pos["entry_score_quality_rejected"] = True
                    continue
                if _is_valid_sentinel_score(score):
                    pos["entry_score"] = float(score)
            except Exception as e:
                logger.warning(
                    f"[SENTINEL] Could not read captured initial_score for "
                    f"{pos.get('symbol')}: {e}"
                )

    return positions


def _persist_telemetry(db, pos_result: Dict[str, Any]):
    """Persist telemetry for a single position (back-compat wrapper).

    Real callers use the split helpers so the `stock_picks/current` write is
    batched once per audit instead of once per position.
    """
    _persist_bot_telemetry(db, pos_result)
    _persist_current_telemetry(db, [pos_result])


def _persist_bot_telemetry(db, pos_result: Dict[str, Any]):
    """Write thesis telemetry to `bots/bot_{client_id}` for bot consumption."""
    symbol = pos_result["symbol"]
    client_id = pos_result.get("client_id")
    telemetry = pos_result["thesis_telemetry"]

    if client_id is None:
        return

    bot_doc_id = f"bot_{client_id}"
    try:
        db.collection("bots").document(bot_doc_id).set({
            "client_id": client_id,
            "symbol": symbol,
            "thesis_telemetry": telemetry,
        }, merge=True)
    except Exception as e:
        logger.warning(f"[SENTINEL] Failed to write telemetry to bots/{bot_doc_id}: {e}")


def _persist_current_telemetry(db, pos_results: List[Dict[str, Any]]):
    """Mirror sentinel telemetry into `stock_picks/current` in ONE write.

    Batching matters: the previous per-position implementation re-read and
    rewrote the entire `already_accepted` array N times per audit, so
    concurrent writers (accept/reject/provision) could clobber each other and
    a single audit amplified writes linearly with the bot count. The write
    additionally goes through `run_stock_pick_rmw`, so in production it runs
    inside a Firestore transaction and cannot clobber a concurrent HITL
    transition.
    """
    if not pos_results:
        return

    try:
        from stockpicker.firestore_utils import run_stock_pick_rmw

        updates_by_symbol = {}
        for pr in pos_results:
            sym = (pr.get("symbol") or "").upper().strip()
            telemetry = pr.get("thesis_telemetry") or {}
            if not sym:
                continue
            score_delta = telemetry.get("score_delta")
            updates_by_symbol[sym] = {
                "current_score": telemetry.get("current_score"),
                "score_delta": (f"{score_delta:+.1f}" if score_delta is not None else None),
                "thesis_state": telemetry.get("thesis_state"),
                "action_instruction": telemetry.get("action_instruction"),
                "last_sentinel_audit": telemetry.get("last_evaluated"),
                "has_open_position": telemetry.get("has_open_position"),
                "suppressed_advisory": telemetry.get("suppressed_advisory"),
            }

        if not updates_by_symbol:
            return

        current_ref = db.collection("stock_picks").document("current")

        def _mutate(data):
            already_accepted = data.get("already_accepted", [])
            if not isinstance(already_accepted, list):
                return False
            changed = False
            for item in already_accepted:
                if not isinstance(item, dict):
                    continue
                sym = (item.get("symbol") or item.get("ticker") or "").upper()
                patch = updates_by_symbol.get(sym)
                if not patch:
                    continue
                for key, value in patch.items():
                    if value is not None:
                        item[key] = value
                changed = True
            return changed

        run_stock_pick_rmw(_mutate, doc_ref=current_ref, db=db)
    except Exception as e:
        logger.warning(f"[SENTINEL] Failed to update stock_picks/current telemetry: {e}")


def _find_bots_config() -> Optional[str]:
    """Find bots.json in known paths."""
    candidates = [
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tradingbot-config", "bots.json"),
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "bots.json"),
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return None

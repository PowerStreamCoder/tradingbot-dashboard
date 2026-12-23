"""
StockPicker Runner
Entry point for on-demand and scheduled execution

This orchestrates the full StockPicker pipeline:
1. Fetch news from all available sources (last 24 hours)
2. Rank news by explosiveness (LLM or heuristic)
3. Score candidate tickers with fundamental analysis
4. Select top 5 picks
5. Write results to Firestore

Features:
- Comprehensive logging with progress tracking
- Graceful error handling with Firestore status updates
- Works with any combination of API keys (0-7 sources)
- Returns consistent structure for both success and failure cases
"""

import os
import sys
import json
import logging
import threading
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional
from google.cloud import firestore

# Add parent directory to path for imports
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from stockpicker.core import fetch_all_news, rank_news, score_candidates
from stockpicker.firestore_utils import run_stock_pick_rmw
from stockpicker.feedback_engine import (
    archive_run_snapshots,
    run_feedback_loop,
    load_weight_adjustments,
)

# =============================================================================
# LOGGING CONFIGURATION
# =============================================================================

def setup_logging():
    """
    Configure logging for StockPicker runner.

    Logs to both console (stdout) and file (if writable).
    Uses Cloud Run compatible paths (/tmp for ephemeral storage).
    """
    # Determine log directory (Cloud Run uses /tmp for writable storage)
    log_dir = os.getenv('LOG_DIR', '/tmp')
    log_file = os.path.join(log_dir, 'stockpicker.log')

    # Start with console handler (always available)
    handlers = [logging.StreamHandler()]

    # Try to add file handler (may fail in restricted environments)
    try:
        os.makedirs(log_dir, exist_ok=True)
        handlers.append(logging.FileHandler(log_file, mode='a'))
    except Exception as e:
        # File logging not available (not critical)
        print(f"Warning: Could not create log file at {log_file}: {e}")

    # Configure root logger
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
        handlers=handlers,
        force=True  # Override any existing configuration
    )

setup_logging()
logger = logging.getLogger(__name__)


# =============================================================================
# HELPER FUNCTIONS
# =============================================================================

def detect_active_sources() -> List[str]:
    """
    Detect which API sources are configured via environment variables.

    Returns:
        List of active source names (e.g., ['sec_edgar', 'yahoo_finance', 'gemini'])

    Note:
        'sec_edgar' and 'yahoo_finance' are always included (free, no API key).
        All other sources require API keys to be active.
    """
    # Free sources (always available)
    sources = ['sec_edgar', 'yahoo_finance']

    # Optional news sources
    if os.getenv('NEWSAPI_KEY'):
        sources.append('newsapi')
    if os.getenv('FINNHUB_API_KEY'):
        sources.append('finnhub')
    if os.getenv('X_BEARER_TOKEN'):
        sources.append('twitter')
    if os.getenv('POLYGON_API_KEY'):
        sources.append('polygon')

    # Optional ranking enhancement
    if os.getenv('GEMINI_API_KEY'):
        sources.append('gemini')

    # Optional fundamental enhancement
    if os.getenv('ALPHAVANTAGE_API_KEY'):
        sources.append('alphavantage')

    return sources


# Pick statuses that represent an operator decision (never to be discarded).
REVIEWED_PICK_STATUSES = ('ACCEPTED', 'PROVISIONED', 'REJECTED')

# Document fields holding operator review state that must survive partial writes.
REVIEW_STATE_KEYS = ('already_accepted', 'rejected_cooldown')


def load_review_state(db: firestore.Client) -> Dict[str, Any]:
    """
    Load operator review state from 'stock_picks/current' before a partial write.

    Partial writes (error / empty results) only describe the outcome of *this*
    run. They must not wipe decisions the operator already made, otherwise a
    single failed run permanently loses every accept and reject decision.

    Returns:
        Dict containing only the fields that exist and should be carried over.
    """
    state: Dict[str, Any] = {}
    try:
        doc = db.collection('stock_picks').document('current').get()
        if not doc.exists:
            return state
        data = doc.to_dict()
        if not isinstance(data, dict):
            return state

        for key in REVIEW_STATE_KEYS:
            value = data.get(key)
            if isinstance(value, list) and value:
                state[key] = value

        # Decisions embedded in the picks array (hydrate_history_state reads them)
        picks = data.get('picks')
        if isinstance(picks, list):
            reviewed = [
                p for p in picks
                if isinstance(p, dict) and p.get('status') in REVIEWED_PICK_STATUSES
            ]
            if reviewed:
                state['picks'] = reviewed
    except Exception as e:
        logger.warning(f"Could not load existing review state (continuing without): {e}")
    return state




def write_error_result(db: firestore.Client, error: Exception):
    """
    Write error status to Firestore.

    Args:
        db: Firestore client
        error: Exception that caused the failure

    Note:
        This ensures the dashboard shows error state rather than stale data.
        Operator review decisions (already_accepted / rejected_cooldown /
        reviewed picks) are carried over so a failed run cannot erase them.
    """
    try:
        review_state = load_review_state(db)
        db.collection('stock_picks').document('current').set({
            'picks': review_state.get('picks', []),
            'already_accepted': review_state.get('already_accepted', []),
            'rejected_cooldown': review_state.get('rejected_cooldown', []),
            'run_timestamp': firestore.SERVER_TIMESTAMP,
            'pick_count': 0,
            'avg_explosiveness': 0.0,
            'sources_used': detect_active_sources(),
            'error': str(error),
            'status': 'error'
        })
        logger.info("Wrote error status to Firestore")
    except Exception as db_error:
        logger.error(f"Failed to write error status to Firestore: {db_error}")



def load_registered_bots() -> Dict[str, Dict]:
    """
    Load all registered bots from bots.json to check active portfolio symbols.
    """
    config_paths = [
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "..", "tradingbot-bots", "config", "bots.json"),
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "bots.json"),
        os.path.join(os.getcwd(), "config", "bots.json"),
    ]
    for p in config_paths:
        if os.path.exists(p):
            try:
                with open(p, "r") as f:
                    data = json.load(f)
                    bots = data.get("bots", [])
                    return {b.get("symbol", "").upper(): b for b in bots if b.get("symbol")}
            except Exception as e:
                logger.warning(f"Error reading {p}: {e}")
    return {}


def hydrate_history_state(db: Optional[firestore.Client]) -> Dict[str, Any]:
    """
    Hydrate previously accepted and rejected picks from Firestore.
    """
    state = {
        "accepted": {},  # symbol -> dict
        "rejected": {}   # symbol -> dict
    }
    if not db:
        return state
    try:
        doc = db.collection('stock_picks').document('current').get()
        if doc.exists:
            data = doc.to_dict() or {}
            # Track already accepted / provisioned entries
            for item in data.get('already_accepted', []):
                sym = (item.get('ticker') or item.get('symbol') or "").upper()
                if sym:
                    state['accepted'][sym] = item

            for item in data.get('picks', []):
                sym = (item.get('ticker') or item.get('symbol') or "").upper()
                if not sym:
                    continue
                st = item.get('status')
                if st in ('ACCEPTED', 'PROVISIONED'):
                    state['accepted'][sym] = item
                elif st == 'REJECTED':
                    state['rejected'][sym] = item

            for item in data.get('rejected_cooldown', []):
                sym = (item.get('ticker') or item.get('symbol') or "").upper()
                if sym:
                    state['rejected'][sym] = item
    except Exception as e:
        logger.warning(f"Could not hydrate history state from Firestore: {e}")
    return state


def _parse_iso_dt(value: Any) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp (tolerating a trailing 'Z'); None on failure."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _rejection_still_in_cooldown(entry: Dict[str, Any], cutoff: datetime) -> bool:
    """True when a stored rejection should keep suppressing its symbol."""
    expires = _parse_iso_dt(entry.get('cooldown_expires'))
    if expires:
        return expires >= cutoff
    rejected_at = _parse_iso_dt(entry.get('rejected_at'))
    if rejected_at is None:
        # Unknown age - assume still cooling. Re-proposing a symbol the operator
        # rejected is worse than suppressing it one run too long.
        return True
    return rejected_at >= cutoff


def merge_review_state(
    db: Optional[firestore.Client],
    payload: Dict[str, Any],
    scan_started_at: Optional[datetime] = None,
    current: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """
    Merge a fresh scan payload with the HITL review state currently persisted in
    stock_picks/current.

    A scan takes minutes and the runner replaces the whole document. An operator
    can accept or reject a lead while it runs; without this merge the scan write
    would resurrect that lead as a fresh lead (and lose the decision). Only
    decisions timestamped at/after the scan start are honoured - older stored
    history was already folded into this scan by hydrate_history_state().

    ``current`` lets the caller supply the review state it already read (e.g. the
    snapshot read inside a Firestore transaction), so the caller can perform the
    read+merge+write atomically instead of reading here and racing the write.
    When ``current`` is None the state is read from Firestore as before.
    """
    if current is None:
        if db is None:
            return payload
        try:
            doc = db.collection('stock_picks').document('current').get()
            current = (doc.to_dict() or {}) if doc.exists else {}
        except Exception as e:
            logger.warning(f"Could not re-read review state before write: {e}")
            return payload

    def _sym(item: Any) -> str:
        if not isinstance(item, dict):
            return ""
        return (item.get('ticker') or item.get('symbol') or '').upper()

    tolerance = (scan_started_at or datetime.now(timezone.utc)) - timedelta(minutes=2)

    accepted = list(payload.get('already_accepted') or [])
    acc_syms = {_sym(x) for x in accepted if _sym(x)}
    for item in current.get('already_accepted') or []:
        sym = _sym(item)
        if not sym or sym in acc_syms:
            continue
        decided = _parse_iso_dt(item.get('accepted_at') or item.get('provisioned_at'))
        if decided and decided >= tolerance:
            accepted.append(item)
            acc_syms.add(sym)

    rejected = list(payload.get('rejected_cooldown') or [])
    rej_syms = {_sym(x) for x in rejected if _sym(x)}
    for item in current.get('rejected_cooldown') or []:
        sym = _sym(item)
        if not sym or sym in rej_syms:
            continue
        decided = _parse_iso_dt(item.get('rejected_at'))
        if decided and decided >= tolerance:
            rejected.append(item)
            rej_syms.add(sym)

    # A lead the operator accepted mid-scan must not be re-offered as fresh.
    if acc_syms:
        for key in ('actionable_leads', 'growth_picks', 'income_picks', 'picks'):
            if isinstance(payload.get(key), list):
                payload[key] = [x for x in payload[key] if _sym(x) not in acc_syms]

    payload['already_accepted'] = accepted
    payload['rejected_cooldown'] = rejected

    summary = payload.get('summary')
    if isinstance(summary, dict):
        summary['already_accepted_count'] = len(accepted)
        summary['rejected_cooldown_count'] = len(rejected)
        summary['growth_actionable_count'] = len(payload.get('growth_picks') or [])
        summary['income_actionable_count'] = len(payload.get('income_picks') or [])
    payload['pick_count'] = len(payload.get('picks') or [])
    return payload


# =============================================================================
# MAIN RUNNER
# =============================================================================

def run_stockpicker(background_feedback: bool = False) -> Optional[Dict[str, Any]]:
    """
    Main entry point for StockPicker execution.

    Orchestrates the complete dual-track pipeline:
    1. Hydrate state: Active bots (bots.json) and past review decisions (Firestore)
    2. Fetch news from all available sources
    3. Rank news by explosiveness (Google Gemini Flash LLM or heuristic)
    4. Track 1: Score Growth Equity candidates with Evidence Dossiers
    5. Track 2: Screen Covered Call Income candidates with Options Analytics
    6. State Awareness & Promotion:
       - Symbols already accepted or active on a bot are stamped 'PROVISIONED'
         and moved to 'already_accepted' (retaining current telemetry and bot link).
       - Symbols in 7-day rejection cooldown are suppressed unless breakthrough catalyst.
       - Fresh un-provisioned candidates are promoted into top-5 actionable review slots.
    7. Write state-partitioned results to Firestore ('stock_picks/current' & archive).

    Returns:
        Structured dictionary with actionable_leads, growth_picks, income_picks,
        already_accepted, rejected_cooldown, and summary.
    """
    logger.info("=" * 60)
    logger.info("StockPicker run starting (Dual-Track State-Aware Pipeline)...")
    logger.info(f"Active sources: {', '.join(detect_active_sources())}")
    logger.info("=" * 60)

    # Initialize Firestore client
    db = firestore.Client()

    try:
        # Step 0: Hydrate Active Portfolio, Review History, and Factor IC weights
        logger.info("Step 0: Hydrating active bot registry, review history, and IC weights...")
        registered_bots = load_registered_bots()
        history_state = hydrate_history_state(db)
        logger.info(f"✓ Found {len(registered_bots)} registered bots, {len(history_state['accepted'])} accepted, {len(history_state['rejected'])} rejected in history")

        weight_adjustments = {}
        try:
            weight_adjustments = load_weight_adjustments(db)
            if weight_adjustments:
                logger.info(f"✓ Loaded {len(weight_adjustments)} dynamic factor weight adjustments from IC ledger")
        except Exception as w_err:
            logger.warning(f"Could not load dynamic weight adjustments: {w_err}")

        # Step 1: Fetch news from last 24 hours
        logger.info("Step 1/5: Fetching news from last 24 hours...")
        news = fetch_all_news(hours=24)
        logger.info(f"✓ Fetched {len(news)} news items from all sources")

        # Step 2: Rank news by explosiveness (falls back to fundamentals if news is empty)
        logger.info("Step 2/5: Ranking news by explosiveness...")
        ranked = rank_news(news)
        logger.info(f"✓ Ranked {len(ranked)} items")

        fallback_reasons = []

        # Step 3: Track 1 - Growth Equity Scoring
        logger.info("Step 3/5: Scoring Track 1 (Growth Equity) candidates...")
        # Regime context computed once (fail-open NEUTRAL) and shared by
        # discovery + scoring so every pick carries the same stamp.
        from stockpicker.core import (
            REGIME_DISCOVERY_ENABLED,
            compute_market_regime,
            discover_regime_candidates,
        )
        regime_ctx = compute_market_regime()
        discovery_candidates = (
            discover_regime_candidates(
                market_regime=regime_ctx, weight_adjustments=weight_adjustments)
            if REGIME_DISCOVERY_ENABLED else []
        )
        if discovery_candidates:
            logger.info(
                f"✓ Regime discovery ({regime_ctx.get('regime')}): "
                f"{len(discovery_candidates)} new candidates "
                f"{[c.get('ticker') for c in discovery_candidates]}"
            )
        ranked_for_scoring = list(ranked) + discovery_candidates
        growth_candidates = (
            score_candidates(
                ranked_for_scoring,
                weight_adjustments=weight_adjustments,
                market_regime=regime_ctx,
            )
            if ranked_for_scoring else []
        )

        # Auto-fallback: if news exists but none met explosiveness threshold, fall back to pure fundamentals
        if not growth_candidates:
            news_count = len(news) if news else 0
            logger.info(f"No news reached explosiveness threshold (≥7.5) among {news_count} items. Activating auto-fallback to fundamental analysis...")
            from stockpicker.core import generate_fundamentals_picks
            fallback_ranked = generate_fundamentals_picks(top_n=10)
            if fallback_ranked:
                growth_candidates = score_candidates(
                    fallback_ranked,
                    weight_adjustments=weight_adjustments,
                    market_regime=regime_ctx,
                )
                fb_msg = (
                    f"Growth Track: No news met explosiveness threshold (≥7.5) among {news_count} items fetched. "
                    f"Auto-fallback activated: evaluated top candidates using SEC EDGAR fundamental metrics."
                )
                fallback_reasons.append(fb_msg)
                logger.info(f"✓ Growth auto-fallback generated {len(growth_candidates)} candidates")
        else:
            logger.info(f"✓ Scored {len(growth_candidates)} growth candidates")

        # Step 4: Track 2 - Covered Call Income Screening
        logger.info("Step 4/5: Screening Track 2 (Covered Call Income) candidates...")
        from stockpicker.income_screener import screen_income_candidates
        from stockpicker.core import build_evidence_dossier
        income_candidates = screen_income_candidates(top_n=15)

        # Attach Evidence Dossiers to Income candidates
        for inc in income_candidates:
            sym = inc.get("ticker", "")
            dossier = build_evidence_dossier(
                ticker=sym,
                industry="Covered Call Income",
                catalyst=f"Est. Monthly Yield: {inc.get('monthly_yield_est', 0)}% (Annualized: {inc.get('annualized_yield_est', 0)}%)",
                fundamentals={
                    "current_price": inc.get("current_price"),
                    "implied_volatility": inc.get("implied_volatility"),
                    "open_interest": inc.get("open_interest"),
                    "data_quality": inc.get("data_quality", "FULL"),
                    "missing_sources": inc.get("missing_sources", []),
                    "degradation_warnings": inc.get("degradation_warnings", []),
                },
                strategy_track="INCOME",
                options_data={k: v for k, v in inc.items() if k != "evidence_dossier"}
            )
            inc["evidence_dossier"] = dossier
            inc["data_quality"] = dossier.get("data_quality", "FULL")
            inc["is_degraded"] = dossier.get("is_degraded", False)
            inc["missing_sources"] = dossier.get("missing_sources", [])
            inc["degradation_warnings"] = dossier.get("degradation_warnings", [])
            inc["composite_score"] = inc.get("income_score", 50.0)
            inc["status"] = "PENDING_REVIEW"
        
        income_fallback_count = sum(1 for c in income_candidates if c.get("used_synthetic_options") or any("Live Options Chain" in s for s in c.get("missing_sources", [])))
        if income_fallback_count > 0:
            fb_msg = (
                f"Income Track: Live options chain rate-limited (Yahoo HTTP 429) for {income_fallback_count} symbols. "
                f"Auto-fallback activated: evaluated candidates using volatility & options premium proxy model."
            )
            fallback_reasons.append(fb_msg)
            logger.info(f"✓ Income auto-fallback recorded: {fb_msg}")

        logger.info(f"✓ Screened {len(income_candidates)} income candidates with dossiers")

        # Step 5: Deduping, State-Aware Partitioning, and Lead Promotion
        logger.info("Step 5/5: Partitioning candidates by state (Deduping active & cooldown)...")
        now_utc = datetime.now(timezone.utc)
        seven_days_ago = now_utc - timedelta(days=7)

        already_accepted = []
        rejected_cooldown = []
        actionable_growth = []
        actionable_income = []

        seen_symbols = set()

        def process_candidate(cand: Dict[str, Any], track: str):
            sym = (cand.get("ticker") or cand.get("symbol") or "").upper()
            if not sym or sym in seen_symbols:
                return
            seen_symbols.add(sym)

            cand["strategy_track"] = track
            cand["ticker"] = sym
            cand["symbol"] = sym

            # Case 1: Active Bot or Previously Accepted
            if sym in registered_bots or sym in history_state["accepted"]:
                bot_info = registered_bots.get(sym, {})
                prev_info = history_state["accepted"].get(sym, {})
                bot_id = bot_info.get("name") or prev_info.get("bot_id") or f"{sym.lower()}_sma"
                client_id = bot_info.get("client_id") or prev_info.get("client_id", "active")

                current_score = cand.get("composite_score", 0.0)
                initial_score = prev_info.get("score") or prev_info.get("composite_score") or current_score
                score_delta = round(current_score - initial_score, 2)

                cand["status"] = "PROVISIONED"
                cand["bot_id"] = bot_id
                cand["client_id"] = client_id
                cand["provisioned_at"] = prev_info.get("provisioned_at") or now_utc.isoformat()
                cand["current_score"] = current_score
                cand["initial_score"] = initial_score
                cand["score_delta"] = f"+{score_delta}" if score_delta >= 0 else str(score_delta)
                cand["status_label"] = f"Bot Active (client_id: {client_id})"
                cand["dashboard_link"] = f"/bot-focus?bot={client_id}"

                already_accepted.append(cand)
                return

            # Case 2: Rejected within 7 days cooldown
            if sym in history_state["rejected"]:
                rej = history_state["rejected"][sym]
                rej_at_str = rej.get("rejected_at")
                is_in_cooldown = True
                if rej_at_str:
                    try:
                        rej_dt = datetime.fromisoformat(rej_at_str.replace("Z", "+00:00"))
                        if rej_dt < seven_days_ago:
                            is_in_cooldown = False
                    except Exception:
                        pass

                # Check breakthrough override (score jump >= 20 pts)
                score_jump = cand.get("composite_score", 0.0) - (rej.get("score") or 50.0)
                if is_in_cooldown and score_jump < 20.0:
                    cand["status"] = "REJECTED"
                    cand["rejection_reason"] = rej.get("rejection_reason", "Operator rejected")
                    cand["rejected_at"] = rej_at_str or now_utc.isoformat()
                    rejected_cooldown.append(cand)
                    return

            # Case 3: Fresh Actionable Lead
            cand["status"] = "PENDING_REVIEW"
            cand["is_new_lead"] = True
            if track == "GROWTH":
                actionable_growth.append(cand)
            else:
                actionable_income.append(cand)

        # Process Growth candidates first
        for g in growth_candidates:
            process_candidate(g, "GROWTH")

        # Process Income candidates
        for inc in income_candidates:
            process_candidate(inc, "INCOME")

        # Carry over operator decisions for symbols that are NOT in this run's
        # candidate universe. Without this, an accepted/provisioned bot that the
        # screener no longer surfaces vanishes from the document (losing its bot
        # link) and - worse - a rejection still inside its cooldown would be
        # forgotten, letting the symbol be re-proposed as a fresh lead.
        for sym, prev in history_state["accepted"].items():
            if sym in seen_symbols:
                continue
            entry = dict(prev) if isinstance(prev, dict) else {}
            entry.setdefault("ticker", sym)
            entry.setdefault("symbol", sym)
            entry.setdefault("status", "PROVISIONED")
            already_accepted.append(entry)

        for sym, prev in history_state["rejected"].items():
            if sym in seen_symbols:
                continue
            entry = dict(prev) if isinstance(prev, dict) else {}
            if not _rejection_still_in_cooldown(entry, seven_days_ago):
                continue
            entry.setdefault("ticker", sym)
            entry.setdefault("symbol", sym)
            entry.setdefault("status", "REJECTED")
            rejected_cooldown.append(entry)

        # Top 5 actionable per track
        growth_picks = actionable_growth[:5]
        income_picks = actionable_income[:5]
        actionable_leads = growth_picks + income_picks

        # Backward compatibility picks array
        picks = actionable_leads[:5] if actionable_leads else (already_accepted[:5] if already_accepted else [])

        # Calculate average explosiveness
        avg_explosive = 0.0
        if picks:
            explosiveness_vals = [p.get("explosiveness", 0.0) for p in picks if p.get("explosiveness") is not None]
            if explosiveness_vals:
                avg_explosive = sum(explosiveness_vals) / len(explosiveness_vals)

        degraded_count = sum(1 for c in actionable_leads if c.get("is_degraded"))
        all_missing_sources = sorted(list(set(src for c in actionable_leads for src in c.get("missing_sources", []))))
        overall_dq = "DEGRADED" if any(c.get("data_quality") == "DEGRADED" for c in actionable_leads) else ("PARTIAL" if degraded_count > 0 else "FULL")

        summary = {
            "growth_actionable_count": len(growth_picks),
            "income_actionable_count": len(income_picks),
            "already_accepted_count": len(already_accepted),
            "rejected_cooldown_count": len(rejected_cooldown),
            "degraded_candidate_count": degraded_count,
            "missing_sources_detected": all_missing_sources,
            "overall_data_quality": overall_dq,
            "fallback_reasons": fallback_reasons,
            "messages": fallback_reasons,
        }

        overall_message = " | ".join(fallback_reasons) if fallback_reasons else f"Generated {len(actionable_leads)} actionable leads ({len(growth_picks)} growth, {len(income_picks)} income)"

        # Step 6: Write to Firestore
        logger.info("Writing state-aware results to Firestore (stock_picks/current)...")
        now_iso = now_utc.date().isoformat()
        stock_picks_ref = db.collection('stock_picks')

        result_payload = {
            'picks': picks,
            'actionable_leads': actionable_leads,
            'growth_picks': growth_picks,
            'income_picks': income_picks,
            'already_accepted': already_accepted,
            'rejected_cooldown': rejected_cooldown,
            'summary': summary,
            'message': overall_message,
            'status_messages': fallback_reasons,
            'fallback_reasons': fallback_reasons,
            'overall_data_quality': overall_dq,
            'degraded_candidate_count': degraded_count,
            'missing_sources_detected': all_missing_sources,
            'run_timestamp': firestore.SERVER_TIMESTAMP,
            'pick_count': len(picks),
            'avg_explosiveness': round(avg_explosive, 2),
            'sources_used': detect_active_sources(),
            'status': 'success'
        }

        # Write to 'current' document atomically. The merge runs against the
        # snapshot read *inside* the transaction, so an operator decision taken
        # while this multi-minute scan was running can neither be dropped by the
        # replacement write nor clobber a concurrent HITL write during the tiny
        # read->write window (see stockpicker/firestore_utils.py).
        def _mutate_picks(data):
            merge_review_state(None, result_payload, scan_started_at=now_utc, current=data)
            data.clear()
            data.update(result_payload)
            return True

        try:
            run_stock_pick_rmw(
                _mutate_picks,
                doc_ref=stock_picks_ref.document('current'),
                db=db,
                create_if_missing=True,
            )
        except Exception as write_err:
            # A completed scan is expensive; never lose it to a transient
            # Firestore error. Fall back to the previous non-atomic
            # merge-then-set (which itself tolerates a review-state read error).
            logger.warning(f"Atomic stock_picks/current write failed ({write_err}); retrying non-atomically")
            result_payload = merge_review_state(db, result_payload, scan_started_at=now_utc)
            stock_picks_ref.document('current').set(result_payload)

        # Step 7: Archive immutable per-pick snapshots (Phase 7 Feedback Loop)
        logger.info("Step 7: Archiving immutable per-pick snapshots...")
        try:
            archived_ids = archive_run_snapshots(db, actionable_leads, now_iso)
            result_payload['archived_pick_ids'] = archived_ids
            logger.info(f"✓ Archived {len(archived_ids)} pick snapshots")
        except Exception as arc_err:
            logger.warning(f"Could not archive pick snapshots: {arc_err}")

        # Step 8: Run closed-loop feedback engine
        logger.info("Step 8: Running closed-loop feedback engine...")

        def _run_feedback():
            try:
                feedback_results = run_feedback_loop(
                    db,
                    include_alpha_audit=True,
                    include_factor_ic=True,
                    include_execution_summary=True,
                    include_rejection_analysis=True,
                    include_cleanup=True,
                )
                result_payload['feedback_loop'] = {
                    'run_at': feedback_results.get('run_at'),
                    'components_run': list(feedback_results.get('components', {}).keys()),
                }
                logger.info(f"✓ Feedback engine completed: {list(feedback_results.get('components', {}).keys())}")
            except Exception as fb_err:
                logger.warning(f"Feedback engine encountered an error (non-fatal): {fb_err}")

        if background_feedback:
            # Results are already persisted above; feedback is bookkeeping.
            # Inline it took ~18s of a 114s run (Cloud Run logs 2026-12-23),
            # leaving the dashboard spinner waiting on work the user cannot
            # see and nearly exhausting the request timeout.
            threading.Thread(target=_run_feedback, name="stockpicker-feedback", daemon=True).start()
            logger.info("Step 8 deferred: feedback engine running in background thread")
        else:
            _run_feedback()

        logger.info("=" * 60)
        logger.info("✅ StockPicker state-aware run completed successfully!")
        logger.info(f"   Actionable Growth Leads: {len(growth_picks)}")
        logger.info(f"   Actionable Income Leads: {len(income_picks)}")
        logger.info(f"   Already Accepted (Active): {len(already_accepted)}")
        logger.info(f"   Rejected in Cooldown: {len(rejected_cooldown)}")
        logger.info("=" * 60)

        return result_payload

    except Exception as e:
        logger.error("=" * 60)
        logger.error(f"❌ StockPicker run failed with exception:")
        logger.exception(e)
        logger.error("=" * 60)
        write_error_result(db, e)
        raise


def main() -> int:
    """
    Command-line entry point for manual or cron execution.

    Usage:
        python -m stockpicker.runner

    Exit codes:
        0: Success (picks generated or no explosive news)
        1: Fatal error (exception raised)
    """
    try:
        result = run_stockpicker()

        # Success cases (both are valid outcomes)
        if result:
            print(f"\n✅ Success: Generated {len(result)} picks")
            return 0
        else:
            print("\n✅ Success: No picks generated (no explosive news)")
            return 0

    except Exception as e:
        print(f"\n❌ Fatal error: {e}")
        return 1


if __name__ == '__main__':
    sys.exit(main())

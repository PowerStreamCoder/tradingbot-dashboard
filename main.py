"""
Trading Bot Dashboard Backend API
FastAPI application serving dashboard data with Firestore persistence

Version: 2.0.0 - Code review fixes applied
Features:
  - Bot and bucket overview (on-demand position slots; no fixed bucket count)
  - Trade history with bot names and bucket types
  - P&L statements (calculated client-side from trade data)
  - Date selector support for historical P&L analysis
  - Firestore persistence for indefinite data storage
  - Daily trade charts per bot with entry/exit visualization
  - Enhanced trade overview section
  - Trend indicators (upward/downward based on bucket directions)
  - Market regime/volatility display (adaptive trading configuration)
  - Configuration caching with version tracking (code review fix)
"""

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse, RedirectResponse
import httpx
from fastapi.middleware.cors import CORSMiddleware
from datetime import date, datetime, timedelta, timezone
from typing import List, Dict, Optional, Literal, Any  # v5.0.0: Added Literal for trading_mode validation
from pydantic import BaseModel
from google.cloud import firestore
import os
import re
import asyncio
import json
import time
import hmac
import hashlib
import tempfile
import uuid
import ipaddress
from urllib.parse import urlparse

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:  # pragma: no cover
    pass
from io import BytesIO
import xlsxwriter
import secrets
from security_hardening import (
    api_docs_settings,
    clean_text,
    configured_origins,
    validate_document_id,
    validate_month,
    validate_ticker,
)
import firebase_auth
# #98: vendored copy of tradingbot-bots/trading/market_hours.py — the same
# session rules the bots' command handlers use, so the dashboard's refusal
# can never disagree with the bot's.
from market_hours import is_market_hours, warn_if_early_close_table_expiring
from threading import Lock
import logging

# Rate limiting
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# tools#209: watchdog for the versioned early-close table (vendored copy) —
# warn at startup inside its 90-day expiry window.
warn_if_early_close_table_expiring()

# P&L Statement Engine
from services.pnl_statement_engine import aggregate_portfolio_pnl, PortfolioStatementResponse
from services.performance_engine import (
    calculate_engine_performance,
    EnginePerformanceResponse,
    clear_performance_cache,
)
from services.agent_efficiency_service import (
    AgentEfficiencyService,
)
from services.agent_efficiency_notifier import AgentEfficiencyNotifier


# Initialize rate limiter
limiter = Limiter(key_func=get_remote_address)

# Initialize FastAPI app
app = FastAPI(
    title="Trading Bot Dashboard API",
    description="API for trading bot monitoring dashboard",
    version="2.0.0",
    # Interactive docs are a development convenience, not a production surface.
    **api_docs_settings(),
)

# Add rate limiter to app state
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# Bot Control API endpoint URL. Audit C-1: no hardcoded public-IP fallback —
# an unset value means loopback (local dev/tests; the Cloud Run deploy asserts
# the env var), and _bot_control_base_url() rejects cleartext http to any
# public address so the shared API key never crosses the internet unencrypted.
BOT_CONTROL_API_URL = os.environ.get("BOT_CONTROL_API_URL", "")
BOT_CONTROL_API_KEY = os.environ.get("BOT_CONTROL_API_KEY", "")

# Registered strategy names (bots#730 registry in tradingbot-bots
# `trading/strategy_registry.py` is the source of truth; keep in sync there.
# Provisioning must never write an unregistered name — bots fail closed.)
REGISTERED_STRATEGIES = {"sma_crossover", "daily_swing"}


def _validate_registered_strategy(value) -> str:
    """Normalize/validate a user-supplied strategy name against the registry set."""
    name = str(value or "sma_crossover").strip().lower()
    if name not in REGISTERED_STRATEGIES:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unknown strategy '{value}'; registered strategies: "
                f"{', '.join(sorted(REGISTERED_STRATEGIES))}"
            ),
        )
    return name

# Shared secret for the VM systemd timer that triggers the pre-market sentinel
# audit (bots#214). Deliberately separate from BOT_CONTROL_API_KEY so the timer
# cannot drive the general bot-control surface. Fail closed when unset.
SENTINEL_AUDIT_TOKEN = os.environ.get("SENTINEL_AUDIT_TOKEN", "")


def _bot_control_headers() -> Dict[str, str]:
    """Return headers for Bot Control API requests including API key if configured."""
    headers = {}
    if BOT_CONTROL_API_KEY:
        headers["X-API-Key"] = BOT_CONTROL_API_KEY
    return headers


def _is_private_or_loopback_host(hostname: Optional[str]) -> bool:
    if not hostname:
        return False
    host = hostname.strip().lower()
    if host == "localhost" or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


def _bot_control_base_url() -> str:
    """Validated VM bot-control base URL (audit C-1), fail-closed on abuse."""
    raw = (BOT_CONTROL_API_URL or "").strip().rstrip("/")
    if not raw:
        return "http://127.0.0.1:8080"
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(status_code=502, detail="BOT_CONTROL_API_URL is not a valid http(s) URL")
    if parsed.scheme == "http" and not _is_private_or_loopback_host(parsed.hostname):
        raise HTTPException(
            status_code=502,
            detail="BOT_CONTROL_API_URL must use https or a private/loopback address",
        )
    return raw


# Session storage for authenticated users (Firestore-backed for persistence)
# This ensures sessions survive Cloud Run container restarts
authenticated_sessions = {}  # Local cache
sessions_ref = None  # Firestore collection reference (initialized after DashboardData)


def _now_naive() -> datetime:
    """Naive 'now' on the same basis as the naive datetimes this app stores."""
    return datetime.now()


def _as_naive_local(value) -> Optional[datetime]:
    """
    Coerce a stored session expiry to a naive datetime comparable to
    ``_now_naive()``.

    Sessions are written as naive datetimes, but Firestore hands them back
    tz-aware (DatetimeWithNanoseconds, UTC). Comparing the two raises
    TypeError, which silently disabled session persistence on restart and could
    500 POST endpoints, so every expiry comparison goes through this normalizer.
    """
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except Exception:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is not None:
        value = value.astimezone().replace(tzinfo=None)
    return value


# Paths that unauthenticated MACHINE clients (the trading bots themselves) must
# be able to write, and which therefore bypass the session check.
#
# The middleware previously exempted *every* `POST /api/*` request
# (dashboard #79 / discrepancy D12), which left the order-placing endpoints
# (`/api/create-position`, `/api/close-position`, `/api/bot-control/*`,
# `/api/bot-control/switch-profile`) reachable by anyone with the URL - and none
# of those handlers checked the session themselves. The exemption is now scoped
# to the endpoints that genuinely have no browser session:
#
#   - `/api/logs/update`  - the bot's DashboardClient posts log lines here
#                           (trading/dashboard.py:826)
#
# The deprecated bot->dashboard writers (`/api/bot-overview/update`,
# `/api/trade-history/add`, `/api/pnl-statement/update`, `/api/pnl-sync`) are
# NOT exempt: bots write to Firestore directly since v2.0 and those endpoints
# actively warn when called, so leaving them authenticated surfaces any stale
# caller instead of silently trusting it. Add a path here only with evidence
# that an automated client with no session calls it.
MACHINE_WRITE_PATHS = frozenset({
    "/api/logs/update",
})

# The VM timer has no browser session; it authenticates with X-Sentinel-Token,
# validated inside the handler itself (see trigger_internal_sentinel_audit).
SENTINEL_INTERNAL_PATHS = frozenset({
    "/api/stock-picks/sentinel/audit/internal",
})


def is_valid_session(session_id: Optional[str]) -> bool:
    """
    Validate a session for API endpoints: it must exist AND still be unexpired.

    Endpoint auth checks only tested membership in `authenticated_sessions`,
    but expired entries linger in that local cache until some page GET happens
    to purge them - so POST endpoints (accept/reject/provision/run/...) happily
    kept serving requests from expired sessions.

    Mirrors the middleware's cache -> expiry -> Firestore fallback logic and
    purges expired sessions as it finds them.
    """
    if not session_id:
        return False

    expiry = _as_naive_local(authenticated_sessions.get(session_id))

    if expiry is None:
        # Not in local cache - another instance may have created it.
        if sessions_ref is None:
            return False
        try:
            session_doc = sessions_ref.document(session_id).get()
            if not session_doc.exists:
                return False
            expiry = _as_naive_local((session_doc.to_dict() or {}).get('expiry'))
        except Exception as e:
            print(f"Error checking session in Firestore: {e}")
            return False
        if expiry is None:
            return False
        if expiry <= _now_naive():
            # Expired in Firestore - clean up so it is not reloaded
            try:
                sessions_ref.document(session_id).delete()
            except Exception:
                pass
            return False
        authenticated_sessions[session_id] = expiry
        return True

    if expiry > _now_naive():
        return True

    # Expired: purge from local cache and Firestore
    print(f"Session expired: {session_id[:10]}...")
    authenticated_sessions.pop(session_id, None)
    if sessions_ref is not None:
        try:
            sessions_ref.document(session_id).delete()
        except Exception as e:
            print(f"Error deleting expired session from Firestore: {e}")
    return False

# Cache for trade history to reduce Firestore reads.
# Keyed by the lookback window (`days`) so callers requesting different windows
# never receive each other's results. The performance engine asks for 3650 days
# while the P&L statement asks for 365; sharing a single slot made one endpoint
# silently serve the other's (older or narrower) trade set.
_trade_history_cache = {
    'data': {},  # Keyed by days
    'timestamp': {},  # Keyed by days
    'ttl': {},  # Keyed by days -> TTL in seconds
    'lock': Lock()
}
TRADE_CACHE_TTL_SECONDS = 30  # Default cache TTL for 30 seconds
# Longer TTL for the heavy long-horizon performance query. It scans a wide
# window (up to the row cap) and only feeds analytics, so caching it longer
# keeps Firestore reads to a minimum while the UI shows the data "as of" time.
PERFORMANCE_TRADE_CACHE_TTL_SECONDS = 60
# Backend row cap for the trade-history query. Also reported to the performance
# engine so it can flag when a long window may be truncated by this cap.
TRADE_HISTORY_ROW_CAP = 500
# Larger row cap for the long-horizon performance analytics query so YTD/1Y/ALL
# do not collapse into the same recent window once total trades exceed 500.
PERFORMANCE_TRADE_HISTORY_ROW_CAP = 2500

# Cache for bot metrics to reduce Firestore reads
_bot_metrics_cache = {
    'data': {},  # Keyed by bot_id
    'timestamp': {},  # Keyed by bot_id
    'lock': Lock()
}
BOT_METRICS_CACHE_TTL_SECONDS = 30  # Cache for 30 seconds

# Cache for execution_metrics snapshots to avoid re-streaming up to 1,500 docs on
# every period/mode/bot/benchmark click or auto-refresh tick.
_execution_metrics_cache = {
    'data': {},       # Keyed by (limit, start_ts or "")
    'timestamp': {},  # Keyed by (limit, start_ts or "")
    'raw_count': {},  # Keyed by (limit, start_ts or "")
    'lock': Lock(),
}
EXECUTION_METRICS_CACHE_TTL_SECONDS = 120

# Cache for the standalone per-order stream (execution_orders collection: one
# document per order). Orders embedded in interval snapshots are sampled by
# newest-N queries and cannot represent a period window; the standalone
# stream is queried directly by timestamp instead.
_execution_orders_cache = {
    'data': {},       # Keyed by (limit, start_ts or "")
    'timestamp': {},  # Keyed by (limit, start_ts or "")
    'lock': Lock(),
}
EXECUTION_ORDERS_CACHE_TTL_SECONDS = 120
EXECUTION_ORDERS_ROW_CAP = 5000

# Cache for stock picks to reduce Firestore reads
_stock_picks_cache = {
    'data': None,
    'timestamp': None,
    'lock': Lock()
}
STOCK_PICKS_CACHE_TTL_SECONDS = 30  # Cache for 30 seconds

# Concurrency control for StockPicker execution
# The run flag is bound to the submitted future (see _bind_stockpicker_run) so
# it can only be released once the runner thread has ACTUALLY finished - a
# timeout on the await must not allow a second, concurrent pipeline run.
_stockpicker_running = False
_stockpicker_lock = Lock()
_stockpicker_future = None  # asyncio.Future of the in-flight run (event loop thread only)

# Shared executor: one long-lived worker instead of a new (leaked) thread pool
# per manual run.
from concurrent.futures import ThreadPoolExecutor
_stockpicker_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="stockpicker-run")


def _release_stockpicker_run_flag() -> None:
    """Clear the in-flight run flag. Registered as a done-callback on the future."""
    global _stockpicker_running, _stockpicker_future
    with _stockpicker_lock:
        _stockpicker_running = False
        _stockpicker_future = None

# Rate limiting for StockPicker runs (per user session)
from collections import defaultdict
_stockpicker_run_history = defaultdict(list)  # session_id -> [timestamps]
MAX_STOCKPICKER_RUNS_PER_HOUR = 10

# Bot configuration cache (to avoid repeated file reads)
# Code review fix: Added version tracking for frontend cache invalidation
_bot_config_cache = {
    'config': None,
    'mtime': 0,
    'version': 0,  # Incremented on file changes
    'lock': Lock()
}

# Parameters cache for per-symbol bot configurations
_bot_params_cache = {
    'params': {},
    'mtimes': {},
    'lock': Lock()
}

# Metrics cache (to avoid expensive recalculation)
# Code review fix: Added caching for /api/metrics performance
_metrics_cache = {
    'data': None,
    'timestamp': 0,
    'ttl': 30,  # Cache for 30 seconds
    'lock': Lock()
}

def load_bot_configs():
    """
    Load bot configurations from bots.json with caching and version tracking.

    Returns the bots.json config with file modification time tracking.
    The config is cached and only reloaded if the file has changed.
    Version number increments on each reload for frontend cache invalidation.

    Returns:
        dict: {"bots": [...], "defaults": {...}, "version": int, "updated_at": str}

    Raises:
        FileNotFoundError: If bots.json not found
        json.JSONDecodeError: If JSON is invalid
    """
    # Note: _bot_config_cache is a module-level dict, no 'global' needed for dict modification

    # Try multiple config paths (canonical config repo first, then production bundled copy)
    # #594 Phase 2: canonical registry is tradingbot-bots/config/bots.json;
    # bundled copy serves Cloud Run (sibling repos absent in image).
    config_paths = [
        os.path.join(os.path.dirname(__file__), "..", "tradingbot-bots", "config", "bots.json"),
        os.path.join(os.path.dirname(__file__), "config", "bots.json"),
        os.path.join(os.path.dirname(__file__), "..", "tradingbot-config", "bots.json"),  # legacy checkout fallback
    ]

    bots_config_path = None
    for path in config_paths:
        if os.path.exists(path):
            bots_config_path = path
            break

    if not bots_config_path:
        logger.error(f"bots.json not found in any of: {config_paths}")
        raise FileNotFoundError(f"bots.json not found. Tried: {config_paths}")

    with _bot_config_cache['lock']:
        try:
            try:
                stat = os.stat(bots_config_path)
                current_mtime = stat.st_mtime
            except OSError:
                current_mtime = datetime.now().timestamp()

            # Return cached config if file hasn't changed
            if _bot_config_cache['config'] is not None and current_mtime and _bot_config_cache['mtime'] == current_mtime:
                return _bot_config_cache['config']

            # Load fresh config
            with open(bots_config_path, 'r') as f:
                config = json.load(f)

            # Merge dynamically provisioned bots from Firestore stock_picks/current
            # This ensures provisioned bots survive Cloud Run container redeployments
            try:
                if dashboard_data and hasattr(dashboard_data, "stock_picks_ref") and dashboard_data.stock_picks_ref:
                    pdoc = dashboard_data.stock_picks_ref.document("current").get()
                    if getattr(pdoc, "exists", False):
                        pdata = pdoc.to_dict() or {}
                        already_accepted = pdata.get("already_accepted", [])
                        bots = config.get("bots", [])
                        known_client_ids = {b.get("client_id") for b in bots}
                        known_symbols = {(b.get("symbol") or "").upper() for b in bots}
                        merged_any = False
                        for p in already_accepted:
                            if p.get("status") == "PROVISIONED":
                                cid = p.get("client_id")
                                sym = (p.get("symbol") or p.get("ticker") or "").upper()
                                if cid and sym and cid not in known_client_ids and sym not in known_symbols:
                                    bot_entry = {
                                        "name": p.get("bot_id") or f"{sym.lower()}_sma",
                                        "symbol": sym,
                                        "client_id": int(cid),
                                        "script": "bots/UniversalSMABot.py",
                                        "strategy": p.get("strategy") or "sma_crossover",
                                        "enabled": True,
                                        "strategy_track": p.get("strategy_track") or "TOTAL_RETURN",
                                        "initial_score": p.get("initial_score") or p.get("composite_score") or p.get("score"),
                                        "description": f"{sym} SMA 5/20 trader (provisioned via Stock Picker)"
                                    }
                                    bots.append(bot_entry)
                                    known_client_ids.add(cid)
                                    known_symbols.add(sym)
                                    merged_any = True
                        if merged_any:
                            config["bots"] = bots
                            if not os.environ.get("PYTEST_CURRENT_TEST") and "tradingbot-config" not in os.path.abspath(bots_config_path):
                                try:
                                    with open(bots_config_path, "w") as f_out:
                                        json.dump(config, f_out, indent=2)
                                except Exception:
                                    pass
            except Exception as fs_err:
                logger.debug(f"Could not merge provisioned bots from Firestore: {fs_err}")

            # Increment version on reload (for frontend cache invalidation)
            _bot_config_cache['version'] += 1

            # Add version and timestamp to config
            config['version'] = _bot_config_cache['version']
            config['updated_at'] = datetime.fromtimestamp(current_mtime).isoformat()

            # Update cache
            _bot_config_cache['config'] = config
            _bot_config_cache['mtime'] = current_mtime

            logger.info(f"Loaded bot config from {bots_config_path} (mtime: {current_mtime}, version: {config['version']})")
            return config

        except FileNotFoundError:
            logger.error(f"bots.json not found at {bots_config_path}")
            raise
        except json.JSONDecodeError as e:
            logger.error(f"Invalid JSON in bots.json: {e}")
            raise

def _deep_merge_dict(base: dict, overlay: dict) -> dict:
    """Non-mutating deep merge of overlay dictionary on top of base dictionary."""
    result = dict(base)
    for k, v in overlay.items():
        if k in result and isinstance(result[k], dict) and isinstance(v, dict):
            result[k] = _deep_merge_dict(result[k], v)
        else:
            result[k] = v
    return result


def _profile_search_dirs() -> list:
    """Candidate profile dirs: canonical bots repo first, then bundled copy."""
    base = os.path.dirname(os.path.abspath(__file__))
    return [
        os.path.join(base, "..", "tradingbot-bots", "config", "profiles"),
        os.path.join(base, "config", "profiles"),
        os.path.join(base, "..", "tradingbot-config", "profiles"),  # legacy
    ]


def _profile_name_for_symbol(symbol_clean: str) -> Optional[str]:
    """Trading profile ('paper'/'live') for a symbol from the bots manifest."""
    try:
        cfg = load_bot_configs()
    except Exception:  # noqa: BLE001 - manifest unavailable => no profile
        return None
    for entry in cfg.get("bots", []) or []:
        if str(entry.get("symbol", "")).strip().lower() == symbol_clean:
            prof = entry.get("profile")
            return prof.strip().lower() if isinstance(prof, str) and prof.strip() else None
    return None


def _inject_profile_utilization(params: Any, symbol_clean: str) -> Any:
    """Surface the profile's dynamic_capital_utilization in bot params.

    Utilization is profile-level config (0.95 in both bots-repo profiles),
    while bot-params serves per-bot JSON only — without this the UI cannot
    tell dynamic fleet sizing from legacy fixed bucket capital. A bot-level
    ``capital.dynamic_capital_utilization`` override always wins (untouched).
    Returns a new dict when injecting; the input is never mutated.
    """
    if not isinstance(params, dict):
        return params
    capital = params.get("capital") if isinstance(params.get("capital"), dict) else {}
    existing = capital.get("dynamic_capital_utilization")
    if isinstance(existing, (int, float)) and not isinstance(existing, bool):
        return params
    profile = _profile_name_for_symbol(symbol_clean)
    if not profile:
        return params
    for directory in _profile_search_dirs():
        try:
            with open(os.path.join(directory, f"{profile}.json")) as f:
                profile_data = json.load(f)
        except Exception:  # noqa: BLE001 - try next candidate dir
            continue
        util = ((profile_data.get("capital") or {}).get("dynamic_capital_utilization"))
        if isinstance(util, (int, float)) and not isinstance(util, bool):
            merged = dict(params)
            merged_capital = dict(capital)
            merged_capital["dynamic_capital_utilization"] = float(util)
            merged["capital"] = merged_capital
            return merged
    return params


def load_bot_parameters(symbol: str) -> Optional[dict]:
    """
    Load bot parameters for a given symbol (e.g. 'IWM' or 'NVDA') from bots/{symbol.lower()}.json,
    merging runtime adaptive overrides from {symbol.lower()}.adaptive.json if present.
    Tries canonical config repo first, then production bundled copy.
    """
    if not symbol:
        return None
    symbol_clean = symbol.lower().strip()
    runtime_cache_path = os.path.join(
        tempfile.gettempdir(), "tradingbot_dashboard_bots", f"{symbol_clean}.json"
    )
    config_paths = [
        os.path.join(os.path.dirname(__file__), "..", "tradingbot-bots", "config", "bots", f"{symbol_clean}.json"),
        os.path.join(os.path.dirname(__file__), "config", "bots", f"{symbol_clean}.json"),
        os.path.join(os.path.dirname(__file__), "..", "tradingbot-config", "bots", f"{symbol_clean}.json"),  # legacy
        runtime_cache_path,
    ]

    file_path = None
    for p in config_paths:
        if os.path.exists(p):
            file_path = p
            break

    if not file_path:
        with _bot_params_cache['lock']:
            cached_mtime = _bot_params_cache['mtimes'].get(symbol_clean)
            if (
                symbol_clean in _bot_params_cache['params']
                and isinstance(cached_mtime, float)
                and (time.time() - cached_mtime) < 300.0
            ):
                return _bot_params_cache['params'][symbol_clean]

        # Check Firestore for dynamically provisioned bot parameters
        try:
            db_client = getattr(dashboard_data, "db", None) or firestore.Client()
            bot_docs = list(db_client.collection("bots").where("symbol", "==", symbol_clean.upper()).limit(1).stream())
            if bot_docs:
                b_data = bot_docs[0].to_dict() or {}
                if b_data.get("bot_params"):
                    params = _inject_profile_utilization(b_data["bot_params"], symbol_clean)
                    with _bot_params_cache['lock']:
                        _bot_params_cache['params'][symbol_clean] = params
                        _bot_params_cache['mtimes'][symbol_clean] = time.time()
                    try:
                        # Cache outside the git working tree so runtime-provisioned bots
                        # never dirty config/bots/ on local checkouts.
                        os.makedirs(os.path.dirname(runtime_cache_path), exist_ok=True)
                        with open(runtime_cache_path, "w") as f:
                            json.dump(params, f, indent=2)
                    except Exception:
                        pass
                    return params
        except Exception as e:
            logger.debug(f"Firestore lookup for {symbol_clean} bot params failed: {e}")
        return None

    with _bot_params_cache['lock']:
        try:
            mtime = os.stat(file_path).st_mtime
            adaptive_path = os.path.join(os.path.dirname(file_path), f"{symbol_clean}.adaptive.json")
            adaptive_mtime = os.stat(adaptive_path).st_mtime if os.path.exists(adaptive_path) else 0.0
            cache_key = (mtime, adaptive_mtime)

            if (symbol_clean in _bot_params_cache['params'] and
                _bot_params_cache['mtimes'].get(symbol_clean) == cache_key):
                return _bot_params_cache['params'][symbol_clean]

            with open(file_path, 'r') as f:
                data = json.load(f)

            if os.path.exists(adaptive_path):
                try:
                    with open(adaptive_path, 'r') as f:
                        adaptive_data = json.load(f)
                    if isinstance(adaptive_data, dict):
                        data = _deep_merge_dict(data, adaptive_data)
                except Exception as ex:
                    logger.warning(f"Failed to merge adaptive overrides from {adaptive_path}: {ex}")

            data = _inject_profile_utilization(data, symbol_clean)
            _bot_params_cache['params'][symbol_clean] = data
            _bot_params_cache['mtimes'][symbol_clean] = cache_key
            logger.info(f"Loaded bot parameters for {symbol_clean.upper()} from {file_path}")
            return data
        except Exception as e:
            logger.error(f"Error loading bot parameters from {file_path}: {e}")
            return None


def _params_allow_orders(params: Any) -> bool:
    """True when bot params explicitly enable order placement for a
    gated strategy (``daily_swing_allow_orders`` at top level or nested)."""
    if not isinstance(params, dict):
        return False
    if params.get("daily_swing_allow_orders") is True:
        return True
    for value in params.values():
        if isinstance(value, dict) and value.get("daily_swing_allow_orders") is True:
            return True
    return False


def _bot_configs_with_capital(configs: list) -> list:
    """Attach per-symbol capital buckets to registry entries that lack them.

    ``bots.json`` is a process registry and carries no capital field. The
    performance engine resolves capital from ``bot_overview`` first, then from
    the nested ``capital`` block supplied here, so removed/idle bots that are
    absent from bot_overview still get a real denominator instead of N/A.
    Explicit values already present on a registry entry are never overwritten.

    Also stamps ``shadow_only`` for daily_swing bots whose allow-orders gate
    is off (SPY today): the performance engine labels them SHADOW and keeps
    their configured capital out of return denominators instead of reporting
    a healthy bot as idle with undeployed capital.
    """
    enriched = []
    for cfg in configs or []:
        entry = dict(cfg)
        symbol = entry.get("symbol")
        params = None
        if symbol and not (entry.get("allocated_capital") or entry.get("capital")):
            try:
                params = load_bot_parameters(str(symbol))
            except Exception:
                params = None
            if isinstance(params, dict) and isinstance(params.get("capital"), dict):
                entry["capital"] = params["capital"]
        if str(entry.get("strategy") or "").strip().lower() == "daily_swing":
            if params is None and symbol:
                try:
                    params = load_bot_parameters(str(symbol))
                except Exception:
                    params = None
            entry["shadow_only"] = not _params_allow_orders(params)
        enriched.append(entry)
    return enriched


def get_client_id_for_bot(bot_id: int) -> int:
    """
    Map dashboard bot_id to trading bot client_id using bots.json.

    The dashboard uses bot_id (1, 2, 3...) for display purposes.
    The trading bots use client_id (3, 4, 5...) as their Firestore document ID.

    This function dynamically loads the mapping from bots.json instead of
    hardcoding it, making the dashboard truly multi-bot capable.

    Args:
        bot_id: Dashboard bot ID (e.g., 1)

    Returns:
        int: Trading bot client_id (e.g., 3)

    Note:
        If bot_id not found in config, returns bot_id unchanged as fallback.
        This maintains backward compatibility with manual bot configurations.
    """
    try:
        config = load_bot_configs()
        bots = config.get('bots', [])

        # Build mapping: dashboard uses 1-indexed bot_id, config has client_id
        # We'll match by position in the bots array for now
        # bot_id=1 maps to first bot's client_id, bot_id=2 to second, etc.

        if isinstance(bot_id, int) and 1 <= bot_id <= len(bots):
            bot_config = bots[bot_id - 1]  # Convert 1-indexed to 0-indexed
            client_id = bot_config.get('client_id', bot_id)
            logger.debug(f"Mapped bot_id={bot_id} to client_id={client_id} (symbol: {bot_config.get('symbol')})")
            return client_id
        else:
            logger.warning(f"bot_id={bot_id} not found in config, using as client_id (fallback)")
            return bot_id

    except (FileNotFoundError, json.JSONDecodeError) as e:
        logger.error(f"Failed to load bot config, using bot_id={bot_id} as client_id: {e}")
        return bot_id

def resolve_bot_target(payload: dict) -> dict:
    """
    Resolve an order-routing request to one specific bot.

    Accepts either:
      * ``client_id`` (preferred, unambiguous) — the trading bot's client_id
        (e.g. 3..7), which is also its Firestore document suffix
        (``bots/bot_<client_id>``); or
      * ``bot_id`` (legacy) — the dashboard's 1-indexed position in ``bots.json``.

    Why the legacy form is dangerous: the bot-focus UI already holds a
    ``client_id`` (``CONFIG.botId = selectedBot.client_id``) but posted it as
    ``bot_id``, which ``get_client_id_for_bot`` re-interpreted as a 1-indexed
    position — so "create position" on the NVDA page wrote to ``bot_6`` (CAT)
    and was rejected only because CAT refuses a mismatched symbol. client_ids
    3..5 are *also* valid 1-indexed positions, so the two forms are genuinely
    ambiguous for those values.

    To make a wrong target impossible to route silently, the resolved bot's
    configured symbol is cross-checked against the requested symbol and any
    mismatch is refused.

    Returns:
        {"client_id": int, "symbol": str, "bot_name": str, "source": str,
         "market_region": str, "allow_extended_hours": bool}

        The market_* keys feed the market-hours gate (``_require_market_open``);
        they are optional per-bot overrides in ``bots.json`` and default to the
        same values the bots' ``TradingConfig`` uses ("US" / False).

    Raises:
        HTTPException: 400 when the request cannot be resolved to a known bot or
            the requested symbol does not match that bot's configuration;
            500 when ``bots.json`` cannot be read.
    """
    try:
        bots = load_bot_configs().get("bots", []) or []
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load bot config: {e}")

    requested_symbol = str(payload.get("symbol") or "").strip().upper()

    client_id = payload.get("client_id")
    source = "client_id"
    if client_id is None:
        bot_id = payload.get("bot_id")
        if bot_id is None:
            raise HTTPException(
                status_code=400,
                detail="Missing required field: client_id (or legacy bot_id)",
            )
        client_id = get_client_id_for_bot(bot_id)
        source = "bot_id(1-indexed legacy)"

    if not isinstance(client_id, int) or isinstance(client_id, bool):
        raise HTTPException(status_code=400, detail=f"Invalid client_id: {client_id!r}")

    match = next((b for b in bots if b.get("client_id") == client_id), None)
    if match is None:
        known = ", ".join(f"{b.get('symbol')}={b.get('client_id')}" for b in bots) or "none"
        raise HTTPException(
            status_code=400,
            detail=f"Unknown bot client_id={client_id}. Configured bots: {known}",
        )

    configured_symbol = str(match.get("symbol") or "").strip().upper()
    if not configured_symbol:
        raise HTTPException(
            status_code=500, detail=f"Bot client_id={client_id} has no symbol configured"
        )

    if requested_symbol and requested_symbol != configured_symbol:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Symbol mismatch: request is for {requested_symbol} but client_id={client_id} "
                f"trades {configured_symbol} (bot '{match.get('name')}'). Refusing to route the order."
            ),
        )

    return {
        "client_id": client_id,
        "symbol": configured_symbol,
        "bot_name": match.get("name"),
        "source": source,
        # Session-calendar inputs for the market-hours gate (#98). Defaults
        # mirror the bots' TradingConfig (tradingbot-bots trading/config.py:
        # market_region "US", allow_extended_hours False) so the dashboard
        # refuses exactly when the bot's own is_market_hours would refuse.
        "market_region": match.get("market_region", "US"),
        "allow_extended_hours": bool(match.get("allow_extended_hours", False)),
    }

def _require_market_open(target: dict, refusal: str,
                         now: Optional[datetime] = None) -> None:
    """
    Refuse an order-routing command while the resolved bot's market is closed (#98).

    The dashboard used to queue create/close commands into
    ``bots/bot_<client_id>.pending_command`` and answer ``success: true`` at
    any hour. The bot's handlers refuse those commands outside market hours
    (``trading/base.py::_process_create_position_command``), and with
    ``dashboard_command_dispatch_when_closed_enabled`` off (shipped default,
    bots #375) they are instead held until the open — measured 47m44s, up to
    ~61h from a Friday — by which time the UI's command poll has already
    given up with "bot may be offline or delayed". Either way the HTTP
    response lied about acceptance, so the operator's only outcomes were a
    false positive at submit and a misdiagnosis at timeout.

    Refusing at submit is the honest choice in both configurations: with
    dispatch-when-closed ON the bot would refuse it anyway; with it OFF the
    command would execute unmonitored after the UI stopped listening — an
    order the operator believes failed.

    The session rules come from the vendored ``market_hours`` module (a
    verbatim copy of the bots' single source of truth), evaluated with the
    resolved bot's ``market_region`` / ``allow_extended_hours``.

    Args:
        target: a ``resolve_bot_target`` result.
        refusal: leading phrase of the detail message, e.g.
            "Cannot create position" — the same wording the bot's
            ``last_command_result`` would carry, so operators see one
            consistent message whichever side refuses.
        now: evaluation instant (UTC); defaults to now. Injectable for tests.

    Raises:
        HTTPException: 409 when the market is closed — raised *before* any
            Firestore write, so a refused command leaves no
            ``pending_command`` behind. 409 rather than 400 because the
            request itself is well-formed; it conflicts with market state.
    """
    region = target.get("market_region") or "US"
    allow_extended = bool(target.get("allow_extended_hours", False))
    now = now or datetime.now(timezone.utc)
    if is_market_hours(now, region, allow_extended):
        return

    if region == "EU":
        session = "08:00–18:30 CET" if allow_extended else "09:00–17:30 CET"
    else:
        session = "04:00–20:00 ET" if allow_extended else "09:30–16:00 ET"
    raise HTTPException(
        status_code=409,
        detail=(
            f"Market is closed. {refusal} outside market hours "
            f"(trading session {session}). Nothing was queued — re-send during market hours."
        ),
    )

def _strategy_mismatch_detail(db, symbol: str):
    """Refusal detail when the bot is in strategy-switch manage-only mode (#228).

    Reads `bot_status/{symbol}` (written by the bots heartbeat, #730):
    `strategy_mismatch_block` true means persisted state belongs to a
    different strategy/version and all new entries (including manual
    creates) are refused bot-side. Returns None when not blocked (or when
    the status doc is unreadable — fail-open to the bot's own guard, which
    remains authoritative)."""
    try:
        doc = db.collection('bot_status').document(str(symbol).lower()).get()
        if not doc.exists:
            return None
        data = doc.to_dict()
    except Exception:
        return None
    if not isinstance(data, dict) or data.get('strategy_mismatch_block') is not True:
        return None
    stamp = data.get('strategy_mismatch_stamp') or {}
    return (
        f"entries blocked — strategy switch pending "
        f"(state written by {stamp.get('strategy_name')} v{stamp.get('strategy_version')}, "
        f"selected {data.get('strategy_name')} v{data.get('strategy_version')}). "
        f"Resolve the switch (flatten/ack) and restart off-hours."
    )


def get_login_page():
    """Generate the Firebase (Google sign-in) login page HTML.

    The public Firebase web config comes from the environment; when it is
    incomplete the page says so instead of offering a sign-in that cannot
    work. After Google sign-in the browser exchanges the ID token at
    ``POST /api/auth/session``, which re-verifies it server-side and
    checks the authorised-operator allowlist before minting a session.
    """
    config = firebase_auth.firebase_web_config()
    if config is None:
        return (
            "<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"UTF-8\">"
            "<title>Trading Dashboard - Sign-in unavailable</title></head><body>"
            "<h1>🔒 Trading Dashboard</h1>"
            "<p>Firebase sign-in is not configured on this deployment "
            "(missing FIREBASE_* web config).</p></body></html>"
        )
    config_json = json.dumps(config).replace("</", "<\\/")
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Trading Dashboard - Sign in</title>
    <style>
        body {{ font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); display: flex; justify-content: center; align-items: center; height: 100vh; margin: 0; }}
        .login-container {{ background: white; padding: 40px; border-radius: 10px; box-shadow: 0 10px 25px rgba(0,0,0,0.2); text-align: center; max-width: 400px; width: 90%; }}
        h1 {{ color: #34495e; margin-bottom: 10px; }}
        .subtitle {{ color: #7f8c8d; margin-bottom: 30px; }}
        button {{ width: 100%; padding: 12px; font-size: 16px; background-color: #4285f4; color: white; border: none; border-radius: 5px; cursor: pointer; }}
        button:hover {{ background-color: #3367d6; }}
        .error {{ color: #e74c3c; margin-top: 15px; display: none; }}
    </style>
    <script src="https://www.gstatic.com/firebasejs/10.12.2/firebase-app-compat.js"></script>
    <script src="https://www.gstatic.com/firebasejs/10.12.2/firebase-auth-compat.js"></script>
</head>
<body>
    <div class="login-container">
        <h1>🔒 Trading Dashboard</h1>
        <p class="subtitle">Sign in with your authorised operator account</p>
        <button id="googleSignIn" type="button">Sign in with Google</button>
        <div class="error" id="errorMsg"></div>
    </div>
    <script>
        const FIREBASE_CONFIG = {config_json};
        firebase.initializeApp(FIREBASE_CONFIG);

        function showError(message) {{
            const errorMsg = document.getElementById('errorMsg');
            errorMsg.textContent = message;
            errorMsg.style.display = 'block';
        }}

        async function exchangeIdToken(user) {{
            const idToken = await user.getIdToken();
            const response = await fetch('/api/auth/session', {{
                method: 'POST',
                headers: {{ 'Content-Type': 'application/json' }},
                credentials: 'same-origin',
                body: JSON.stringify({{ id_token: idToken }})
            }});
            if (response.ok) {{
                window.location.href = '/dashboard';
                return;
            }}
            let detail = 'Sign-in was rejected.';
            try {{ detail = (await response.json()).detail || detail; }} catch (e) {{}}
            showError('❌ ' + detail);
        }}

        document.getElementById('googleSignIn').addEventListener('click', async () => {{
            const provider = new firebase.auth.GoogleAuthProvider();
            try {{
                const result = await firebase.auth().signInWithPopup(provider);
                await exchangeIdToken(result.user);
            }} catch (e) {{
                if (e && e.code === 'auth/popup-closed-by-user') {{
                    showError('❌ Sign-in popup was closed. Try again.');
                    return;
                }}
                if (e && e.code === 'auth/cancelled-popup-request') {{
                    showError('❌ Sign-in was already in progress. Try again.');
                    return;
                }}
                await firebase.auth().signInWithRedirect(provider);
            }}
        }});

        firebase.auth().getRedirectResult().then(async (result) => {{
            if (result && result.user) {{
                await exchangeIdToken(result.user);
            }}
        }}).catch((e) => {{
            showError('❌ Sign-in failed' + (e && e.code ? ' (' + e.code + ')' : '') + '. Try again.');
        }});
    </script>
</body>
</html>"""



def _cookie_csrf_rejected(request: Request) -> bool:
    """CSRF guard for cookie-authenticated state-changing requests.

    Sessions ride in a cookie, so a cross-site page could otherwise ride
    them too. ``SameSite=lax`` already withholds the cookie from
    cross-site POSTs; this adds an Origin check for mutating requests
    that do carry the cookie: when the browser sends an Origin it must
    be a first-party origin. Requests without an Origin are not browser
    CSRF (non-browser clients holding the cookie are the operator or a
    test harness, not a forged form), and machine clients authenticate
    with ``X-API-Key`` rather than the cookie, so they never reach here.
    """
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return False
    origin = request.headers.get("origin")
    if not origin:
        return False
    return origin.rstrip("/") not in configured_origins()


# Middleware to check for a valid dashboard session
@app.middleware("http")
async def check_access_code(request: Request, call_next):
    """Require a valid session (or machine credential) outside exemptions"""

    # Skip authentication only for static files, the authentication endpoint,
    # health check, and token-checked machine writes. Audit H-3: the former
    # GET exemptions (bot-configs, bot-params, historical-bars, logs,
    # option-events, current-profile, verify-flatness) let any unauthenticated
    # caller read live trading state and trigger IB Gateway queries through
    # the API-key proxy; all frontend callers are post-auth and send the
    # session cookie, so they now require a session or the machine API key.
    if (request.url.path.startswith("/static") or
        request.url.path == "/api/auth/session" or
        request.url.path == "/logout" or
        request.url.path == "/api/health" or
        request.url.path in MACHINE_WRITE_PATHS or  # Allow bot-internal writes (see MACHINE_WRITE_PATHS)
        request.url.path in SENTINEL_INTERNAL_PATHS or  # Token-checked in the handler (bots#214)
        (request.method in ("OPTIONS",))):  # Allow CORS preflight
        # Health checks and token-checked machine writes pass without a session.
        # Learning-candidates endpoints are NOT bypassed (Phase 4): they require a browser session.
        return await call_next(request)

    # Machine / API client authorization via BOT_CONTROL_API_KEY
    api_key = request.headers.get("X-API-Key")
    if api_key and BOT_CONTROL_API_KEY and hmac.compare_digest(api_key.strip(), BOT_CONTROL_API_KEY.strip()):
        return await call_next(request)

    # Check if session cookie exists
    session_id = request.cookies.get("dashboard_session")

    # If session exists, check if valid (first check local cache, then Firestore if missing)
    if session_id:
        # Check local cache first
        if session_id in authenticated_sessions:
            session_expiry = _as_naive_local(authenticated_sessions[session_id])
            if session_expiry and session_expiry > _now_naive():
                # Session still valid - allow access
                if _cookie_csrf_rejected(request):
                    return JSONResponse(status_code=403, content={"detail": "Cross-origin request rejected"})
                print(f"Valid session (cache): {session_id[:10]}... for path: {request.url.path}")
                return await call_next(request)
            else:
                # Session expired, remove it
                print(f"Session expired: {session_id[:10]}...")
                authenticated_sessions.pop(session_id, None)
                # Also delete from Firestore
                try:
                    sessions_ref.document(session_id).delete()
                except Exception as e:
                    print(f"Error deleting expired session from Firestore: {e}")
        else:
            # Not in local cache, check Firestore (might have been created by another instance)
            try:
                session_doc = sessions_ref.document(session_id).get()
                if session_doc.exists:
                    session_data = session_doc.to_dict()
                    session_expiry = _as_naive_local(session_data.get('expiry'))
                    if session_expiry and session_expiry > _now_naive():
                        # Valid session from Firestore, add to local cache
                        authenticated_sessions[session_id] = session_expiry
                        if _cookie_csrf_rejected(request):
                            return JSONResponse(status_code=403, content={"detail": "Cross-origin request rejected"})
                        print(f"Valid session (Firestore): {session_id[:10]}... for path: {request.url.path}")
                        return await call_next(request)
            except Exception as e:
                print(f"Error checking session in Firestore: {e}")

        print(f"No valid session for path: {request.url.path}, cookie: {session_id[:10]}...")

    # If trying to access main page or dashboard without auth, show login
    if (
        request.url.path in [
            "/", "/dashboard", "/bot-focus", "/nvda-focus", "/pnl-reporting",
            "/learning-review", "/governance-review", "/audit", "/audit-review",
            "/agent-efficiency",
        ]
        or request.url.path.startswith("/bot/")
    ):
        return HTMLResponse(content=get_login_page(), status_code=200)

    # For API endpoints without auth, return 401 (any method: GET/DELETE/POST/PUT)
    if request.url.path.startswith("/api"):
        return JSONResponse(
            status_code=401,
            content={"detail": "Authentication required"}
        )

    return await call_next(request)

# Enable CORS for explicit first-party origins only. A credentialed wildcard
# would let any site that can reach the dashboard make cookie-bearing calls.
app.add_middleware(
    CORSMiddleware,
    allow_origins=configured_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

# Get the directory paths
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
TEMPLATES_DIR = os.path.join(BASE_DIR, "templates")

# Mount static files
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# Data Models
class Trade(BaseModel):
    """Trade record model with bot identification and metadata."""
    referencePriceBefore: float
    entryPrice: float
    referencePriceAfter: float
    exitPrice: float
    timestamp: str  # ISO format datetime
    profitLoss: float  # Net P/L in USD
    botId: Optional[int] = None  # Bot ID (e.g., 1=NVDA, 2=MSFT - dynamically assigned)
    botName: Optional[str] = None  # Bot name for display
    bucketType: Optional[str] = None  # "Upward" (long) or "Downward" (short)
    pnl_sync: Optional[Dict] = None  # Real-time P&L reconciliation with IBKR
    validation: Optional[Dict] = None  # P&L validation data

    # Trading Mode Tracking (v5.0.0) - Distinguishes paper vs live trades for dashboard filtering
    # Optional with "paper" default ensures backward compatibility with existing trades in Firestore
    # Literal type validation prevents invalid values (only "paper" or "live" allowed)
    # Values: "paper" (simulated trading) or "live" (real money)
    trading_mode: Optional[Literal["paper", "live"]] = "paper"

class PnLBotData(BaseModel):
    trades: int
    pnl: float

class PnLPeriod(BaseModel):
    bot1: PnLBotData
    bot2: PnLBotData
    total: PnLBotData

class PnLStatement(BaseModel):
    day: PnLPeriod
    week: PnLPeriod
    month: PnLPeriod

# In-memory data storage with Firestore persistence
class DashboardData:
    def __init__(self):
        print("Initializing DashboardData...")
        try:
            # Initialize Firestore client (uses default project from Cloud Run environment)
            self.db = firestore.Client()
            print("Firestore client initialized")

            # Collections
            self.bot_data_ref = self.db.collection('bot_overview')
            self.trades_ref = self.db.collection('trades')
            self.logs_ref = self.db.collection('bot_logs')
            self.stock_picks_ref = self.db.collection('stock_picks')  # StockPicker integration
            self.execution_metrics_ref = self.db.collection('execution_metrics')
            self.execution_orders_ref = self.db.collection('execution_orders')

            # Load data from Firestore on startup
            self.bot_data = self._load_bot_data()
            self.trades = self._load_trades()
            self.logs = self._load_logs()

            print(f"Loaded {len(self.trades)} trades and {len(self.bot_data)} bots")
        except Exception as e:
            print(f"ERROR initializing DashboardData: {e}")
            # Initialize with empty/mock data if Firestore fails (e.g. CI / offline test environments)
            from unittest.mock import MagicMock
            self.db = MagicMock()
            self.bot_data_ref = self.db.collection('bot_overview')
            self.trades_ref = self.db.collection('trades')
            self.logs_ref = self.db.collection('bot_logs')
            self.stock_picks_ref = self.db.collection('stock_picks')
            self.execution_metrics_ref = self.db.collection('execution_metrics')
            self.execution_orders_ref = self.db.collection('execution_orders')
            self.bot_data = {}
            self.trades = []
            self.logs = {}

    def _load_bot_data(self) -> Dict:
        """Load bot overview data from Firestore"""
        try:
            doc = self.bot_data_ref.document('current').get()
            if doc.exists:
                return doc.to_dict().get('data', {})
        except Exception as e:
            print(f"Error loading bot data from Firestore: {e}")
        return {}


    def _load_trades(self, limit: int = 25) -> List[Dict]:
        """Load trades from Firestore

        Args:
            limit: Number of trades to load (default 25 for display)
        """
        try:
            trades_query = self.trades_ref.order_by('timestamp', direction=firestore.Query.DESCENDING).limit(limit)
            trades = []
            for doc in trades_query.stream():
                trade = doc.to_dict()

                # Attach doc ID if available
                doc_id_val = getattr(doc, 'id', None)
                if doc_id_val and isinstance(doc_id_val, str):
                    trade['id'] = doc_id_val
                    trade['doc_id'] = doc_id_val

                # Ensure trade_id is available at top level
                if 'trade_id' not in trade and 'analysis_metadata' in trade and isinstance(trade.get('analysis_metadata'), dict):
                    trade['trade_id'] = trade['analysis_metadata'].get('trade_id')

                # Normalize entryOrderId like _parse_trade_doc (snake_case /
                # metadata fallbacks; legitimately null on some legs) so
                # every trade-history consumer sees one shape.
                _meta = trade.get('analysis_metadata') if isinstance(trade.get('analysis_metadata'), dict) else {}
                _entry_order_id = trade.get('entryOrderId')
                if _entry_order_id is None or _entry_order_id == '':
                    _entry_order_id = trade.get('entry_order_id')
                if _entry_order_id is None or _entry_order_id == '':
                    _entry_order_id = _meta.get('entry_order_id', _meta.get('entryOrderId'))
                trade['entryOrderId'] = _entry_order_id

                # Filter out test trades (TEST, TESTBOT symbols)
                # Check both 'symbol' and 'botName' fields (tests use botName)
                symbol = trade.get('symbol', '').upper()
                bot_name = trade.get('botName', '').upper()
                if symbol in ('TEST', 'TESTBOT') or bot_name in ('TEST', 'TESTBOT'):
                    continue  # Skip test trades

                # Map sequence fields to seqNum for frontend compatibility
                # Prioritize sequence_display (new MMXXXX format), fallback to sequence_number (old format)
                if 'sequence_display' in trade:
                    trade['seqNum'] = trade['sequence_display']
                elif 'sequence_number' in trade:
                    trade['seqNum'] = trade['sequence_number']
                elif 'seqNum' not in trade:
                    trade['seqNum'] = '?'  # Fallback for old trades
                trades.append(trade)
            return trades
        except Exception as e:
            print(f"Error loading trades from Firestore: {e}")
            return []

    def _load_execution_metrics(
        self, limit: int = 500, start_ts: Optional[str] = None
    ) -> List[Dict]:
        """Load execution metrics snapshots or records from Firestore if collection exists.

        When ``start_ts`` is given the window is sampled *stratified by time*
        (20 buckets across [start_ts, now], newest docs per bucket) instead of
        taking the newest ``limit`` documents overall. Bots flush an interval
        document every few minutes per bot (~1,200/day fleet-wide), so a
        newest-N query silently collapses any period window to the most
        recent hours — the machinery/order metrics then describe only the
        last hour or so while labelled YTD/1M. Stratification spreads the
        same read budget across the whole window. The actual span of the
        returned documents is reported back through the machinery report.
        """
        try:
            if not hasattr(self, 'execution_metrics_ref') or self.execution_metrics_ref is None:
                return []
            docs = None
            if start_ts:
                try:
                    docs = self._load_execution_metrics_stratified(limit, start_ts)
                except Exception:
                    docs = None
            if docs is None:
                try:
                    docs = list(self.execution_metrics_ref.order_by('ts', direction=firestore.Query.DESCENDING).limit(limit).stream())
                except Exception:
                    try:
                        docs = list(self.execution_metrics_ref.order_by('timestamp', direction=firestore.Query.DESCENDING).limit(limit).stream())
                    except Exception:
                        docs = list(self.execution_metrics_ref.limit(limit).stream())
            results = [doc.to_dict() for doc in docs if doc.exists]
            results.sort(key=lambda d: str(d.get("ts") or d.get("timestamp") or ""), reverse=True)
            return results
        except Exception as e:
            logger.debug(f"Execution metrics not available in Firestore: {e}")
            return []

    def _load_execution_metrics_stratified(self, limit: int, start_ts: str) -> Optional[List]:
        """Newest docs per time bucket across [start_ts, now], de-duplicated.

        Returns ``None`` when the window cannot be parsed (caller falls back
        to the legacy newest-N query). Bucket boundaries are formatted to the
        same ``...Z`` string shape the bots write, so lexicographic Firestore
        range comparisons align.
        """
        start_raw = str(start_ts).replace("Z", "+00:00")
        try:
            start_dt = datetime.fromisoformat(start_raw)
        except ValueError:
            return None
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=timezone.utc)
        now_dt = datetime.now(timezone.utc)
        if now_dt <= start_dt:
            now_dt = start_dt + timedelta(hours=1)
        bucket_count = 20
        per_bucket = max(1, -(-int(limit) // bucket_count))
        span = now_dt - start_dt

        def _load_bucket(idx: int) -> List:
            b_start = start_dt + span * idx / bucket_count
            b_end = start_dt + span * (idx + 1) / bucket_count
            return list(
                self.execution_metrics_ref.where('ts', '>=', b_start.strftime("%Y-%m-%dT%H:%M:%SZ"))
                .where('ts', '<', b_end.strftime("%Y-%m-%dT%H:%M:%SZ"))
                .order_by('ts', direction=firestore.Query.DESCENDING)
                .limit(per_bucket)
                .stream()
            )

        # Buckets are independent reads; run them concurrently so stratification
        # does not multiply cold-load latency by the bucket count.
        import concurrent.futures

        seen_ids = set()
        docs: List = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
            for bucket_docs in executor.map(_load_bucket, range(bucket_count)):
                for doc in bucket_docs:
                    doc_id = getattr(doc, "id", None)
                    dedup_key = doc_id if doc_id is not None else id(doc)
                    if dedup_key in seen_ids:
                        continue
                    seen_ids.add(dedup_key)
                    docs.append(doc)
        return docs

    def _load_execution_orders(
        self, limit: int = 500, start_ts: Optional[str] = None
    ) -> List[Dict]:
        """Load standalone per-order records (``execution_orders`` collection).

        One document per order (written by the bots' metrics transport), so a
        timestamp-filtered newest-N query genuinely covers the requested
        period — unlike orders embedded in interval snapshots.
        """
        try:
            ref = getattr(self, 'execution_orders_ref', None)
            if ref is None:
                return []
            try:
                if start_ts:
                    docs = list(
                        ref.where('ts', '>=', start_ts)
                        .order_by('ts', direction=firestore.Query.DESCENDING)
                        .limit(limit)
                        .stream()
                    )
                else:
                    docs = list(
                        ref.order_by('ts', direction=firestore.Query.DESCENDING)
                        .limit(limit)
                        .stream()
                    )
            except Exception:
                return []
            results = [doc.to_dict() for doc in docs if doc.exists]
            results.sort(key=lambda d: str(d.get("ts") or d.get("timestamp") or ""), reverse=True)
            return results
        except Exception as e:
            logger.debug(f"Execution orders not available in Firestore: {e}")
            return []

    def _load_logs(self) -> Dict:
        """Load bot logs from Firestore (last 15 lines per bot)"""
        logs = {}
        try:
            for doc in self.logs_ref.stream():
                bot_id = doc.id
                log_data = doc.to_dict()
                logs[bot_id] = log_data.get('lines', [])[-15:]
        except Exception as e:
            print(f"Error loading logs from Firestore: {e}")
        return logs

    def _save_logs(self, bot_id: str, log_lines: List[str]):
        """Save bot logs to Firestore"""
        try:
            self.logs_ref.document(str(bot_id)).set({
                'lines': log_lines[-15:],  # Keep only last 15 lines
                'updated_at': firestore.SERVER_TIMESTAMP
            })
        except Exception as e:
            print(f"Error saving logs for bot {bot_id} to Firestore: {e}")


    def calculate_pnl(self) -> Dict:
        """
        Calculate P&L from trade history for current periods.
        Note: v1.2.0+ calculates P&L client-side for date selector support.
        This endpoint remains for backward compatibility but is not used by the frontend.
        """
        now = datetime.now()
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        week_start = day_start - timedelta(days=day_start.weekday())
        month_start = day_start.replace(day=1)

        # Initialize P/L structure
        pnl = {
            "day": {"bot1": {"trades": 0, "pnl": 0.0}, "bot2": {"trades": 0, "pnl": 0.0}, "total": {"trades": 0, "pnl": 0.0}},
            "week": {"bot1": {"trades": 0, "pnl": 0.0}, "bot2": {"trades": 0, "pnl": 0.0}, "total": {"trades": 0, "pnl": 0.0}},
            "month": {"bot1": {"trades": 0, "pnl": 0.0}, "bot2": {"trades": 0, "pnl": 0.0}, "total": {"trades": 0, "pnl": 0.0}}
        }

        # Process each trade
        for trade in self.trades:
            try:
                trade_time = datetime.fromisoformat(trade["timestamp"].replace('Z', '+00:00')).replace(tzinfo=None)
                bot_id = trade.get("botId", 1)  # Default to bot1 if not specified
                bot_key = f"bot{bot_id}"
                pnl_value = trade.get("profitLoss", 0.0)

                # Day P/L
                if trade_time >= day_start:
                    pnl["day"][bot_key]["trades"] += 1
                    pnl["day"][bot_key]["pnl"] += pnl_value
                    pnl["day"]["total"]["trades"] += 1
                    pnl["day"]["total"]["pnl"] += pnl_value

                # Week P/L
                if trade_time >= week_start:
                    pnl["week"][bot_key]["trades"] += 1
                    pnl["week"][bot_key]["pnl"] += pnl_value
                    pnl["week"]["total"]["trades"] += 1
                    pnl["week"]["total"]["pnl"] += pnl_value

                # Month P/L
                if trade_time >= month_start:
                    pnl["month"][bot_key]["trades"] += 1
                    pnl["month"][bot_key]["pnl"] += pnl_value
                    pnl["month"]["total"]["trades"] += 1
                    pnl["month"]["total"]["pnl"] += pnl_value

            except Exception as e:
                print(f"Error processing trade: {e}")
                continue

        # Round all P/L values to 2 decimal places
        for period in ["day", "week", "month"]:
            for key in ["bot1", "bot2", "total"]:
                pnl[period][key]["pnl"] = round(pnl[period][key]["pnl"], 2)

        return pnl

    def get_pnl_data(self) -> Dict:
        """Alias for calculate_pnl for backward compatibility."""
        return self.calculate_pnl()

# Initialize dashboard data
dashboard_data = DashboardData()

# Initialize Firestore sessions collection
sessions_ref = dashboard_data.db.collection('dashboard_sessions') if getattr(dashboard_data, 'db', None) is not None else None

# Load existing sessions from Firestore on startup
def load_sessions_from_firestore():
    """Load valid sessions from Firestore on startup"""
    # Note: authenticated_sessions is a module-level dict, no 'global' needed for dict modification
    try:
        now = _now_naive()
        expired_ids = []
        for doc in sessions_ref.stream():
            session_data = doc.to_dict()
            expiry = _as_naive_local(session_data.get('expiry'))
            if expiry and expiry > now:
                authenticated_sessions[doc.id] = expiry
            elif expiry:
                expired_ids.append(doc.id)
        print(f"Loaded {len(authenticated_sessions)} active sessions from Firestore")
        # Purge expired session docs opportunistically so the collection
        # does not accumulate dead sessions (with operator emails) forever.
        for expired_id in expired_ids:
            try:
                sessions_ref.document(expired_id).delete()
            except Exception as e:
                print(f"Error purging expired session {expired_id[:10]}...: {e}")
        if expired_ids:
            print(f"Purged {len(expired_ids)} expired sessions from Firestore")
    except Exception as e:
        print(f"Error loading sessions from Firestore: {e}")

load_sessions_from_firestore()

# API Endpoints

def _issue_dashboard_session(request: Request, session_fields: Optional[Dict] = None):
    """Create a 24h dashboard session (memory + Firestore) and its cookie.

    Records the Firebase uid/email/provider for audit (the deleted TOTP
    shared-secret path could not attribute sessions to an operator).
    """
    session_id = secrets.token_urlsafe(32)
    # Kept on the same naive-time basis as every other session datetime
    # so comparisons via _as_naive_local() stay consistent.
    expiry_time = _now_naive() + timedelta(hours=24)

    # Store session in memory (expires in 24 hours)
    authenticated_sessions[session_id] = expiry_time

    # Also persist to Firestore so it survives container restarts
    session_doc = {
        'expiry': expiry_time,
        'created_at': firestore.SERVER_TIMESTAMP,
    }
    if session_fields:
        session_doc.update(session_fields)
    try:
        sessions_ref.document(session_id).set(session_doc)
    except Exception as e:
        print(f"Error saving session to Firestore: {e}")

    print(f"User authenticated with session: {session_id[:10]}...")

    # Create response with session cookie
    response = Response(content=json.dumps({"status": "success"}), media_type="application/json")
    is_secure = (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto") == "https"
        or bool(os.environ.get("K_SERVICE"))
    )
    response.set_cookie(
        key="dashboard_session",
        value=session_id,
        max_age=86400,  # 24 hours
        httponly=True,
        secure=is_secure,
        samesite="lax"  # Allow cookie to be sent with same-site requests
    )
    return response


@app.post("/api/auth/session")
@limiter.limit("10/minute")
async def firebase_session(request: Request):
    """Exchange a verified Firebase ID token for a dashboard session cookie.

    A valid token alone is not enough: the account's verified email must
    be on the authorised-operator allowlist (Secret Manager-sourced env
    var, see firebase_auth.py), otherwise anyone with a Google account
    could sign in. Every failure mode fails closed with a generic
    message; configuration problems answer 503, never a session.
    """
    # A Firebase ID token is ~1 KB; anything far larger is malformed or
    # abusive — reject before parsing instead of buffering unbounded input.
    content_length = int(request.headers.get("content-length") or 0)
    if content_length > 16384:
        raise HTTPException(status_code=413, detail="Request too large")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    id_token = body.get("id_token", "")
    if not isinstance(id_token, str) or not id_token.strip():
        raise HTTPException(status_code=401, detail="Invalid sign-in token")

    allowlist = firebase_auth.authorized_emails_from_env()
    if not allowlist:
        print("Firebase sign-in rejected: DASHBOARD_AUTHORIZED_EMAILS is not "
              "configured; failing closed.")
        raise HTTPException(status_code=503, detail="Sign-in is not configured")
    raw_entries = [e.strip() for e in
                   os.environ.get(firebase_auth.AUTHORIZED_EMAILS_ENV, "").split(",")
                   if e.strip()]
    if len(raw_entries) > len(allowlist):
        print(f"Firebase allowlist: ignored {len(raw_entries) - len(allowlist)} "
              "malformed/duplicate entries (entries without '@' are dropped)")

    try:
        claims = firebase_auth.verify_id_token(id_token.strip())
    except firebase_auth.FirebaseNotConfigured as e:
        print(f"Firebase sign-in unavailable: {e}")
        raise HTTPException(status_code=503, detail="Sign-in is not configured")
    except Exception as e:
        # Log the SDK error code/class (never the token itself): a generic
        # 401 to the caller hides expired-token vs permission vs audience
        # failures from the operator trying to diagnose a sign-in.
        print(f"Firebase ID token verification failed: "
              f"{type(e).__name__}: {getattr(e, 'code', None) or e}")
        raise HTTPException(status_code=401, detail="Invalid sign-in token")

    if not firebase_auth.is_authorised(claims, allowlist):
        print(f"Firebase sign-in denied for non-authorised account: "
              f"{firebase_auth.claims_email(claims) or '<no-email>'}")
        raise HTTPException(status_code=403, detail="Account not authorised")

    uid = str(claims.get("uid") or claims.get("sub") or "")
    if not uid:
        # A genuine Firebase ID token always carries a uid; without one we
        # cannot attribute or revoke the session, so fail closed.
        print("Firebase sign-in rejected: verified token carries no uid")
        raise HTTPException(status_code=401, detail="Invalid sign-in token")

    return _issue_dashboard_session(request, {
        'auth_provider': 'firebase',
        'uid': uid,
        'email': firebase_auth.claims_email(claims),
    })


@app.post("/logout")
async def logout(request: Request):
    """End the caller's dashboard session and revoke its Firebase tokens.

    Idempotent: logging out without a (valid) session still clears the
    cookie and succeeds, so a stale cookie can always be shed.
    """
    if _cookie_csrf_rejected(request):
        return JSONResponse(status_code=403, content={"detail": "Cross-origin request rejected"})
    session_id = request.cookies.get("dashboard_session")
    firebase_uid = ""
    if session_id:
        authenticated_sessions.pop(session_id, None)
        if sessions_ref is not None:
            try:
                session_doc = sessions_ref.document(session_id).get()
                if session_doc.exists:
                    firebase_uid = str((session_doc.to_dict() or {}).get('uid') or "")
                sessions_ref.document(session_id).delete()
                if firebase_uid:
                    # Revoke this operator's OTHER dashboard sessions too:
                    # refresh-token revocation alone leaves cookie sessions
                    # minted earlier valid until their 24h expiry.
                    others = sessions_ref.where(
                        filter=firestore.FieldFilter('uid', '==', firebase_uid)
                    ).stream()
                    for other in others:
                        if other.id == session_id:
                            continue
                        authenticated_sessions.pop(other.id, None)
                        sessions_ref.document(other.id).delete()
            except Exception as e:
                print(f"Error deleting session on logout: {e}")
    if firebase_uid:
        try:
            firebase_auth.revoke_refresh_tokens(firebase_uid)
        except Exception as e:
            print(f"Error revoking Firebase refresh tokens on logout: {e}")

    response = Response(
        content=json.dumps({"status": "logged_out"}), media_type="application/json"
    )
    response.delete_cookie(
        "dashboard_session", path="/", httponly=True, samesite="lax"
    )
    return response

@app.get("/", response_class=HTMLResponse)
async def root():
    """Login page (handled by middleware)"""
    # This will be intercepted by middleware
    pass

@app.get("/dashboard", response_class=HTMLResponse)
@app.get("/bot-focus", response_class=HTMLResponse)
@app.get("/nvda-focus", response_class=HTMLResponse)
async def bot_focus():
    """
    Serve the Bot Focus single-bot dashboard page (symbol-agnostic)

    Accessible via:
    - /bot-focus (primary route)
    - /dashboard (legacy alias)
    - /nvda-focus (legacy alias)
    """
    bot_focus_path = os.path.join(TEMPLATES_DIR, "bot_focus.html")
    try:
        return FileResponse(bot_focus_path)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Bot Focus dashboard not found")

@app.get("/bot/{bot_id}")
async def bot_legacy_redirect(bot_id: str):
    """
    Redirect legacy /bot/{bot_id} (e.g. /bot/3 or /bot/iwm_sma) to /bot-focus?bot={bot_id}
    """
    return RedirectResponse(url=f"/bot-focus?bot={bot_id}", status_code=302)

@app.get("/pnl-reporting", response_class=HTMLResponse)
async def pnl_reporting():
    """Serve the P&L Reporting page"""
    pnl_path = os.path.join(TEMPLATES_DIR, "index.html")
    try:
        return FileResponse(pnl_path)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="P&L Reporting page not found")

# ---------------------------------------------------------------------------
# Performance feature helpers
# ---------------------------------------------------------------------------
# The trade-history query is capped at 500 docs, so requesting the maximum
# window simply returns the most recent 500 trades while allowing long-horizon
# periods (ALL / 1Y) to reach further back than the default 365-day window.
PERFORMANCE_HISTORY_LOOKBACK_DAYS = 3650

# Benchmark price series cache: {key: {"data": Optional[List[float]], "timestamp": datetime}}
_benchmark_series_cache: Dict[str, Any] = {}
# Parallel close dates for the cached series (same key), populated only when
# the primary fetch yields a usable date index. Lets the performance engine
# trim the benchmark to the traded window; absent/stale dates degrade to the
# legacy full-period comparison instead of failing.
_benchmark_series_dates_cache: Dict[str, Any] = {}
_benchmark_series_lock = Lock()
BENCHMARK_SERIES_TTL_SECONDS = 900  # 15 minutes for valid series
BENCHMARK_FAILURE_TTL_SECONDS = 300  # Failed fetches are slow (provider timeouts); don't retry every poll tick


def _period_lookback_days(period: str) -> int:
    """Map a dashboard period identifier to a calendar-day lookback window."""
    return {
        "1D": 2,
        "1W": 8,
        "1M": 31,
        "QTD": 95,
        "YTD": 370,
        "1Y": 370,
        "ALL": PERFORMANCE_HISTORY_LOOKBACK_DAYS,
    }.get((period or "").upper(), 370)


def _fetch_benchmark_closes_fallback(
    symbol: str, start: datetime, end: datetime, dates_out: Optional[List[Any]] = None
) -> Optional[List[float]]:
    """Fallback daily close fetcher when yfinance is rate-limited or blocked.

    Tries Yahoo Finance's public v8 chart endpoint first, then Stooq daily CSV.
    Returns None if all providers fail or the symbol is malformed. When
    ``dates_out`` is given, the per-close trading dates are appended to it
    (only on a fully date-aligned result) so callers can window the series.
    """
    import requests

    sym_upper = (symbol or "").upper().strip()
    if not re.fullmatch(r"[A-Z0-9.\-^]{1,12}", sym_upper):
        return None

    headers = {"User-Agent": "Mozilla/5.0 (compatible; TradingBotDashboard/2.0)"}
    start_utc = start.replace(tzinfo=timezone.utc) if start.tzinfo is None else start
    end_utc = end.replace(tzinfo=timezone.utc) if end.tzinfo is None else end
    p1 = int(start_utc.timestamp())
    p2 = int((end_utc + timedelta(days=1)).timestamp())

    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        try:
            url = f"https://{host}/v8/finance/chart/{sym_upper}"
            resp = requests.get(
                url,
                params={"period1": p1, "period2": p2, "interval": "1d"},
                headers=headers,
                timeout=4,
            )
            if resp.status_code != 200:
                continue
            payload = resp.json()
            result = ((payload.get("chart") or {}).get("result") or [None])[0]
            if not isinstance(result, dict):
                continue
            indicators = result.get("indicators") or {}
            quote_list = indicators.get("quote") or []
            raw_closes = quote_list[0].get("close") if quote_list and isinstance(quote_list[0], dict) else None
            if not raw_closes:
                adj_list = indicators.get("adjclose") or []
                raw_closes = adj_list[0].get("adjclose") if adj_list and isinstance(adj_list[0], dict) else None
            if raw_closes:
                closes = []
                ychart_dates = []
                timestamps = result.get("timestamp") or []
                for i, c in enumerate(raw_closes):
                    try:
                        value = float(c)
                    except (TypeError, ValueError):
                        continue
                    if value == value and value > 0:
                        closes.append(value)
                        try:
                            ychart_dates.append(
                                datetime.fromtimestamp(int(timestamps[i]), tz=timezone.utc).date()
                                if i < len(timestamps) else None
                            )
                        except (TypeError, ValueError, OSError, OverflowError):
                            ychart_dates.append(None)
                if len(closes) >= 2:
                    if dates_out is not None and len(ychart_dates) == len(closes) and all(d is not None for d in ychart_dates):
                        dates_out.extend(ychart_dates)
                    return closes
        except Exception as e:
            logger.debug(f"Yahoo chart fallback failed on {host} for {sym_upper}: {e}")

    try:
        stooq_sym = f"{sym_upper.lower()}.us"
        resp = requests.get(
            "https://stooq.com/q/d/l/",
            params={
                "s": stooq_sym,
                "d1": start_utc.strftime("%Y%m%d"),
                "d2": end_utc.strftime("%Y%m%d"),
                "i": "d",
            },
            headers=headers,
            timeout=4,
        )
        if resp.status_code == 200 and resp.text:
            lines = [ln.strip() for ln in resp.text.splitlines() if ln.strip()]
            if len(lines) >= 3 and lines[0].lower().startswith("date,"):
                cols = [c.strip().lower() for c in lines[0].split(",")]
                if "close" in cols and "date" in cols:
                    date_idx = cols.index("date")
                    close_idx = cols.index("close")
                    rows = []
                    for line in lines[1:]:
                        parts = line.split(",")
                        if len(parts) <= max(date_idx, close_idx):
                            continue
                        try:
                            val = float(parts[close_idx])
                            if val == val and val > 0:
                                rows.append((parts[date_idx].strip(), val))
                        except (TypeError, ValueError):
                            continue
                    rows.sort(key=lambda r: r[0])
                    if len(rows) >= 2:
                        if dates_out is not None:
                            try:
                                dates_out.extend(date.fromisoformat(r[0]) for r in rows)
                            except (TypeError, ValueError):
                                pass
                        return [r[1] for r in rows]
    except Exception as e:
        logger.debug(f"Stooq fallback failed for {sym_upper}: {e}")

    return None


def _fetch_benchmark_price_series(
    symbol: str, period: str, now: Optional[datetime] = None
) -> Optional[List[float]]:
    """
    Fetch a daily close price series for a benchmark symbol so the engine can
    compute *real* buy-and-hold drawdown and volatility.

    Returns None on any failure - the engine treats missing benchmark data as
    "unavailable" rather than inventing values. Valid series are cached for
    15 minutes; failed fetches use a longer failure TTL so a blocked provider
    cannot stall every poll. The yfinance call is time-boxed (it accepts no
    timeout of its own and previously hung cold page loads indefinitely).
    """
    key = f"{symbol.upper()}_{period.upper()}"
    now = now or datetime.now(timezone.utc)
    with _benchmark_series_lock:
        entry = _benchmark_series_cache.get(key)
        if entry:
            ttl = BENCHMARK_SERIES_TTL_SECONDS if entry["data"] is not None else BENCHMARK_FAILURE_TTL_SECONDS
            if (now - entry["timestamp"]).total_seconds() < ttl:
                return entry["data"]

    series: Optional[List[float]] = None
    fetched_dates: Optional[List[Any]] = None
    start = now - timedelta(days=_period_lookback_days(period) + 5)
    try:
        import concurrent.futures

        import yfinance as yf

        def _yf_history():
            return yf.Ticker(symbol).history(
                start=start.strftime("%Y-%m-%d"),
                end=(now + timedelta(days=1)).strftime("%Y-%m-%d"),
                interval="1d",
            )

        _yf_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            hist = _yf_executor.submit(_yf_history).result(timeout=10)
        finally:
            _yf_executor.shutdown(wait=False)
        if hist is not None and not hist.empty:
            # Filter out NaN/invalid closes, keeping dates aligned per close.
            # The date index is best-effort: histories without one degrade to
            # closes-only (no window trimming) rather than failing the fetch.
            try:
                _raw_index = getattr(hist, "index", None)
                index = list(_raw_index) if _raw_index is not None else []
            except Exception:
                index = []
            closes: List[float] = []
            dates: List[Any] = []
            for pos, close in enumerate(hist["Close"].tolist()):
                try:
                    value = float(close)
                except (TypeError, ValueError):
                    continue
                if value == value and value > 0:
                    closes.append(value)
                    idx = index[pos] if pos < len(index) else None
                    try:
                        dates.append(idx.date() if idx is not None and hasattr(idx, "date") else None)
                    except (AttributeError, TypeError, ValueError):
                        dates.append(None)
            if len(closes) >= 2:
                series = closes
                if len(dates) == len(closes) and all(d is not None for d in dates):
                    fetched_dates = dates
    except Exception as e:
        logger.warning(f"Benchmark price series fetch failed for {symbol}: {e}")

    if series is None and not os.environ.get("PYTEST_CURRENT_TEST"):
        _fallback_dates: List[Any] = []
        series = _fetch_benchmark_closes_fallback(symbol, start, now, _fallback_dates)
        if series is not None and len(_fallback_dates) == len(series):
            fetched_dates = list(_fallback_dates)

    with _benchmark_series_lock:
        _benchmark_series_cache[key] = {"data": series, "timestamp": now}
        if fetched_dates is not None and series is not None and len(fetched_dates) == len(series):
            _benchmark_series_dates_cache[key] = fetched_dates
        else:
            _benchmark_series_dates_cache.pop(key, None)
    return series


def _benchmark_series_dates_for(symbol: str, period: str, closes: Optional[List[float]]) -> Optional[List[Any]]:
    """Cached close dates for ``closes``, or ``None`` when unavailable/mismatched."""
    if not closes:
        return None
    key = f"{symbol.upper()}_{period.upper()}"
    with _benchmark_series_lock:
        dates = _benchmark_series_dates_cache.get(key)
    return dates if dates is not None and len(dates) == len(closes) else None


@app.get("/performance", response_class=HTMLResponse)
async def performance_page():
    """Serve the Trading Engine Performance & Benchmarking page"""
    perf_path = os.path.join(TEMPLATES_DIR, "performance.html")
    if not os.path.exists(perf_path):
        raise HTTPException(status_code=404, detail="Performance dashboard page not found")
    return FileResponse(
        perf_path,
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )

@app.get("/api/pnl-statement", response_model=PortfolioStatementResponse)
async def get_pnl_statement(
    period: str = "YTD",
    bot: str = "ALL",
    mode: str = "all",
    benchmark: str = "SPY",
    response: Response = None
):
    """
    Get Institutional Multi-Bot P&L Statement and Portfolio Analytics.
    Aggregates closed trades, active buckets, risk metrics, cashflow waterfall, and visual series.
    Supports filtering by period, bot, and trading mode (paper, live, or all/both).
    """
    try:
        # Load trades using existing trade history logic (lookback 365 days)
        trade_res = await get_all_trade_history(days=365, response=None)
        trades_list = trade_res.get("trades", []) if isinstance(trade_res, dict) else []

        # Load bot configs (shallow-copy enriched with per-bot covered_calls so
        # strategy summaries reflect runtime flags without mutating cache)
        raw_configs = load_bot_configs().get("bots", [])
        configs = []
        for cfg in raw_configs:
            cfg_copy = dict(cfg) if isinstance(cfg, dict) else cfg
            if isinstance(cfg_copy, dict) and not isinstance(cfg_copy.get("covered_calls"), dict):
                sym = cfg_copy.get("symbol")
                if sym:
                    try:
                        params = load_bot_parameters(sym)
                        if isinstance(params, dict) and isinstance(params.get("covered_calls"), dict):
                            cfg_copy["covered_calls"] = params["covered_calls"]
                    except Exception:
                        pass
            configs.append(cfg_copy)

        # Load bot overview data
        bot_overview_raw = dashboard_data._load_bot_data() or {}

        # Load account overview if exists in Firestore
        account_overview = None
        try:
            acct_doc = dashboard_data.db.collection('account_overview').document('current').get()
            if acct_doc.exists:
                account_overview = acct_doc.to_dict()
        except Exception:
            pass

        statement = aggregate_portfolio_pnl(
            trades=trades_list,
            bot_overview_data=bot_overview_raw,
            bot_configs=configs,
            account_overview_data=account_overview,
            period=period,
            bot_scope=bot,
            mode=mode,
            benchmark_symbol=benchmark
        )


        if response:
            cache_status = "HIT" if statement.data_quality.cached else "MISS"
            response.headers["X-Cache-Status"] = f"{cache_status} (age: {statement.data_quality.cache_age_seconds}s)"

        return statement
    except Exception as e:
        logger.error(f"Error generating P&L statement: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to generate P&L statement: {str(e)}")


def _performance_trade_days_and_caps(
    period: str, now: Optional[datetime] = None
) -> tuple:
    """Return ``(trade_days, trade_row_cap, exec_limit, exec_start_ts)`` for a period.

    Scopes cold Firestore reads to the active period instead of unconditionally
    scanning 3,650 days of trades and 1,500 execution_metrics docs.
    """
    now_utc = now or datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    p = (period or "YTD").upper().strip()
    if p == "1D":
        trade_days, trade_cap, exec_limit = 2, TRADE_HISTORY_ROW_CAP, 300
    elif p == "1W":
        trade_days, trade_cap, exec_limit = 8, TRADE_HISTORY_ROW_CAP, 300
    elif p == "1M":
        trade_days, trade_cap, exec_limit = 31, TRADE_HISTORY_ROW_CAP, 600
    elif p == "QTD":
        trade_days, trade_cap, exec_limit = 95, PERFORMANCE_TRADE_HISTORY_ROW_CAP, 600
    elif p == "YTD":
        ytd_days = max(2, (now_utc.date() - now_utc.replace(month=1, day=1).date()).days + 2)
        trade_days = ytd_days
        trade_cap = PERFORMANCE_TRADE_HISTORY_ROW_CAP if ytd_days >= 90 else TRADE_HISTORY_ROW_CAP
        exec_limit = 1000
    elif p == "1Y":
        trade_days, trade_cap, exec_limit = 366, PERFORMANCE_TRADE_HISTORY_ROW_CAP, 1000
    else:  # ALL or unknown
        trade_days, trade_cap, exec_limit = PERFORMANCE_HISTORY_LOOKBACK_DAYS, PERFORMANCE_TRADE_HISTORY_ROW_CAP, 1200

    exec_start_ts = (
        None
        if p == "ALL"
        else (now_utc - timedelta(days=trade_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    return trade_days, trade_cap, exec_limit, exec_start_ts


def _clear_execution_metrics_cache() -> None:
    """Drop all cached execution_metrics snapshots."""
    with _execution_metrics_cache['lock']:
        _execution_metrics_cache['data'].clear()
        _execution_metrics_cache['timestamp'].clear()
        _execution_metrics_cache['raw_count'].clear()


def _clear_execution_orders_cache() -> None:
    """Drop all cached execution_orders (standalone per-order stream)."""
    with _execution_orders_cache['lock']:
        _execution_orders_cache['data'].clear()
        _execution_orders_cache['timestamp'].clear()


def _get_execution_orders_cached(limit: int, start_ts: Optional[str] = None) -> List[Dict]:
    """Load standalone order records with the same TTL pattern as snapshots."""
    now = datetime.now()
    cache_key = (limit, start_ts or "")
    with _execution_orders_cache['lock']:
        cached = _execution_orders_cache['data'].get(cache_key)
        cached_ts = _execution_orders_cache['timestamp'].get(cache_key)
        if cached is not None and cached_ts is not None:
            if (now - cached_ts).total_seconds() < EXECUTION_ORDERS_CACHE_TTL_SECONDS:
                return cached
    fresh = dashboard_data._load_execution_orders(limit=limit, start_ts=start_ts)
    with _execution_orders_cache['lock']:
        _execution_orders_cache['data'][cache_key] = fresh
        _execution_orders_cache['timestamp'][cache_key] = now
    return fresh


def _get_execution_metrics_cached(limit: int, start_ts: Optional[str] = None) -> List[Dict]:
    """Load execution_metrics with TTL caching, superset reuse, and delta refresh."""
    now = datetime.now()
    cache_key = (limit, start_ts or "")
    stale_data: Optional[List[Dict]] = None
    stale_raw_count = 0

    with _execution_metrics_cache['lock']:
        cached = _execution_metrics_cache['data'].get(cache_key)
        cached_ts = _execution_metrics_cache['timestamp'].get(cache_key)
        if cached is not None and cached_ts is not None:
            if (now - cached_ts).total_seconds() < EXECUTION_METRICS_CACHE_TTL_SECONDS:
                return cached
            stale_data = cached
            stale_raw_count = _execution_metrics_cache['raw_count'].get(cache_key, len(cached))

        # Reuse any fresh, non-truncated superset window (e.g. ALL or earlier start_ts)
        if stale_data is None:
            for (sup_limit, sup_start), sup_data in _execution_metrics_cache['data'].items():
                sup_ts = _execution_metrics_cache['timestamp'].get((sup_limit, sup_start))
                sup_raw = _execution_metrics_cache['raw_count'].get((sup_limit, sup_start), len(sup_data))
                if not sup_ts or (now - sup_ts).total_seconds() >= EXECUTION_METRICS_CACHE_TTL_SECONDS:
                    continue
                if sup_raw >= sup_limit:
                    continue  # truncated superset cannot guarantee full coverage
                if sup_start == "" or (start_ts and sup_start <= start_ts):
                    filtered = (
                        [
                            r for r in sup_data
                            if not (r.get("ts") or r.get("timestamp"))
                            or str(r.get("ts") or r.get("timestamp")) >= start_ts
                        ]
                        if start_ts else list(sup_data)
                    )
                    return filtered[:limit]

    # Delta refresh on TTL expiry when we already have a warm non-empty baseline
    if stale_data:
        newest_ts = max((str(r.get("ts") or r.get("timestamp") or "") for r in stale_data), default="")
        if newest_ts:
            delta = dashboard_data._load_execution_metrics(limit=min(250, limit), start_ts=newest_ts)
            if len(delta) < min(250, limit):
                merged: List[Dict] = []
                seen = set()
                for item in list(delta) + list(stale_data):
                    ts_val = str(item.get("ts") or item.get("timestamp") or "")
                    sym_val = str(item.get("symbol") or "")
                    dedup_key = (sym_val, ts_val) if ts_val else id(item)
                    if dedup_key in seen:
                        continue
                    seen.add(dedup_key)
                    if start_ts and ts_val and ts_val < start_ts:
                        continue
                    merged.append(item)
                merged.sort(key=lambda d: str(d.get("ts") or d.get("timestamp") or ""), reverse=True)
                merged = merged[:limit]
                with _execution_metrics_cache['lock']:
                    _execution_metrics_cache['data'][cache_key] = merged
                    _execution_metrics_cache['timestamp'][cache_key] = now
                    _execution_metrics_cache['raw_count'][cache_key] = (
                        limit if stale_raw_count >= limit else len(merged)
                    )
                return merged

    fresh = dashboard_data._load_execution_metrics(limit=limit, start_ts=start_ts)
    with _execution_metrics_cache['lock']:
        _execution_metrics_cache['data'][cache_key] = fresh
        _execution_metrics_cache['timestamp'][cache_key] = now
        _execution_metrics_cache['raw_count'][cache_key] = len(fresh)
    return fresh


@app.get("/api/engine-performance", response_model=EnginePerformanceResponse)
async def get_engine_performance_endpoint(
    period: str = "YTD",
    bot: str = "ALL",
    mode: str = "all",
    benchmark: str = "SPY",
    force: bool = False,
    include_manual: bool = False,
    response: Response = None
):
    """
    Get comprehensive Trading Engine Performance, Scorecard, and Public Benchmarks.
    Evaluates execution quality, risk-adjusted returns, per-bot attribution, and diagnostic levers.

    Trades entered or closed manually from the dashboard are operator verification
    actions and are excluded by default; pass ``include_manual=true`` to include
    them (audit/operator oracle use only).

    Pass ``force=true`` to bypass the analysis/trade/benchmark caches and recompute
    from the latest Firestore data (used by the dashboard's manual Refresh).
    """
    try:
        if force:
            # Manual refresh: drop the analysis cache, trade cache, execution
            # metrics cache and benchmark series so the caller never sees stale data.
            clear_performance_cache()
            with _trade_history_cache['lock']:
                _trade_history_cache['data'].clear()
                _trade_history_cache['timestamp'].clear()
                _trade_history_cache['ttl'].clear()
            _clear_execution_metrics_cache()
            _clear_execution_orders_cache()
            with _benchmark_series_lock:
                _benchmark_series_cache.clear()
                _benchmark_series_dates_cache.clear()

        trade_days, trade_cap, exec_limit, exec_start_ts = _performance_trade_days_and_caps(period)

        def _load_account_overview():
            try:
                acct_doc = dashboard_data.db.collection('account_overview').document('current').get()
                if acct_doc.exists:
                    return acct_doc.to_dict()
            except Exception:
                pass
            return None

        def _load_exec_metrics_safe():
            try:
                return _get_execution_metrics_cached(limit=exec_limit, start_ts=exec_start_ts)
            except Exception:
                return None

        def _load_exec_orders_safe():
            try:
                return _get_execution_orders_cached(
                    limit=EXECUTION_ORDERS_ROW_CAP, start_ts=exec_start_ts,
                )
            except Exception:
                return None

        # Run independent Firestore reads concurrently to minimize cold-load latency
        trade_res, bot_overview_raw, account_overview, exec_metrics_list, exec_orders_list = await asyncio.gather(
            get_all_trade_history(days=trade_days, response=None),
            asyncio.to_thread(lambda: dashboard_data._load_bot_data() or {}),
            asyncio.to_thread(_load_account_overview),
            asyncio.to_thread(_load_exec_metrics_safe),
            asyncio.to_thread(_load_exec_orders_safe),
        )
        trades_list = trade_res.get("trades", []) if isinstance(trade_res, dict) else []
        configs = _bot_configs_with_capital(load_bot_configs().get("bots", []))

        # Only fetch benchmark price history when there is engine data to compare
        benchmark_series = None
        benchmark_series_dates = None
        if trades_list:
            benchmark_series = await asyncio.to_thread(_fetch_benchmark_price_series, benchmark, period)
            benchmark_series_dates = _benchmark_series_dates_for(benchmark, period, benchmark_series)

        perf_data = calculate_engine_performance(
            trades=trades_list,
            bot_overview_data=bot_overview_raw,
            bot_configs=configs,
            account_overview_data=account_overview,
            period=period,
            bot_scope=bot,
            mode=mode,
            benchmark_symbol=benchmark,
            benchmark_price_series=benchmark_series,
            benchmark_series_dates=benchmark_series_dates,
            history_limit=trade_cap,
            execution_metrics_data=exec_metrics_list,
            execution_orders_data=exec_orders_list,
            include_manual=include_manual,
        )

        if response:
            cache_status = "HIT" if perf_data.cached else "MISS"
            response.headers["X-Cache-Status"] = f"{cache_status} (age: {perf_data.cache_age_seconds}s)"
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"

        return perf_data
    except Exception as e:
        logger.error(f"Error generating engine performance report: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to generate engine performance: {str(e)}")


@app.get("/api/bot-configs")
async def get_bot_configs():
    """
    Get all bot configurations from bots.json with caching and version tracking.

    Returns the list of bots with their symbols, client IDs, and enabled status.
    This allows the dashboard to dynamically adapt to bot configuration changes.

    The response includes a version number that increments on each config reload,
    allowing the frontend to detect changes and prompt users to reload.

    Returns:
        {
            "bots": [
                {
                    "name": "iwm_sma",
                    "symbol": "IWM",
                    "client_id": 3,
                    "script": "bots/UniversalSMABot.py",
                    "strategy": "sma_crossover",
                    "enabled": true,
                    "description": "IWM SMA 5/20 crossover trader",
                    "capital_override": 35000  // Optional per-symbol capital
                }
            ],
            "version": 1,
            "updated_at": "2026-08-19T10:30:00"
        }

    Error cases:
        - If bots.json not found: returns {"bots": [], "error": "Configuration file not found", "version": 0}
        - If JSON parse error: returns {"bots": [], "error": "Invalid JSON format", "version": 0}
    """
    try:
        # Use cached loader with version tracking
        config = load_bot_configs()
        bots = [dict(b) for b in config.get("bots", [])]

        # Merge with runtime state overrides from Firestore mirror if available (Issue #113)
        if dashboard_data and hasattr(dashboard_data, "db") and dashboard_data.db:
            try:
                runtime_docs = dashboard_data.db.collection('bot_runtime_controls').stream()
                overrides = {doc.id: doc.to_dict() for doc in runtime_docs}
                for b in bots:
                    b_name = b.get("name")
                    if b_name and b_name in overrides:
                        ov = overrides[b_name]
                        baseline_enabled = b.get("enabled", True)
                        baseline_profile = b.get("profile", "paper")
                        is_diff = False
                        if "enabled" in ov:
                            b["enabled"] = ov["enabled"]
                            if ov["enabled"] != baseline_enabled:
                                is_diff = True
                        if "profile" in ov:
                            b["profile"] = ov["profile"]
                            if ov["profile"] != baseline_profile:
                                is_diff = True
                        if "trading_mode" in ov:
                            b["trading_mode"] = ov["trading_mode"]
                            if ov["trading_mode"] != baseline_profile:
                                is_diff = True
                        b["is_overridden"] = is_diff
            except Exception as e:
                logger.debug(f"Could not merge bot_runtime_controls: {e}")

            # Merge with live trading / paused status from Firestore bot_status
            try:
                status_docs = dashboard_data.db.collection('bot_status').stream()
                statuses = {}
                for doc in status_docs:
                    data = doc.to_dict() if hasattr(doc, "to_dict") else {}
                    if isinstance(data, dict):
                        statuses[doc.id.lower()] = data
                for b in bots:
                    sym = (b.get("symbol") or "").lower()
                    name = (b.get("name") or "").lower()
                    st = statuses.get(sym) or statuses.get(name)
                    if not b.get("enabled", True):
                        b["is_trading"] = False
                        b["paused"] = True
                        b["status"] = "disabled"
                    elif st and "is_trading" in st:
                        last_hb = st.get("last_heartbeat")
                        is_stale = False
                        if last_hb:
                            try:
                                if isinstance(last_hb, datetime):
                                    hb_time = last_hb.replace(tzinfo=None)
                                elif isinstance(last_hb, str):
                                    clean_hb = last_hb.replace("Z", "+00:00")
                                    hb_dt = datetime.fromisoformat(clean_hb)
                                    hb_time = hb_dt.replace(tzinfo=None)
                                else:
                                    hb_time = None

                                if hb_time:
                                    age = (datetime.now() - hb_time).total_seconds()
                                    is_stale = age > 300
                            except Exception:
                                is_stale = False

                        if is_stale:
                            b["is_trading"] = False
                            b["paused"] = True
                            b["status"] = "offline"
                        else:
                            is_trading = bool(st.get("is_trading"))
                            b["is_trading"] = is_trading
                            b["paused"] = not is_trading
                            b["status"] = "active" if is_trading else "paused"
                    elif statuses:
                        b["is_trading"] = False
                        b["paused"] = True
                        b["status"] = "offline"
            except Exception as e:
                logger.debug(f"Could not merge bot_status: {e}")

        # Return bots list with version info
        return {
            "bots": bots,
            "version": config.get("version", 0),
            "updated_at": config.get("updated_at", datetime.now().isoformat())
        }

    except FileNotFoundError:
        logger.error("bots.json not found")
        return {
            "bots": [],
            "error": "Configuration file not found. Please ensure bots.json exists in tradingbots/config/",
            "version": 0
        }
    except json.JSONDecodeError as e:
        logger.error(f"Invalid JSON in bots.json: {e}")
        return {
            "bots": [],
            "error": f"Invalid JSON format in bots.json: {str(e)}",
            "version": 0
        }
    except Exception as e:
        logger.error(f"Error loading bot configs: {e}")
        return {
            "bots": [],
            "error": f"Unexpected error loading configuration: {str(e)}",
            "version": 0
        }

@app.get("/api/bot-params/{symbol}")
async def get_bot_params(symbol: str):
    """
    Get detailed strategy and execution parameters for a bot by symbol (e.g., IWM, NVDA).
    Returns the parsed JSON parameter profile.
    """
    params = load_bot_parameters(symbol)
    if not params:
        raise HTTPException(status_code=404, detail=f"Bot parameters for symbol '{symbol}' not found")
    return {
        "status": "success",
        "symbol": symbol.upper(),
        "parameters": params
    }

@app.get("/api/bot-params")
async def get_all_bot_params():
    """
    Get all available bot parameter profiles.
    """
    result = {}
    try:
        cfg = load_bot_configs()
        bots = cfg.get("bots", [])
        for b in bots:
            sym = b.get("symbol")
            if sym:
                p = load_bot_parameters(sym)
                if p:
                    result[sym.upper()] = p
        return {"status": "success", "bots": result}
    except Exception as e:
        logger.error(f"Error fetching all bot parameters: {e}")
        return JSONResponse(
            status_code=500,
            content={"status": "error", "message": str(e)}
        )


@app.get("/api/health")
@limiter.limit("60/minute")
async def health_check(request: Request):
    """
    Health check endpoint for monitoring and load balancers.

    Checks:
    - API server is running
    - Firestore connection is healthy (with 5s timeout)
    - Bot configuration can be loaded

    Returns:
        200 OK: {"status": "healthy", "timestamp": "...", "checks": {...}}
        503 Service Unavailable: {"status": "unhealthy", "errors": [...]}
    """
    import asyncio
    from functools import partial

    checks = {
        "api": "ok",
        "firestore": "unknown",
        "config": "unknown"
    }
    errors = []

    # Check Firestore connection (with timeout)
    try:
        from google.api_core import exceptions as gcp_exceptions

        loop = asyncio.get_event_loop()
        await asyncio.wait_for(
            loop.run_in_executor(
                None,
                partial(dashboard_data.db.collection('bot_status').limit(1).get)
            ),
            timeout=5.0
        )
        checks["firestore"] = "ok"
    except asyncio.TimeoutError:
        checks["firestore"] = "error"
        errors.append("Firestore: Connection timeout (5s)")
        logger.warning("Firestore health check timed out after 5 seconds")
    except gcp_exceptions.GoogleAPIError as e:
        # Expected Firestore errors (connectivity, permissions, etc.)
        checks["firestore"] = "error"
        errors.append(f"Firestore: {type(e).__name__}")
        logger.warning(f"Firestore health check failed: {e}")
    except Exception as e:
        # Unexpected errors - should be investigated
        checks["firestore"] = "error"
        errors.append(f"Firestore: Unexpected error - {type(e).__name__}")
        logger.error(f"Unexpected error in Firestore health check: {e}", exc_info=True)

    # Check configuration loading
    try:
        config = load_bot_configs()
        if config.get("bots") is not None:
            checks["config"] = "ok"
        else:
            checks["config"] = "error"
            errors.append("Config: No bots found")
    except Exception as e:
        checks["config"] = "error"
        errors.append(f"Config: {str(e)}")
        logger.error(f"Config health check failed: {e}")

    # Determine overall health
    is_healthy = all(v == "ok" for v in checks.values())

    response = {
        "status": "healthy" if is_healthy else "unhealthy",
        "timestamp": datetime.now().isoformat(),
        "checks": checks
    }

    if errors:
        response["errors"] = errors

    status_code = 200 if is_healthy else 503
    return JSONResponse(content=response, status_code=status_code)

@app.get("/api/metrics")
@limiter.limit("60/minute")
async def get_metrics(request: Request):
    """
    System metrics endpoint for monitoring and observability.

    Returns:
        - Bot count (enabled/disabled/total)
        - Trade count (last 24h)
        - P&L summary (day/week/month)
        - Active sessions count
        - Config version

    Performance: Cached for 30 seconds to avoid expensive recalculation
    """
    # Note: _metrics_cache is a module-level dict, no 'global' needed for dict modification

    with _metrics_cache['lock']:
        now_time = datetime.now().timestamp()

        # Return cached if fresh
        if (_metrics_cache['data'] is not None and
            now_time - _metrics_cache['timestamp'] < _metrics_cache['ttl']):
            logger.debug("Returning cached metrics")
            return _metrics_cache['data']

        try:
            # Load config for bot metrics
            config = load_bot_configs()
            bots = config.get("bots", [])
            enabled_bots = [b for b in bots if b.get("enabled", False)]

            # Calculate trade metrics
            now = datetime.now()
            day_ago = now - timedelta(days=1)
            trades_24h = len([
                t for t in dashboard_data.trades
                if datetime.fromisoformat(t["timestamp"].replace('Z', '+00:00')).replace(tzinfo=None) >= day_ago
            ])

            # Get P&L summary
            pnl_data = dashboard_data.get_pnl_data()

            # Count active sessions
            active_sessions = len([
                expiry for expiry in authenticated_sessions.values()
                if expiry > now
            ])

            # Build metrics response
            metrics = {
                "timestamp": now.isoformat(),
                "bots": {
                    "total": len(bots),
                    "enabled": len(enabled_bots),
                    "disabled": len(bots) - len(enabled_bots),
                    "symbols": [b["symbol"] for b in enabled_bots]
                },
                "trades": {
                    "last_24h": trades_24h,
                    "total": len(dashboard_data.trades)
                },
                "pnl": {
                    "day": pnl_data["day"]["total"]["pnl"],
                    "week": pnl_data["week"]["total"]["pnl"],
                    "month": pnl_data["month"]["total"]["pnl"]
                },
                "sessions": {
                    "active": active_sessions
                },
                "config": {
                    "version": config.get("version", 0),
                    "last_updated": config.get("updated_at", "unknown")
                }
            }

            # Cache result
            _metrics_cache['data'] = metrics
            _metrics_cache['timestamp'] = now_time

            logger.debug("Metrics calculated and cached")
            return metrics

        except Exception as e:
            logger.error(f"Error generating metrics: {e}", exc_info=True)
            return JSONResponse(
                content={
                    "error": "Failed to generate metrics",
                    "timestamp": datetime.now().isoformat()
                },
                status_code=500
            )

@app.get("/api/bot-overview")
async def get_bot_overview():
    """
    Get bot and bucket overview data.

    Filters buckets to show only ACTIVE buckets (non-None entry prices).
    This prevents displaying cleared/exited bucket slots.

    Performance: Uses in-memory cache to avoid redundant Firestore queries.
    The cache is kept fresh by bot write operations.
    """
    try:
        # v4.1.5 FIX: Always reload from Firestore to avoid stale cache
        # The bot writes directly to Firestore, bypassing this cache
        bot_data_raw = dashboard_data._load_bot_data()
        dashboard_data.bot_data = bot_data_raw  # Update cache for other endpoints

        if not bot_data_raw:
            return {}

        # Deep copy to avoid modifying the original
        bot_data = {}

        for bot_id, bot_info in bot_data_raw.items():
            if not isinstance(bot_info, dict):
                # Preserve top-level scalar metadata (e.g. ML exit arbitration
                # counters) without crashing bucket filtering.
                bot_data[bot_id] = bot_info
                continue

            bot_data[bot_id] = {}

            # Filter buckets: only include those with non-None entryPrice
            for key, value in bot_info.items():
                if key.startswith('bucket'):
                    # Check if this bucket has an active entry
                    if isinstance(value, dict) and value.get('entryPrice') is not None:
                        bot_data[bot_id][key] = value
                else:
                    # Copy non-bucket fields as-is
                    bot_data[bot_id][key] = value

        return bot_data

    except Exception as e:
        print(f"ERROR in get_bot_overview: {e}")
        # Fallback to unfiltered data if filtering fails
        return dashboard_data.bot_data

@app.get("/api/bot-status/{symbol}")
async def get_bot_status(symbol: str, response: Response = None):
    """
    Get bot health/status data for NVDA Focus dashboard.

    Returns:
        - last_heartbeat: Timestamp of last heartbeat
        - is_trading: Whether bot is actively trading
        - active_buckets: Number of active positions
        - realized_pnl: Realized P&L
        - market_status: Market state (open/closed)
        - broker_connected: Inferred from recent heartbeat
        - sma5, sma20, sma_signal, sma_spread_pct: SMA indicator data

    Performance: Adds HTTP cache headers to enable browser caching (5 seconds).
    """
    try:
        symbol_lower = symbol.lower()
        status_doc = dashboard_data.db.collection('bot_status').document(symbol_lower).get()

        if not status_doc.exists:
            return {
                "error": f"Bot status not found for {symbol}",
                "broker_connected": False,
                "is_trading": False
            }

        status_data = status_doc.to_dict()

        # Calculate heartbeat freshness (consider stale if > 5 minutes old)
        last_heartbeat = status_data.get('last_heartbeat')
        heartbeat_age_seconds = None
        broker_connected = False

        if last_heartbeat:
            age_delta = datetime.now() - last_heartbeat.replace(tzinfo=None)
            heartbeat_age_seconds = age_delta.total_seconds()
            broker_connected = heartbeat_age_seconds < 300  # 5 minutes

        result = {
            "symbol": status_data.get('symbol', symbol.upper()),
            "last_heartbeat": last_heartbeat.isoformat() if last_heartbeat else None,
            "heartbeat_age_seconds": heartbeat_age_seconds,
            "is_trading": status_data.get('is_trading', False),
            "active_buckets": status_data.get('active_buckets', 0),
            "realized_pnl": status_data.get('realized_pnl', 0.0),
            "market_status": status_data.get('market_status', 'unknown'),
            "broker_connected": broker_connected,
            "updated_at": status_data.get('updated_at').isoformat() if status_data.get('updated_at') else None,

            # SMA data (new in v2.2.0)
            "sma5": status_data.get('sma5'),
            "sma20": status_data.get('sma20'),
            "sma200": status_data.get('sma200'),  # SMA200 for regime detection
            "sma_signal": status_data.get('sma_signal'),  # Bot writes 'sma_signal' to bot_status
            "sma_spread_pct": status_data.get('sma_spread_pct'),  # Bot calculates and writes this

            # SMA Crossover Status (new in v2.3.0)
            "crossover_confirmation": status_data.get('crossover_confirmation'),  # "QUEUED", "AWAITING TICK…", "PENDING (n/m ticks)", or None (#706 Item 4)
            "tick_age_seconds": status_data.get('tick_age_seconds'),  # Age of last tick stream update, or None
            "last_tick_time": status_data.get('last_tick_time'),  # ISO timestamp of last tick, or None
            "last_crossover": status_data.get('last_crossover'),  # ISO timestamp of last crossover
            "entry_funnel": status_data.get('entry_funnel'),  # Confirm-to-fill entry funnel telemetry

            # Strategy identity / switch state (#730/#228, bots heartbeat)
            "strategy_name": status_data.get('strategy_name'),
            "strategy_version": status_data.get('strategy_version'),
            "strategy_mismatch_block": bool(status_data.get('strategy_mismatch_block', False)),
            "strategy_mismatch_stamp": status_data.get('strategy_mismatch_stamp'),
            "strategy_shadow_only": bool(status_data.get('strategy_shadow_only', False)),
        }

        # Add cache header - browser can cache for 5 seconds
        if response:
            response.headers['Cache-Control'] = 'max-age=5, must-revalidate'

        return result
    except Exception as e:
        print(f"Error fetching bot status for {symbol}: {e}")
        return {
            "error": str(e),
            "broker_connected": False,
            "is_trading": False
        }

@app.get("/api/logs")
async def get_logs(botId: int = 1):
    """
    Get recent logs for a specific bot (last 15 lines).

    Returns array of log objects formatted for frontend display.
    If no logs available, returns sample logs for testing.
    """
    try:
        bot_logs = dashboard_data.logs.get(str(botId), [])

        # If no logs, return empty array (frontend will show "No logs available")
        if not bot_logs:
            return []

        # Convert string logs to structured format for frontend
        formatted_logs = []
        for log_line in bot_logs[-20:]:  # Last 20 lines
            # Parse log line format: "timestamp | severity | message"
            # Example: "2026-07-13 14:22:35 | INFO | Bar received"
            parts = log_line.split('|')

            if len(parts) >= 3:
                timestamp = parts[0].strip()
                severity = parts[1].strip()
                message = '|'.join(parts[2:]).strip()
            else:
                # Fallback for unparseable logs
                timestamp = ""
                severity = "INFO"
                message = log_line

            formatted_logs.append({
                "timestamp": timestamp,
                "severity": severity,
                "component": "Bot",
                "event": "Activity",
                "message": message
            })

        return formatted_logs

    except Exception as e:
        print(f"Error fetching logs: {e}")
        return []

@app.get("/api/trade-history")
async def get_trade_history():
    """
    Get trade history (last 25 trades from Firestore for display).
    Used by frontend to display in table.
    """
    try:
        # Reload trades from Firestore on each request for fresh data
        fresh_trades = dashboard_data._load_trades(limit=25)
        return {"trades": fresh_trades}
    except Exception as e:
        # Return valid JSON error response instead of letting FastAPI return HTML
        print(f"ERROR in /api/trade-history: {e}")
        import traceback
        traceback.print_exc()
        return {"trades": [], "error": str(e), "status": "error"}

def _parse_trade_doc(doc) -> Optional[Dict[str, Any]]:
    """Convert a Firestore trade document to normalized dict; return None for TEST rows."""
    trade = doc.to_dict()
    doc_id_val = getattr(doc, 'id', None)
    if doc_id_val and isinstance(doc_id_val, str):
        trade['id'] = doc_id_val
        trade['doc_id'] = doc_id_val

    if 'trade_id' not in trade and 'analysis_metadata' in trade and isinstance(trade.get('analysis_metadata'), dict):
        trade['trade_id'] = trade['analysis_metadata'].get('trade_id')

    # Normalize entryOrderId: some writers store it only as
    # analysis_metadata.entry_order_id (or top-level entry_order_id), and
    # recovered/manual/legacy legs legitimately have none (null). Consumers
    # (bot_focus View button, performance engine) keys off entryOrderId, so
    # surface the best available value instead of a stray null/missing key.
    _meta = trade.get('analysis_metadata') if isinstance(trade.get('analysis_metadata'), dict) else {}
    _entry_order_id = trade.get('entryOrderId')
    if _entry_order_id is None or _entry_order_id == '':
        _entry_order_id = trade.get('entry_order_id')
    if _entry_order_id is None or _entry_order_id == '':
        _entry_order_id = _meta.get('entry_order_id', _meta.get('entryOrderId'))
    trade['entryOrderId'] = _entry_order_id

    symbol = trade.get('symbol', '').upper()
    bot_name = trade.get('botName', '').upper()
    if symbol in ('TEST', 'TESTBOT') or bot_name in ('TEST', 'TESTBOT'):
        return None

    if 'sequence_number' in trade:
        trade['seqNum'] = trade['sequence_number']
    elif 'seqNum' not in trade:
        trade['seqNum'] = '?'

    if 'stock_pnl' not in trade:
        trade['stock_pnl'] = trade.get('profitLoss', 0)
    if 'option_pnl' not in trade:
        trade['option_pnl'] = 0
    if 'option_event_count' not in trade:
        trade['option_event_count'] = 0
    return trade


@app.get("/api/trade-history/all")
async def get_all_trade_history(days: int = 60, response: Response = None):
    """
    Get all trades from the last N days for P&L calculations.
    Used by frontend for week/month statement calculations.

    Parameters:
        days: Number of days to look back (default 60 days = ~2 months)

    Returns all trades within date range (up to the window row cap).

    Performance: Uses TTL caching, superset window reuse, and incremental delta
    refresh on expiry so warm ticks read only newly closed trades.
    """
    try:
        now = datetime.now()
        row_cap = (
            PERFORMANCE_TRADE_HISTORY_ROW_CAP
            if days >= 90
            else TRADE_HISTORY_ROW_CAP
        )

        # The long-horizon performance window is expensive (it scans up to the
        # row cap) and only feeds analytics, so it is cached longer than the
        # short statement window. TTL is derived from the window, never from a
        # caller-supplied value, so the cache cannot be pinned externally.
        ttl_seconds = (
            PERFORMANCE_TRADE_CACHE_TTL_SECONDS
            if days >= PERFORMANCE_HISTORY_LOOKBACK_DAYS
            else TRADE_CACHE_TTL_SECONDS
        )

        start_date = now - timedelta(days=days)
        start_iso = start_date.isoformat()
        stale_data = None

        # Check cache (thread-safe), scoped to this lookback window
        with _trade_history_cache['lock']:
            cached_data = _trade_history_cache['data'].get(days)
            cached_time = _trade_history_cache['timestamp'].get(days)
            cached_ttl = _trade_history_cache['ttl'].get(days, TRADE_CACHE_TTL_SECONDS)

            if cached_data and cached_time:
                age_seconds = (now - cached_time).total_seconds()
                if age_seconds < cached_ttl:
                    if response:
                        response.headers['X-Cache-Status'] = f'HIT (age: {int(age_seconds)}s)'
                    return cached_data
                if isinstance(cached_data, dict) and cached_data.get("trades"):
                    stale_data = cached_data

            # Reuse a fresh, non-truncated superset window when available (e.g. 1M from YTD/ALL)
            if not cached_data:
                for sup_days, sup_data in _trade_history_cache['data'].items():
                    if not isinstance(sup_days, int) or sup_days <= days:
                        continue
                    sup_time = _trade_history_cache['timestamp'].get(sup_days)
                    sup_ttl = _trade_history_cache['ttl'].get(sup_days, TRADE_CACHE_TTL_SECONDS)
                    if not sup_time or (now - sup_time).total_seconds() >= sup_ttl:
                        continue
                    if not isinstance(sup_data, dict) or sup_data.get("truncated"):
                        continue
                    sup_cap = (
                        PERFORMANCE_TRADE_HISTORY_ROW_CAP
                        if sup_days >= 90
                        else TRADE_HISTORY_ROW_CAP
                    )
                    sup_trades = sup_data.get("trades") or []
                    if len(sup_trades) >= sup_cap:
                        continue
                    sliced = [t for t in sup_trades if (t.get("timestamp") or "") >= start_iso]
                    if response:
                        response.headers['X-Cache-Status'] = 'HIT (superset)'
                    return {"trades": sliced, "days": days, "count": len(sliced)}

        # Incremental delta refresh: when a warm cache expires, fetch only trades
        # newer than our newest cached timestamp instead of re-reading all rows.
        if stale_data:
            stale_trades = stale_data.get("trades") or []
            latest_ts = max((str(t.get("timestamp") or "") for t in stale_trades), default="")
            if latest_ts:
                delta_query = dashboard_data.trades_ref.where(
                    'timestamp', '>=', latest_ts
                ).order_by('timestamp', direction=firestore.Query.DESCENDING).limit(row_cap)
                delta_raw = list(delta_query.stream())
                if len(delta_raw) < row_cap:
                    new_trades = [t for t in (_parse_trade_doc(d) for d in delta_raw) if t is not None]
                    merged: List[Dict[str, Any]] = []
                    seen_ids = set()
                    for tr in new_trades + stale_trades:
                        tr_ts = str(tr.get("timestamp") or "")
                        if tr_ts and tr_ts < start_iso:
                            continue
                        dedup = tr.get("doc_id") or tr.get("id") or (tr_ts, tr.get("symbol"), tr.get("profitLoss"))
                        if dedup in seen_ids:
                            continue
                        seen_ids.add(dedup)
                        merged.append(tr)
                    merged.sort(key=lambda t: str(t.get("timestamp") or ""), reverse=True)
                    truncated = bool(stale_data.get("truncated")) and len(merged) >= row_cap
                    merged = merged[:row_cap]
                    result = {"trades": merged, "days": days, "count": len(merged), "truncated": truncated}
                    with _trade_history_cache['lock']:
                        _trade_history_cache['data'][days] = result
                        _trade_history_cache['timestamp'][days] = now
                        _trade_history_cache['ttl'][days] = ttl_seconds
                    if response:
                        response.headers['X-Cache-Status'] = f'DELTA (+{len(new_trades)})'
                    return result

        # Cache miss - fetch from Firestore
        if response:
            response.headers['X-Cache-Status'] = 'MISS'

        # Query all trades since start_date (capped to prevent unbounded growth)
        trades_query = dashboard_data.trades_ref.where(
            'timestamp', '>=', start_iso
        ).order_by('timestamp', direction=firestore.Query.DESCENDING).limit(row_cap)

        raw_docs = list(trades_query.stream())
        trades = [t for t in (_parse_trade_doc(d) for d in raw_docs) if t is not None]
        result = {
            "trades": trades,
            "days": days,
            "count": len(trades),
            "truncated": len(raw_docs) >= row_cap,
        }

        # Update cache (scoped to this lookback window)
        with _trade_history_cache['lock']:
            _trade_history_cache['data'][days] = result
            _trade_history_cache['timestamp'][days] = now
            _trade_history_cache['ttl'][days] = ttl_seconds

        return result
    except Exception as e:
        print(f"Error loading trades for P&L: {e}")
        return {"trades": [], "days": days, "count": 0, "error": str(e)}

@app.get("/api/bot-metrics/{bot_id}")
async def get_bot_metrics(bot_id: int, days: int = 90, response: Response = None):
    """
    Get pre-calculated performance metrics for a bot.
    Returns only 6 aggregate values instead of full trade history.

    This endpoint is designed for the dashboard performance metrics display,
    reducing bandwidth from 200-400 KB to ~150 bytes (99.96% reduction).

    Performance: Uses 30-second cache to reduce Firestore reads by 99%.

    Metrics:
    - today_pnl: Today's realized P&L
    - net_pnl: Total realized P&L over period
    - total_trades: Number of completed trades
    - win_rate: Percentage of profitable trades
    - sharpe_ratio: Risk-adjusted return metric
    - max_drawdown: Largest peak-to-trough decline

    Parameters:
        bot_id: Bot ID (dynamically assigned, e.g., 1 for NVDA)
        days: Number of days to look back (default 90)
    """
    try:
        now = datetime.now()

        # Check cache (thread-safe)
        with _bot_metrics_cache['lock']:
            cached_data = _bot_metrics_cache['data'].get(bot_id)
            cached_time = _bot_metrics_cache['timestamp'].get(bot_id)

            if cached_data and cached_time:
                age_seconds = (now - cached_time).total_seconds()
                if age_seconds < BOT_METRICS_CACHE_TTL_SECONDS:
                    if response:
                        response.headers['X-Cache-Status'] = f'HIT (age: {int(age_seconds)}s)'
                    return cached_data

        # Cache miss - fetch from Firestore and calculate metrics
        if response:
            response.headers['X-Cache-Status'] = 'MISS'

        start_date = datetime.now() - timedelta(days=days)

        # Query trades for this bot (with limit to prevent unbounded growth)
        trades_query = dashboard_data.trades_ref.where(
            'timestamp', '>=', start_date.isoformat()
        ).order_by('timestamp', direction=firestore.Query.DESCENDING).limit(500)

        trades = []
        for doc in trades_query.stream():
            trade = doc.to_dict()

            # Filter test trades
            symbol = trade.get('symbol', '').upper()
            bot_name = trade.get('botName', '').upper()
            if symbol in ('TEST', 'TESTBOT') or bot_name in ('TEST', 'TESTBOT'):
                continue

            # Filter by bot_id
            if trade.get('botId') == bot_id:
                trades.append(trade)

        # Calculate metrics
        if not trades:
            result = {
                "today_pnl": 0,
                "net_pnl": 0,
                "total_trades": 0,
                "win_rate": 0,
                "sharpe_ratio": 0,
                "max_drawdown": 0
            }
        else:
            # Today's P&L
            today = datetime.now().date()
            def trade_total_pnl(t):
                if 'stock_pnl' in t:
                    return t.get('stock_pnl', 0) + t.get('option_pnl', 0)
                return t.get('profitLoss', 0)

            today_pnl = sum(
                trade_total_pnl(t)
                for t in trades
                if datetime.fromisoformat(t['timestamp']).date() == today
            )

            # Net P&L
            net_pnl = sum(trade_total_pnl(t) for t in trades)

            # Win rate
            profitable = sum(1 for t in trades if trade_total_pnl(t) > 0)
            win_rate = (profitable / len(trades) * 100) if trades else 0

            # Sharpe ratio
            returns = [trade_total_pnl(t) for t in trades]
            mean_return = sum(returns) / len(returns) if returns else 0
            variance = sum((r - mean_return) ** 2 for r in returns) / len(returns) if len(returns) > 1 else 0
            std_dev = variance ** 0.5
            sharpe_ratio = (mean_return / std_dev) if std_dev > 0 else 0

            # Max drawdown
            cumulative_pnl = []
            running_total = 0
            for t in sorted(trades, key=lambda x: x['timestamp']):
                running_total += trade_total_pnl(t)
                cumulative_pnl.append(running_total)

            max_drawdown = 0
            peak = cumulative_pnl[0] if cumulative_pnl else 0
            for value in cumulative_pnl:
                if value > peak:
                    peak = value
                drawdown = peak - value
                if drawdown > max_drawdown:
                    max_drawdown = drawdown

            result = {
                "today_pnl": round(today_pnl, 2),
                "net_pnl": round(net_pnl, 2),
                "total_trades": len(trades),
                "win_rate": round(win_rate, 1),
                "sharpe_ratio": round(sharpe_ratio, 2),
                "max_drawdown": round(max_drawdown, 2)
            }

        # Update cache
        with _bot_metrics_cache['lock']:
            _bot_metrics_cache['data'][bot_id] = result
            _bot_metrics_cache['timestamp'][bot_id] = now

        # Add cache header
        if response:
            response.headers['Cache-Control'] = 'max-age=30, must-revalidate'

        return result

    except Exception as e:
        print(f"ERROR in get_bot_metrics: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/trade-history/export")
async def export_trade_history(start_month: str, end_month: str):
    """
    Export trade history to Excel for a date range.
    Parameters:
        start_month: YYYY-MM format (e.g., "2026-05")
        end_month: YYYY-MM format (e.g., "2026-05")
    Returns Excel file download
    """
    # Validate before the try block so a malformed month is a 400, not a 500
    # that leaks the parser error to the caller.
    start_month = validate_month(start_month, field="start_month")
    if end_month:
        end_month = validate_month(end_month, field="end_month")

    try:
        from fastapi.responses import StreamingResponse

        # Parse start and end dates
        start_date = datetime.strptime(f"{start_month}-01", "%Y-%m-%d")
        # Get last day of end month
        if end_month:
            year, month = map(int, end_month.split('-'))
            if month == 12:
                end_date = datetime(year + 1, 1, 1) - timedelta(days=1)
            else:
                end_date = datetime(year, month + 1, 1) - timedelta(days=1)
        else:
            end_date = datetime.now()

        end_date = end_date.replace(hour=23, minute=59, second=59)

        # Query Firestore for trades in date range
        trades = []
        query = dashboard_data.trades_ref.order_by('timestamp', direction=firestore.Query.DESCENDING)

        for doc in query.stream():
            trade = doc.to_dict()

            # Filter out test trades (TEST, TESTBOT symbols)
            # Check both 'symbol' and 'botName' fields (tests use botName)
            symbol = trade.get('symbol', '').upper()
            bot_name = trade.get('botName', '').upper()
            if symbol in ('TEST', 'TESTBOT') or bot_name in ('TEST', 'TESTBOT'):
                continue  # Skip test trades

            trade_time = datetime.fromisoformat(trade['timestamp'].replace('Z', '+00:00')).replace(tzinfo=None)
            if start_date <= trade_time <= end_date:
                trades.append(trade)

        # Create Excel file in memory
        output = BytesIO()
        workbook = xlsxwriter.Workbook(output)
        worksheet = workbook.add_worksheet('Trade History')

        # Define formats
        header_format = workbook.add_format({
            'bold': True,
            'bg_color': '#34495e',
            'font_color': 'white',
            'border': 1
        })

        profit_format = workbook.add_format({'font_color': '#27ae60', 'num_format': '$#,##0.00'})
        loss_format = workbook.add_format({'font_color': '#e74c3c', 'num_format': '$#,##0.00'})
        price_format = workbook.add_format({'num_format': '$#,##0.00'})

        # Write headers
        headers = ['Seq #', 'Bot Name', 'Bucket Type', 'Ref Price Before', 'Entry Price',
                   'Ref Price After', 'Exit Price', 'Timestamp', 'P/L (USD)']

        for col, header in enumerate(headers):
            worksheet.write(0, col, header, header_format)

        # Sort trades by timestamp (oldest first for display)
        sorted_trades = sorted(trades, key=lambda t: datetime.fromisoformat(t['timestamp'].replace('Z', '+00:00')).replace(tzinfo=None))

        # Write data rows (newest first in Excel)
        for row, trade in enumerate(reversed(sorted_trades), start=1):
            # Use stored seqNum from database (or '?' if missing)
            seq_num = trade.get('seqNum', '?')
            worksheet.write(row, 0, seq_num)
            worksheet.write(row, 1, trade.get('botName', 'Unknown'))
            worksheet.write(row, 2, trade.get('bucketType', 'Unknown'))
            worksheet.write(row, 3, trade.get('referencePriceBefore', 0), price_format)
            worksheet.write(row, 4, trade.get('entryPrice', 0), price_format)
            worksheet.write(row, 5, trade.get('referencePriceAfter', 0), price_format)
            worksheet.write(row, 6, trade.get('exitPrice', 0), price_format)

            # Format timestamp
            timestamp = trade.get('timestamp', '')
            if timestamp:
                dt = datetime.fromisoformat(timestamp.replace('Z', '+00:00')).replace(tzinfo=None)
                worksheet.write(row, 7, dt.strftime('%Y-%m-%d %H:%M:%S'))

            # Write P/L with color
            pnl = trade.get('profitLoss', 0)
            pnl_format = profit_format if pnl >= 0 else loss_format
            worksheet.write(row, 8, pnl, pnl_format)

        # Adjust column widths
        worksheet.set_column(0, 0, 8)   # Seq #
        worksheet.set_column(1, 1, 12)  # Bot Name
        worksheet.set_column(2, 2, 15)  # Bucket Type
        worksheet.set_column(3, 6, 15)  # Prices
        worksheet.set_column(7, 7, 20)  # Timestamp
        worksheet.set_column(8, 8, 12)  # P/L

        workbook.close()
        output.seek(0)

        # Return as downloadable file
        filename = f"trade_history_{start_month}_to_{end_month}.xlsx"

        return StreamingResponse(
            output,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename={filename}"}
        )

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Export failed: {str(e)}")

# Update endpoints (for future integration with real trading bots)

@app.post("/api/bot-overview/update")
async def update_bot_overview(data: Dict):
    """
    DEPRECATED: Bots now write directly to Firestore (v2.0+).
    This endpoint is kept for backward compatibility with old bot versions only.

    Update bot overview data and persist to Firestore.
    Called by trading bots when bucket states change.
    Merges updates with existing data to preserve other buckets.
    """
    # Note: v2.0+ bots write directly to Firestore and don't call this endpoint
    # This code path should never execute in production
    print("WARNING: Deprecated /api/bot-overview/update endpoint called")
    return {"status": "error", "message": "Deprecated endpoint - bots should write directly to Firestore"}

@app.post("/api/bot-overview/delete-bucket")
async def delete_bucket(data: Dict):
    """
    Delete a specific bucket from bot_overview in Firestore.
    Used to clean up stale/duplicate bucket data.

    Expected data: {"bot_id": "msft-bot", "bucket_id": 3}
    """
    try:
        bot_id = data.get("bot_id")
        bucket_id = data.get("bucket_id")

        if not bot_id or bucket_id is None:
            raise HTTPException(status_code=400, detail="bot_id and bucket_id are required")

        # Get the document reference (data is stored in bot_overview/current)
        doc_ref = dashboard_data.bot_data_ref.document('current')

        # Delete the specific bucket field from data.bot_id.bucketN
        bucket_key = f"bucket{bucket_id}"
        field_path = f"data.{bot_id}.{bucket_key}"
        doc_ref.update({field_path: firestore.DELETE_FIELD})

        # Also update in-memory cache
        if bot_id in dashboard_data.bot_data:
            dashboard_data.bot_data[bot_id].pop(bucket_key, None)

        return {
            "status": "success",
            "message": f"Deleted {bucket_key} from {bot_id}"
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/logs/update")
async def update_logs(data: Dict):
    """
    Update logs for a bot. Keeps only last 15 lines per bot.
    Expected data format: {"botId": 1, "logs": ["line1", "line2", ...]}
    """
    try:
        bot_id = data.get("botId")
        logs = data.get("logs", [])

        if bot_id is None:
            raise HTTPException(status_code=400, detail="botId is required")

        # Keep only last 15 lines
        log_lines = logs[-15:]
        dashboard_data.logs[str(bot_id)] = log_lines

        # Persist to Firestore
        dashboard_data._save_logs(bot_id, log_lines)

        return {"status": "success", "message": f"Logs updated for bot {bot_id}"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/pnl-sync")
async def pnl_sync(data: Dict):
    """
    Log P&L synchronization data from bots.
    Compares bot's calculated P&L against IBKR's reported P&L.
    Expected data: {
        "botId": 1,
        "bot_realized_pnl": -340.47,
        "bot_unrealized_pnl": -346.95,
        "ibkr_realized_pnl": -340.47,
        "ibkr_unrealized_pnl": 0.00,
        "ibkr_daily_pnl": -340.47,
        "discrepancy_amount": 0.70,
        "has_discrepancy": false,
        "discrepancy_message": null
    }
    """
    try:
        # For now, just acknowledge receipt
        # In the future, could store in Firestore for historical tracking
        bot_id = data.get("botId")
        if bot_id is None:
            raise HTTPException(status_code=400, detail="botId is required")

        # Log for debugging
        print(f"P&L sync received for bot {bot_id}: "
              f"Bot realized={data.get('bot_realized_pnl')}, "
              f"IBKR unrealized={data.get('ibkr_unrealized_pnl')}, "
              f"Has discrepancy={data.get('has_discrepancy')}")

        return {"status": "success", "message": f"P&L sync logged for bot {bot_id}"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/trade-history/add")
async def add_trade(trade: Trade):
    """
    DEPRECATED: Bots now write directly to Firestore (v2.0+).
    This endpoint is kept for backward compatibility with old bot versions only.

    In v2.0+, bots call dashboard.log_trade() which writes directly to Firestore
    with proper sequence_number field. This endpoint is not used.
    """
    # Note: v2.0+ bots write directly to Firestore and don't call this endpoint
    # This code path should never execute in production
    print("WARNING: Deprecated /api/trade-history/add endpoint called")
    return {"status": "error", "message": "Deprecated endpoint - bots should write directly to Firestore"}

@app.post("/api/pnl-statement/update")
async def update_pnl_statement(data: PnLStatement):
    """
    DEPRECATED: Dashboard calculates P&L client-side from trade data (v1.2.0+).
    This endpoint is kept for backward compatibility only and is not used.
    """
    print("WARNING: Deprecated /api/pnl-statement/update endpoint called")
    return {"status": "error", "message": "Deprecated endpoint - P&L calculated client-side"}

@app.delete("/api/trade-history/delete")
async def delete_trade(
    timestamp: Optional[str] = None,
    trade_id: Optional[str] = None,
    entry_order_id: Optional[str] = None,
    doc_id: Optional[str] = None
):
    """
    Delete a trade from Firestore and in-memory caches.
    Can match by timestamp, doc_id, entry_order_id, or trade_id.
    Ensures zero discrepancies:
    - Deletes trade document from Firestore
    - Cleans up associated option events
    - Invalidates 30s trade history cache (_trade_history_cache)
    - Invalidates 30s bot metrics cache (_bot_metrics_cache)
    - Updates in-memory dashboard_data.trades list
    """
    try:
        docs = []

        # 1. Query by timestamp if provided (for backwards compatibility with existing clients/tests)
        if timestamp:
            query = dashboard_data.trades_ref.where('timestamp', '==', timestamp)
            docs = list(query.stream())

        # 2. Query by doc_id if provided and not yet found
        if not docs and doc_id:
            try:
                doc_snap = dashboard_data.trades_ref.document(str(doc_id)).get()
                if getattr(doc_snap, 'exists', False):
                    docs.append(doc_snap)
            except Exception as e:
                print(f"Warning looking up doc_id {doc_id}: {e}")

        # 3. Query by entryOrderId if provided and not yet found
        if not docs and entry_order_id:
            try:
                eid_int = int(entry_order_id)
                query = dashboard_data.trades_ref.where('entryOrderId', '==', eid_int)
                docs = list(query.stream())
            except (ValueError, TypeError):
                pass
            if not docs:
                query = dashboard_data.trades_ref.where('entryOrderId', '==', str(entry_order_id))
                docs = list(query.stream())

        # 4. Query by trade_id in analysis_metadata if provided and not yet found
        if not docs and trade_id:
            query = dashboard_data.trades_ref.where('analysis_metadata.trade_id', '==', trade_id)
            docs = list(query.stream())
            if not docs:
                query = dashboard_data.trades_ref.where('trade_id', '==', trade_id)
                docs = list(query.stream())

        if docs:
            deleted_count = 0
            timestamps_to_remove = set()
            entry_orders_to_clean = set()
            doc_ids_to_remove = set()

            for doc in docs:
                d_id = getattr(doc, 'id', None)
                if d_id and isinstance(d_id, str):
                    doc_ids_to_remove.add(d_id)

                trade_dict = {}
                if hasattr(doc, 'to_dict') and callable(doc.to_dict):
                    trade_dict = doc.to_dict() or {}

                doc_ts = trade_dict.get('timestamp') or timestamp
                if doc_ts:
                    timestamps_to_remove.add(doc_ts)

                e_id = trade_dict.get('entryOrderId') or trade_dict.get('analysis_metadata', {}).get('entry_order_id') or entry_order_id
                if e_id is not None:
                    entry_orders_to_clean.add(e_id)

                doc.reference.delete()
                deleted_count += 1

            # Clean up associated option events if any
            for e_id in entry_orders_to_clean:
                try:
                    if hasattr(dashboard_data, 'db') and dashboard_data.db is not None:
                        opt_ref = dashboard_data.db.collection('option_events')
                        try:
                            opt_query = opt_ref.where('entryOrderId', '==', int(e_id))
                            for opt_doc in opt_query.stream():
                                opt_doc.reference.delete()
                        except (ValueError, TypeError):
                            pass
                except Exception as e:
                    print(f"Warning cleaning option events for {e_id}: {e}")

            # Invalidate trade history cache
            with _trade_history_cache['lock']:
                _trade_history_cache['data'].clear()
                _trade_history_cache['timestamp'].clear()
                _trade_history_cache['ttl'].clear()

            # Invalidate bot metrics cache
            with _bot_metrics_cache['lock']:
                _bot_metrics_cache['data'].clear()
                _bot_metrics_cache['timestamp'].clear()

            # Remove from in-memory cache
            dashboard_data.trades = [
                t for t in dashboard_data.trades
                if (not t.get('id') or t.get('id') not in doc_ids_to_remove)
                and (not t.get('timestamp') or t.get('timestamp') not in timestamps_to_remove)
                and (not t.get('entryOrderId') or (t.get('entryOrderId') not in entry_orders_to_clean and str(t.get('entryOrderId')) not in {str(x) for x in entry_orders_to_clean}))
            ]

            return {
                "status": "success",
                "message": f"Deleted {deleted_count} trade(s)",
                "deleted": deleted_count
            }
        else:
            raise HTTPException(status_code=404, detail="Trade not found")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/bot-control/stop")
async def stop_bots():
    """
    Stop both trading bots via Bot Control API on VM.

    Sends HTTP request to Flask API running on VM.
    """
    try:
        # Call VM API to stop bots
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(
                f'{_bot_control_base_url()}/stop-bots',
                headers=_bot_control_headers()
            )
            if response.is_success:
                data = response.json()
                # Update Firestore bot_status for active bots to mark is_trading: False
                try:
                    if dashboard_data and hasattr(dashboard_data, "db") and dashboard_data.db:
                        status_docs = dashboard_data.db.collection('bot_status').stream()
                        for sdoc in status_docs:
                            sdoc.reference.update({'is_trading': False, 'updated_at': datetime.now()})
                except Exception as fe:
                    logger.warning(f"Could not update bot_status is_trading to False: {fe}")
                return {"status": data.get("status", "success"), "message": data.get("message", "Bots stopped")}
            else:
                try:
                    err_data = response.json()
                    detail_msg = err_data.get("message") or err_data.get("detail") or response.text
                except Exception:
                    detail_msg = response.text
                raise HTTPException(status_code=response.status_code, detail=f"Bot control API error: {detail_msg}")
    except httpx.HTTPError as e:
        raise HTTPException(status_code=500, detail=f"Failed to communicate with bot control API: {str(e)}")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/bot-control/restart")
async def restart_bots():
    """
    Restart both trading bots via Bot Control API on VM.

    Sends HTTP request to Flask API running on VM.
    Bots will reload latest code and configuration on restart.
    """
    try:
        # Call VM API to restart bots
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(
                f'{_bot_control_base_url()}/restart-bots',
                headers=_bot_control_headers()
            )
            if response.is_success:
                data = response.json()
                # Update Firestore bot_status for active bots to mark is_trading: True
                try:
                    if dashboard_data and hasattr(dashboard_data, "db") and dashboard_data.db:
                        # Collect explicitly disabled bots from config + runtime overrides
                        disabled_keys = set()
                        try:
                            cfg = load_bot_configs()
                            rt_docs = dashboard_data.db.collection('bot_runtime_controls').stream()
                            rt_overrides = {rd.id: rd.to_dict() for rd in rt_docs}
                            for bot_item in cfg.get("bots", []):
                                bname = bot_item.get("name")
                                ov = rt_overrides.get(bname, {})
                                is_en = ov.get("enabled", bot_item.get("enabled", True))
                                if is_en is False:
                                    disabled_keys.add(str(bot_item.get("symbol", "")).lower())
                                    disabled_keys.add(str(bname or "").lower())
                        except Exception as ce:
                            logger.debug(f"Could not compute disabled keys on restart: {ce}")

                        status_docs = dashboard_data.db.collection('bot_status').stream()
                        for sdoc in status_docs:
                            doc_id = str(sdoc.id).lower() if hasattr(sdoc, "id") and isinstance(sdoc.id, str) else ""
                            if not doc_id or doc_id not in disabled_keys:
                                sdoc.reference.update({'is_trading': True, 'updated_at': datetime.now()})
                except Exception as fe:
                    logger.warning(f"Could not update bot_status is_trading to True on restart: {fe}")
                return {"status": data.get("status", "success"), "message": data.get("message", "Bots restarted")}
            else:
                try:
                    err_data = response.json()
                    detail_msg = err_data.get("message") or err_data.get("detail") or response.text
                except Exception:
                    detail_msg = response.text
                raise HTTPException(status_code=response.status_code, detail=f"Bot control API error: {detail_msg}")
    except httpx.HTTPError as e:
        raise HTTPException(status_code=500, detail=f"Failed to communicate with bot control API: {str(e)}")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/bot-control/reset/{bot_name}")
async def reset_bot(bot_name: str):
    """
    Legacy per-bot reset — retired (audit C-2).

    The VM-side implementation executed a script from /tmp and restarted
    per-bot systemd units that no longer exist under the bot_manager model;
    the VM endpoint now returns 410 as well. Use
    POST /api/bot-control/bots/{bot_name}/reset-override instead.
    """
    if not bot_name or not bot_name.isalnum():
        raise HTTPException(status_code=400, detail=f"Invalid bot name format: {bot_name}")
    raise HTTPException(
        status_code=410,
        detail="Legacy reset-bot is retired; use reset-override / enable / disable under /api/bot-control/bots/<bot_name>/.",
    )


@app.post("/api/close-position")
async def close_position(request: Request):
    """
    Close a specific position (stock + covered calls if any).

    Request body:
        {
            "client_id": 4,          # preferred: the bot's client_id
            "bot_id": 2,             # legacy alternative: 1-indexed position in bots.json
            "symbol": "NVDA",        # must match the resolved bot's config
            "bucket_group": "upward",
            "bucket_id": 1,          # raw, positive bucket id from the bucket's
                                     # `bucket_id` field; group holds the direction
            "close_covered_calls": true
        }

    Returns:
        JSON with success status and message. 409 when the market is closed
        (#98) — nothing is queued in that case.
    """
    try:
        body = await request.json()
        symbol = body.get('symbol')
        bucket_group = body.get('bucket_group')
        bucket_id = body.get('bucket_id')
        close_covered_calls = body.get('close_covered_calls', True)

        # Validate required fields
        if not all([symbol, bucket_group is not None, bucket_id is not None]):
            raise HTTPException(status_code=400, detail="Missing required fields")

        # Resolve to exactly one bot; refuses a client_id/symbol mismatch
        # instead of writing the command to the wrong bot.
        target = resolve_bot_target(body)
        client_id = target["client_id"]

        # #98: refuse outside market hours before any Firestore write, so
        # the response can no longer claim success for a command the bot
        # will refuse (or silently hold until the open).
        _require_market_open(target, "Position cannot be closed")

        db = firestore.Client()
        bot_ref = db.collection('bots').document(f'bot_{client_id}')
        print(
            f"Using bot_{client_id} for symbol {target['symbol']} "
            f"(source={target['source']}, requested symbol={symbol})"
        )

        # Pass the engine's raw bucket_group / bucket_id straight through: the
        # group carries the direction, so no display-offset conversion is needed
        # and there is no fixed bucket-id range.
        # Create a close_position command
        close_command = {
            'command': 'close_position',
            'timestamp': datetime.now().isoformat(),
            'params': {
                'symbol': symbol,
                'bucket_group': bucket_group,
                'bucket_id': bucket_id,
                'close_covered_calls': close_covered_calls
            }
        }

        # Write command to Firestore
        bot_ref.update({
            'pending_command': close_command
        })

        return {
            'success': True,
            'message': f'Close position command sent for {symbol} (bucket {bucket_group}-{bucket_id}). Bot will process it on next update cycle.'
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/create-position")
async def create_position(request: Request):
    """
    Create a new position (buy 100 shares + sell covered call immediately).

    This bypasses all SMA/momentum checks and creates a position at the current market price.
    Uses SMA crossover configuration: profit target = 2.0x ATR, 5% stop loss.

    Request body:
        {
            "client_id": 4,          # preferred: the bot's client_id
            "bot_id": 2,             # legacy alternative: 1-indexed position in bots.json
            "symbol": "NVDA"         # optional; must match the resolved bot's config
        }

    Returns:
        JSON with success status and message. 409 when the market is closed
        (#98) — nothing is queued in that case.
    """
    try:
        body = await request.json()

        # Resolve to exactly one bot; refuses a client_id/symbol mismatch
        # instead of writing the command to the wrong bot. The symbol is
        # optional and defaults to the resolved bot's configured symbol.
        target = resolve_bot_target(body)
        client_id = target["client_id"]
        symbol = target["symbol"]

        # #98: refuse outside market hours before any Firestore write, so
        # the response can no longer claim success for a command the bot
        # will refuse (or silently hold until the open).
        _require_market_open(target, "Cannot create position")

        db = firestore.Client()

        # #228: refuse manual creates while the bot is in strategy-switch
        # manage-only mode (bot-side enter_bucket guard) — before any write,
        # so the response never claims success for a command that will refuse.
        _mismatch = _strategy_mismatch_detail(db, symbol)
        if _mismatch:
            raise HTTPException(
                status_code=409,
                detail=f"Cannot create position: {_mismatch} Nothing was queued.",
            )

        # Update Firestore to trigger bot to create position
        bot_ref = db.collection('bots').document(f'bot_{client_id}')

        # Check if bot document exists, create if not
        bot_doc = bot_ref.get()
        if not bot_doc.exists:
            # Create initial bot document
            bot_ref.set({
                'bot_id': client_id,
                'client_id': client_id,
                'symbol': symbol,
                'created_at': datetime.now().isoformat(),
                'pending_command': None
            })

        cmd_timestamp = datetime.now().isoformat()

        # Create a create_position command
        create_command = {
            'command': 'create_position',
            'timestamp': cmd_timestamp,
            'params': {
                'symbol': symbol,
                'quantity': 100,  # Always 100 shares for covered calls
                'side': 'long',
                'sell_covered_call_immediately': True,
                'use_sma_config': True  # Use SMA crossover config (2.0x ATR target, 5% stop)
            }
        }

        # Write command to Firestore (use set with merge to handle both create and update)
        bot_ref.set({
            'pending_command': create_command
        }, merge=True)

        return {
            'success': True,
            'command_timestamp': cmd_timestamp,
            'message': f'Create position command sent for {symbol} (100 shares + covered call). Bot will process it on next update cycle.'
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/bot-command-status/{client_id}")
async def get_bot_command_status(client_id: int):
    """
    Get the pending command and last command execution status for a bot.
    Used by the dashboard UI to monitor real-time command processing (bots #342).

    Returns:
        {
            "success": True,
            "client_id": client_id,
            "pending_command": dict or None,
            "last_command_received": dict or None,
            "last_command_result": dict or None,
            "has_active_position": bool
        }
    """
    try:
        db = firestore.Client()
        bot_ref = db.collection('bots').document(f'bot_{client_id}')
        doc = bot_ref.get()
        if not doc.exists:
            return {
                "success": True,
                "client_id": client_id,
                "pending_command": None,
                "last_command_received": None,
                "last_command_result": None,
                "has_active_position": False
            }

        data = doc.to_dict() or {}
        has_active_position = bool(data.get("active_position"))
        if not has_active_position:
            for k, v in data.items():
                if k.startswith("bucket") and isinstance(v, dict):
                    if v.get("entryPrice") is not None and v.get("quantity"):
                        has_active_position = True
                        break

        return {
            "success": True,
            "client_id": client_id,
            "pending_command": data.get("pending_command"),
            "last_command_received": data.get("last_command_received"),
            "last_command_result": data.get("last_command_result"),
            "has_active_position": has_active_position
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/bot-control/current-profile")
async def get_current_profile():
    """
    Get current trading profile from VM bot control API.

    This endpoint proxies the request to the VM's bot control API to determine
    if the trading bots are running in paper (test) or live (real money) mode.

    Flow:
    1. Dashboard frontend calls this endpoint
    2. Cloud Run backend proxies to VM (BOT_CONTROL_API_URL; https or private/loopback only)
    3. VM reads /home/i030983/.trading_profile file
    4. Returns profile to dashboard

    Returns:
        JSON: {"profile": "paper" or "live"}

    Raises:
        HTTPException(502): If VM is unreachable (Issue #97 / AC2 fail-closed contract)
    """
    try:
        import httpx
        logger.info("[PROFILE] Fetching current profile from VM")

        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.get(
                f'{_bot_control_base_url()}/current-profile',
                headers=_bot_control_headers()
            )
            response.raise_for_status()
            data = response.json()

            logger.info(f"[PROFILE] Current profile: {data.get('profile', 'unknown')}")
            return data

    except httpx.HTTPError as e:
        logger.error(f"[PROFILE] VM Bot Control API unreachable: {e}")
        raise HTTPException(
            status_code=502,
            detail=f"VM Bot Control API unreachable: {e}"
        )
    except Exception as e:
        logger.error(f"[PROFILE] Unexpected error communicating with VM: {e}")
        raise HTTPException(
            status_code=502,
            detail=f"VM Bot Control API unreachable: {e}"
        )

@app.post("/api/bot-control/switch-profile")
async def switch_profile(request: Request):
    """
    Switch trading profile (paper ↔ live) via Bot Control API on VM.

    CRITICAL SAFETY FEATURE: This endpoint checks for open positions before
    allowing the profile switch. This prevents accidentally switching to live
    mode while test positions are open, or switching to paper mode while real
    money positions are active.

    COMPLIANCE: All switch attempts are logged to Firestore for audit trail.

    Flow:
    1. Dashboard sends switch request with {"profile": "paper" or "live"}
    2. Backend queries Firestore bot_overview for open positions
    3. If ANY positions exist (shares > 0), return HTTP 400 error
    4. If no positions, proxy request to VM API
    5. VM updates profile file and restarts bots
    6. Log switch attempt to Firestore audit trail
    7. Return success to frontend

    Safety checks:
    - Profile validation (only "paper" or "live")
    - Position blocking (cannot switch with open positions)
    - VM-side rate limiting (5-second cooldown)

    Request body:
        {"profile": "paper" or "live"}

    Returns:
        JSON: {
            "status": "success/error",
            "profile": "paper" or "live",
            "message": "...",
            "profile_confirmed": true/false
        }

    Raises:
        HTTPException:
            400: Invalid profile or open positions exist
            500: VM API communication failure
    """
    # Initialize variables for audit trail
    switch_attempt = {
        'timestamp': datetime.now(),
        'status': 'failed',
        'from_profile': None,
        'to_profile': None,
        'user_ip': request.client.host if request.client else 'unknown',
        'positions_blocked': False,
        'position_count': 0,
        'error_message': None
    }

    try:
        # Parse request body
        body = await request.json()
        profile = body.get('profile')
        switch_attempt['to_profile'] = profile

        logger.info(f"[SWITCH-PROFILE] Request to switch to: {profile}")

        # Get current profile first (for audit trail)
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                current_response = await client.get(
                    f'{_bot_control_base_url()}/current-profile',
                    headers=_bot_control_headers()
                )
                if current_response.status_code == 200:
                    current_data = current_response.json()
                    switch_attempt['from_profile'] = current_data.get('profile', 'unknown')
                    logger.info(f"[SWITCH-PROFILE] Current profile: {switch_attempt['from_profile']}")
        except Exception as e:
            logger.warning(f"[SWITCH-PROFILE] Could not fetch current profile: {e}")
            switch_attempt['from_profile'] = 'unknown'

        # Validate profile parameter
        if profile not in ['paper', 'live']:
            switch_attempt['error_message'] = f"Invalid profile: {profile}"
            logger.error(f"[SWITCH-PROFILE] Invalid profile requested: {profile}")
            raise HTTPException(status_code=400, detail="Invalid profile. Must be 'paper' or 'live'")

        # CRITICAL SAFETY CHECK: Query Firestore for open positions
        # Standardized on canonical 'bot_overview/current' (Issue #112).
        # This prevents switching modes with active positions which could cause:
        # - Confusion about which positions are real vs test
        # - Incorrect P&L calculations
        # - Risk management issues
        logger.info("[SWITCH-PROFILE] Checking for open positions in Firestore (bot_overview/current)...")

        total_positions = 0
        position_details = []

        try:
            db = firestore.Client()
            bot_overview = db.collection('bot_overview').document('current').get()
        except Exception as e:
            switch_attempt['positions_blocked'] = True
            switch_attempt['error_message'] = f"Firestore query error: {e}"
            logger.error(f"[SWITCH-PROFILE] BLOCKED: Firestore query for bot_overview/current failed: {e}")
            raise HTTPException(
                status_code=500,
                detail=f"Cannot switch profile: failed to query positions from Firestore ({e}). Fail-closed gate blocked switch."
            )

        if not bot_overview.exists:
            switch_attempt['positions_blocked'] = True
            switch_attempt['error_message'] = "bot_overview/current document does not exist"
            logger.warning("[SWITCH-PROFILE] BLOCKED: bot_overview/current document does not exist (fail-closed)")
            raise HTTPException(
                status_code=400,
                detail="Cannot switch profile: bot_overview/current document does not exist. Fail-closed verification gate blocked switch."
            )

        data = bot_overview.to_dict() or {}

        def _bucket_shares_open(bucket_dict: Dict) -> tuple[float, bool]:
            shares_val = float(bucket_dict.get('shares', 0) or bucket_dict.get('quantity', 0) or 0.0)
            entry_val = bucket_dict.get('entryPrice') if 'entryPrice' in bucket_dict else bucket_dict.get('entry_price')
            # A bucket whose entryPrice was explicitly cleared to None is a
            # cleared shell (Firestore merge=True can leave stale quantity
            # behind) unless entryPrice itself is active (> 0).
            explicitly_cleared = (
                ('entryPrice' in bucket_dict or 'entry_price' in bucket_dict)
                and bucket_dict.get('entryPrice') is None
                and bucket_dict.get('entry_price') is None
            )
            active_entry = entry_val is not None and float(entry_val or 0) > 0
            return shares_val, active_entry or (not explicitly_cleared and abs(shares_val) > 0)

        # 1. Parse legacy list shape: data['bots'] = [...]
        bots_list = data.get('bots')
        if isinstance(bots_list, list):
            for bot in bots_list:
                bot_name = bot.get('name', 'Unknown')
                for bucket in bot.get('buckets', []):
                    shares, has_shares = _bucket_shares_open(bucket)
                    opt_state = str(bucket.get('optionState') or bucket.get('option_state') or '').upper()
                    has_option = (
                        bucket.get('option_sold') is True
                        or bucket.get('optionSold') is True
                        or opt_state in ('OPEN', 'CLOSING', 'RECONCILE_FAILED', 'UNRECOVERABLE')
                        or float(bucket.get('optionContracts', 0) or bucket.get('option_contracts', 0) or 0.0) > 0
                    )
                    if has_shares or has_option:
                        total_positions += 1
                        symbol = bucket.get('symbol', 'Unknown')
                        bucket_type = bucket.get('bucket_type', 'Unknown')
                        desc = f"{bot_name}/{bucket_type}: {shares} shares of {symbol}"
                        if has_option:
                            desc += f" (open option contract, state={opt_state or 'active'}, strike={bucket.get('optionStrike', 'unknown')})"
                        position_details.append(desc)

        # 2. Parse canonical dictionary shape written by dashboard.py:
        # {'data': {'bot4': {'bucket1': {'entryPrice': ..., 'quantity': ..., 'optionSold': ...}}, ...}}
        # or flat dictionary of bot entries.
        bot_dict = data.get('data') if isinstance(data.get('data'), dict) else None
        if bot_dict is None and not isinstance(bots_list, list):
            bot_dict = {
                k: v for k, v in data.items()
                if k not in ('updated_at', 'data') and isinstance(v, dict)
            }

        if isinstance(bot_dict, dict):
            for bot_key, bot_info in bot_dict.items():
                if not isinstance(bot_info, dict):
                    continue
                bot_symbol = bot_info.get('symbol', bot_key)
                bot_name = bot_info.get('name', bot_info.get('botName', bot_key))

                # Check top-level bot shares
                top_shares = float(bot_info.get('shares', 0) or bot_info.get('quantity', 0) or 0.0)
                if abs(top_shares) > 0:
                    total_positions += 1
                    position_details.append(f"{bot_name}: {top_shares} shares of {bot_symbol}")

                # Check per-bucket entries
                for b_key, b_val in bot_info.items():
                    if b_key.startswith('bucket') and isinstance(b_val, dict):
                        shares, has_shares = _bucket_shares_open(b_val)
                        opt_state = str(b_val.get('optionState') or b_val.get('option_state') or '').upper()
                        has_option = (
                            b_val.get('option_sold') is True
                            or b_val.get('optionSold') is True
                            or opt_state in ('OPEN', 'CLOSING', 'RECONCILE_FAILED', 'UNRECOVERABLE')
                            or float(b_val.get('optionContracts', 0) or b_val.get('option_contracts', 0) or 0.0) > 0
                        )
                        if has_shares or has_option:
                            total_positions += 1
                            sym = b_val.get('symbol', bot_symbol)
                            desc = f"{bot_name}/{b_key}: {shares} shares of {sym}"
                            if has_option:
                                desc += f" (open option contract, state={opt_state or 'active'}, strike={b_val.get('optionStrike', 'unknown')})"
                            position_details.append(desc)

        # Update audit trail with position info
        switch_attempt['position_count'] = total_positions
        switch_attempt['position_details'] = position_details

        # Block profile switch if ANY positions are open
        if total_positions > 0:
            switch_attempt['positions_blocked'] = True
            switch_attempt['error_message'] = f"{total_positions} open position(s)"

            logger.warning(f"[SWITCH-PROFILE] BLOCKED: {total_positions} open position(s) found in bot_overview/current")
            logger.warning(f"[SWITCH-PROFILE] Positions: {position_details}")

            # Show first 3 positions in error message
            positions_str = "; ".join(position_details[:3])
            if len(position_details) > 3:
                positions_str += f" and {len(position_details) - 3} more"

            raise HTTPException(
                status_code=400,
                detail=f"Cannot switch profile: {total_positions} open position(s). Close all positions first. ({positions_str})"
            )

        logger.info("[SWITCH-PROFILE] ✓ Position check passed: No open positions found in bot_overview/current")

        # No positions - safe to proceed with switch
        logger.info(f"[SWITCH-PROFILE] Forwarding switch request to VM API (profile={profile})")

        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                f'{_bot_control_base_url()}/switch-profile',
                json={'profile': profile},
                headers=_bot_control_headers()
            )

            # Parse response body (even if error status)
            result = response.json()

            logger.info(f"[SWITCH-PROFILE] VM response status={response.status_code}: {result.get('status')} - {result.get('message')}")

            # Check if VM returned an error
            if response.status_code != 200 or result.get('status') == 'error':
                # VM returned error - extract the actual error message
                error_msg = result.get('message', f'VM returned status {response.status_code}')
                switch_attempt['error_message'] = error_msg
                logger.warning(f"[SWITCH-PROFILE] VM rejected request: {error_msg}")
                raise HTTPException(status_code=400, detail=error_msg)

            # SUCCESS
            switch_attempt['status'] = 'success'
            switch_attempt['profile_confirmed'] = result.get('profile_confirmed', False)
            logger.info(f"[SWITCH-PROFILE] ✅ SUCCESS: Profile switched to {profile}")

            return result

    except HTTPException as e:
        # Re-raise HTTP exceptions (validation errors, position blocking)
        switch_attempt['error_message'] = str(e.detail)
        raise
    except httpx.HTTPError as e:
        switch_attempt['error_message'] = f"VM API error: {str(e)}"
        logger.error(f"[SWITCH-PROFILE] VM API communication failed: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to communicate with bot control API: {str(e)}")
    except Exception as e:
        switch_attempt['error_message'] = f"Unexpected error: {str(e)}"
        logger.error(f"[SWITCH-PROFILE] Unexpected error: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        # ALWAYS log to Firestore audit trail (success or failure)
        try:
            db = firestore.Client()
            audit_ref = db.collection('profile_switch_audit').add(switch_attempt)
            logger.info(f"[SWITCH-PROFILE] Audit trail logged: {audit_ref[1].id}")
        except Exception as audit_error:
            # Don't fail the request if audit logging fails, but log the error
            logger.error(f"[SWITCH-PROFILE] Failed to write audit trail: {audit_error}")

@app.get("/api/bot-control/profile-audit")
async def get_profile_audit(limit: int = 50):
    """
    Get profile switch audit trail from Firestore.

    Returns recent profile switch attempts (both successful and failed) for
    compliance and troubleshooting purposes.

    Query Parameters:
        limit: Maximum number of records to return (default: 50, max: 200)

    Returns:
        JSON: {
            "total": 15,
            "switches": [
                {
                    "id": "abc123",
                    "timestamp": "2026-08-16T10:30:00Z",
                    "status": "success",
                    "from_profile": "paper",
                    "to_profile": "live",
                    "user_ip": "192.168.1.100",
                    "positions_blocked": false,
                    "position_count": 0,
                    "error_message": null
                }
            ]
        }
    """
    try:
        # Validate limit
        limit = min(max(1, limit), 200)

        logger.info(f"[AUDIT] Fetching profile switch audit trail (limit={limit})")

        db = firestore.Client()

        # Query audit trail, ordered by timestamp descending
        audit_docs = (
            db.collection('profile_switch_audit')
            .order_by('timestamp', direction=firestore.Query.DESCENDING)
            .limit(limit)
            .stream()
        )

        switches = []
        for doc in audit_docs:
            data = doc.to_dict()
            # Convert Firestore timestamp to ISO string
            if 'timestamp' in data and data['timestamp']:
                data['timestamp'] = data['timestamp'].isoformat()
            switches.append({
                'id': doc.id,
                **data
            })

        logger.info(f"[AUDIT] Retrieved {len(switches)} audit records")

        return {
            'total': len(switches),
            'switches': switches
        }

    except Exception as e:
        logger.error(f"[AUDIT] Failed to fetch audit trail: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to fetch audit trail: {str(e)}")

# Legacy /api/bot-control/status endpoint removed (2026-08-16)
# This endpoint checked Firestore heartbeats for old nvda-bot/msft-bot services
# Now using bot overview data directly in frontend (nvda_focus.js)
# for real-time bot status checks

# ============================================================================
#  Per-Bot Runtime Control & Promotion/Demotion Proxy Endpoints (Phase 5 / Issue #113)
# ============================================================================

def _validate_bot_name(bot_name: str) -> str:
    """Ensure bot_name contains only alphanumeric characters, underscores, and dashes."""
    if not bot_name or not re.match(r'^[a-zA-Z0-9_\-]+$', bot_name):
        raise HTTPException(status_code=400, detail=f"Invalid bot name format: {bot_name}")
    return bot_name


async def _proxy_to_bot_control(
    method: str,
    path: str,
    json_data: Optional[Dict[str, Any]] = None,
    timeout: float = 30.0,
) -> Any:
    """Forward a request to the VM Bot Control API with authentication headers.

    Raises HTTPException(502) if VM is unreachable (Issue #97 / AC2) or forwards
    the VM's status code and error details.
    """
    base_url = _bot_control_base_url()
    target_url = f"{base_url}{path}"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.request(
                method=method,
                url=target_url,
                headers=_bot_control_headers(),
                json=json_data,
            )
            # Pass through non-2xx status codes with their JSON payload intact
            if response.is_error:
                try:
                    payload = response.json()
                    return JSONResponse(status_code=response.status_code, content=payload)
                except Exception:
                    return JSONResponse(status_code=response.status_code, content={"detail": response.text})
            return response.json()
    except httpx.HTTPError as exc:
        logger.error(f"[BOT-CONTROL-PROXY] VM unreachable at {target_url}: {exc}")
        raise HTTPException(
            status_code=502,
            detail=f"VM Bot Control API unreachable: {exc}"
        )
    except Exception as exc:
        logger.error(f"[BOT-CONTROL-PROXY] Unexpected error contacting VM: {exc}")
        raise HTTPException(
            status_code=502,
            detail=f"VM Bot Control API error: {exc}"
        )


@app.post("/api/bot-control/bots/{bot_name}/enable")
async def proxy_enable_bot(bot_name: str, request: Request):
    """Proxy enable request to VM bot control API."""
    _validate_bot_name(bot_name)
    data = None
    try:
        data = await request.json()
    except Exception:
        pass
    return await _proxy_to_bot_control("POST", f"/api/bot-control/bots/{bot_name}/enable", json_data=data)


@app.post("/api/bot-control/bots/{bot_name}/disable")
async def proxy_disable_bot(bot_name: str, request: Request):
    """Proxy disable request to VM bot control API."""
    _validate_bot_name(bot_name)
    data = None
    try:
        data = await request.json()
    except Exception:
        pass
    return await _proxy_to_bot_control("POST", f"/api/bot-control/bots/{bot_name}/disable", json_data=data)


@app.post("/api/bot-control/bots/{bot_name}/reset-override")
async def proxy_reset_bot_override(bot_name: str, request: Request):
    """Proxy reset-override request to VM bot control API."""
    _validate_bot_name(bot_name)
    data = None
    try:
        data = await request.json()
    except Exception:
        pass
    return await _proxy_to_bot_control("POST", f"/api/bot-control/bots/{bot_name}/reset-override", json_data=data)


@app.post("/api/bot-control/bots/{bot_name}/promote")
async def proxy_promote_bot(bot_name: str, request: Request):
    """Proxy promote request with 5 pre-flight gates to VM bot control API."""
    _validate_bot_name(bot_name)
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Missing JSON body for promote")
    return await _proxy_to_bot_control("POST", f"/api/bot-control/bots/{bot_name}/promote", json_data=data, timeout=30.0)


@app.post("/api/bot-control/bots/{bot_name}/demote")
async def proxy_demote_bot(bot_name: str, request: Request):
    """Proxy demote request (Path A: flat demotion) to VM bot control API."""
    _validate_bot_name(bot_name)
    data = None
    try:
        data = await request.json()
    except Exception:
        pass
    return await _proxy_to_bot_control("POST", f"/api/bot-control/bots/{bot_name}/demote", json_data=data, timeout=30.0)


@app.post("/api/bot-control/bots/{bot_name}/emergency-flatten-and-demote")
async def proxy_emergency_flatten_bot(bot_name: str, request: Request):
    """Proxy emergency flatten & demote request (Path B) to VM bot control API."""
    _validate_bot_name(bot_name)
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Missing JSON body for emergency flatten")
    return await _proxy_to_bot_control("POST", f"/api/bot-control/bots/{bot_name}/emergency-flatten-and-demote", json_data=data, timeout=60.0)


@app.get("/api/bot-control/verify-flatness/{symbol}")
@app.get("/api/verify-flatness/{symbol}")
async def proxy_verify_flatness(symbol: str):
    """Proxy flatness verification check to VM bot control API."""
    clean_sym = symbol.strip().upper()
    if not clean_sym.isalnum():
        raise HTTPException(status_code=400, detail=f"Invalid symbol: {symbol}")
    return await _proxy_to_bot_control("GET", f"/api/verify-flatness/{clean_sym}", timeout=15.0)


# ============================================================================
#  Fleet Emergency Controls (Issue #493) - dashboard proxies only.
#  The confirmation contract is enforced by the VM bot control API; these
#  routes only forward the operator's explicit payload and never weaken it.
# ============================================================================

@app.post("/api/bot-control/fleet/cancel-all")
async def proxy_fleet_cancel_all(request: Request):
    """Proxy fleet cancel-all (stage 1 kill switch) to the VM bot control API."""
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Missing JSON body for fleet cancel-all")
    return await _proxy_to_bot_control("POST", "/api/bot-control/fleet/cancel-all", json_data=data, timeout=30.0)


@app.post("/api/bot-control/fleet/flatten-all")
async def proxy_fleet_flatten_all(request: Request):
    """Proxy fleet flatten-all (stage 2 escalation) to the VM bot control API."""
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Missing JSON body for fleet flatten-all")
    return await _proxy_to_bot_control("POST", "/api/bot-control/fleet/flatten-all", json_data=data, timeout=60.0)


@app.post("/api/bot-control/fleet/clear")
async def proxy_fleet_clear(request: Request):
    """Proxy explicit fleet clear (re-enable entries) to the VM bot control API."""
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Missing JSON body for fleet clear")
    return await _proxy_to_bot_control("POST", "/api/bot-control/fleet/clear", json_data=data, timeout=30.0)


@app.get("/api/bot-control/fleet/status")
async def proxy_fleet_status():
    """Proxy the fleet kill-switch ledger status to the VM bot control API."""
    return await _proxy_to_bot_control("GET", "/api/bot-control/fleet/status", timeout=15.0)


# ============================================================================
#  Learning Candidates API Routes (Adaptive Learning System)
# ============================================================================

def _fetch_audit_status_map(db) -> Dict[str, str]:
    """Live ``audit_findings`` status by dedup key (source of truth).

    Learning rows carry a snapshot of the auditor status from fold time;
    closures that bypass /audit-review (aged_out, auditor-side resolutions)
    never updated that snapshot. Joining live status at read time makes the
    queue agree with /audit-review regardless of closure path. Best-effort:
    any failure returns {} and callers fall back to snapshot logic.
    """
    try:
        out: Dict[str, str] = {}
        for doc in db.collection("audit_findings").stream():
            rec = doc.to_dict() or {}
            key = rec.get("key") or getattr(doc, "id", None)
            if key:
                out[str(key)] = str(rec.get("status") or "").lower()
        return out
    except Exception:
        return {}


def _is_resolved_auditor_observation(
    finding: Dict[str, Any],
    audit_status_by_key: Optional[Dict[str, str]] = None,
) -> bool:
    """True for auditor findings that are already closed in the ops queue.

    The Trade Log Auditor keeps every finding — including resolved ones — in
    ``audit_findings``, which is surfaced by ``/audit-review``. A resolved finding
    has no strategy change left to approve, so it must not be re-reviewed as a
    learning candidate. Earlier nightly runs folded some of them into
    ``learning_candidates``; detect those legacy rows by the auditor evidence
    status or the ``[RESOLVED]`` title prefix and hide them here rather than
    deleting them, so the audit trail stays intact.

    When ``audit_status_by_key`` (live audit_findings status by dedup key) is
    supplied and contains this row's dedup key, the live source status wins
    over every snapshot marker: resolved/dismissed hides, open/recurring
    shows. Reopening happens in /audit-review (source flips to recurring),
    which is the only correct way back into the queue.
    """
    evidence = finding.get("evidence") or {}
    if not isinstance(evidence, dict):
        return False
    from_auditor = (
        str(evidence.get("source") or "").lower() == "trade_log_auditor"
        or str(finding.get("source_agent") or "").lower() == "trade_log_auditor"
        # Both auditor producers (learning_engine digest and classifier) prefix
        # their finding IDs with `audit_`; legacy rows may lack source metadata.
        or str(finding.get("finding_id") or "").startswith("audit_")
    )
    if not from_auditor:
        return False
    if audit_status_by_key:
        dedup_key = evidence.get("dedup_key")
        live = audit_status_by_key.get(str(dedup_key)) if dedup_key else None
        if live is not None:
            return live in ("resolved", "dismissed")
    # /audit-review mirrors resolve/dismiss/reopen onto derived learning rows as
    # explicit markers. A newer operator restore wins over an older suppression.
    suppressed_at = str(finding.get("suppressed_at") or "")
    restored_at = str(finding.get("restored_at") or "")
    if finding.get("suppressed_by_audit") and restored_at <= suppressed_at:
        return True

    status = str(evidence.get("status") or "").lower()
    title = str(finding.get("title") or "")
    return status in ("resolved", "dismissed") or title.startswith(
        ("[RESOLVED]", "[DISMISSED]")
    )


def _sync_learning_rows_for_audit_decision(
    db, key: str, decision_name: str, target: str, reason: str, now: str
) -> int:
    """Mirror an /audit-review decision onto every derived learning candidate.

    Both auditor producers stamp ``evidence.dedup_key`` with the audit finding's
    key, so one query catches the nightly digest rows and the classifier's
    deterministically-id'd proposals. Without this, a find resolved in
    ``/audit-review`` stays active in Learning & Analysis until a later digest
    happens to republish it — and a reopen stays hidden until the same happens.
    """
    try:
        query = db.collection("learning_candidates").where(
            filter=firestore.FieldFilter("evidence.dedup_key", "==", key)
        )
        docs = query.stream()
    except Exception:
        # Restricted clients and test doubles may not support field queries;
        # filtering a full stream is slower but still safe (never a wrong row).
        docs = db.collection("learning_candidates").stream()
    updated = 0
    for doc in docs:
        data = doc.to_dict() or {}
        evidence_key = (data.get("evidence") or {}).get("dedup_key") if isinstance(
            data.get("evidence"), dict
        ) else None
        if str(evidence_key or "") != key:
            continue
        patch: Dict[str, Any] = {"audit_status": target, "suppressed_at": now}
        reopened = decision_name == "reopen"
        patch["suppressed_by_audit"] = not reopened
        patch["suppressed_reason"] = "" if reopened else reason
        if reopened:
            patch["restored_at"] = now
        evidence = data.get("evidence")
        if isinstance(evidence, dict):
            evidence = dict(evidence)
            evidence["status"] = target
            patch["evidence"] = evidence
        title = str(data.get("title") or "")
        for prefix in ("[RESOLVED] ", "[DISMISSED] "):
            if title.startswith(prefix):
                patch["title"] = title[len(prefix):]
                break
        try:
            doc.reference.update(patch)
            updated += 1
        except Exception:
            # The audit decision itself is authoritative; a mirror failure must
            # not roll it back or hide the response from the operator.
            pass
    return updated


#: Terminal-but-retained states for learning candidates. Records are never deleted.
#: Structured exit-surface decisions are also terminal: they record why a card
#: was accepted/deferred/routed, so the active queue must not keep showing it.
LEARNING_ARCHIVED_STATUSES = {
    "archived", "expired", "keep_as_is", "backtest_buffer", "fix_telemetry",
}
# ``pending_review`` is accepted as a *restore* decision so retained records can be
# returned to the active queue without deleting or recreating the document.
LEARNING_DECISIONS = {
    "approved", "modified", "rejected", "archived", "expired", "pending_review",
    # Structured exit-surface review outcomes. These are decision-only states:
    # no config is applied and no telemetry is rewritten on the server.
    "keep_as_is", "backtest_buffer", "fix_telemetry",
}


@app.get("/learning-review", response_class=HTMLResponse)
async def learning_review_page():
    """Serve the learning review dashboard page."""
    learning_review_path = os.path.join(TEMPLATES_DIR, "learning_review.html")
    try:
        return FileResponse(learning_review_path)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Learning review page not found")


@app.get("/api/learning-candidates")
async def get_learning_candidates(status: Optional[str] = None,
                                  response: Response = None,
                                  request: Request = None):
    """
    Get learning candidates from Firestore, excluding auditor findings that are
    already resolved in ``audit_findings`` (review them at ``/audit-review``).

    By default `archived`/`expired` candidates are hidden. Pass ``status`` as
    ``archived``, ``expired``, ``pending_review`` or ``all`` to inspect retained
    history without deleting any records.

    Returns:
        {
            "findings": [
                {
                    "finding_id": "TIME_15",
                    "type": "eliminate",
                    "priority": "high",
                    "title": "Avoid trading at 15:00",
                    "description": "...",
                    "evidence": {...},
                    "proposed_rule": {...},
                    "backtest_results": {...},
                    "status": "pending_review",
                    "created_at": "2026-06-05T22:00:00"
                },
                ...
            ]
        }
    """
    # Phase 4: browser session required (no unauthenticated reads, no
    # machine-key reads) — mirrors the audit-status endpoint guard.
    if not is_valid_session(
            request.cookies.get("dashboard_session") if request else None):
        raise HTTPException(status_code=401, detail="Unauthorized")
    try:
        db = firestore.Client()
        findings_ref = db.collection("learning_candidates")

        # Get all documents
        docs = findings_ref.stream()
        audit_status_by_key = _fetch_audit_status_map(db)
        findings = []
        suppressed_resolved = 0
        status_filter = (status or "").strip().lower()

        for doc in docs:
            data = doc.to_dict() or {}
            if _is_resolved_auditor_observation(data, audit_status_by_key):
                suppressed_resolved += 1
                continue
            doc_status = str(data.get("status") or "pending_review")
            if not status_filter:
                if doc_status in LEARNING_ARCHIVED_STATUSES:
                    continue
            elif status_filter != "all" and doc_status != status_filter:
                continue
            findings.append(data)

        # Sort by severity score (desc), then priority label
        # (critical -> high -> medium -> low -> opportunity), then created
        # date. priority_score is the writers' severity signal; sorting on
        # the label alone buried score-0 criticals under score-95
        # observations. Missing/non-numeric scores count as 0.
        priority_order = {"critical": 0, "high": 1, "medium": 2, "low": 3,
                          "opportunity": 4}

        def _neg_score(finding):
            try:
                return -float(finding.get("priority_score") or 0)
            except (TypeError, ValueError):
                return 0.0

        findings.sort(key=lambda x: (
            _neg_score(x),
            priority_order.get(x.get("priority", "low"), 3),
            str(x.get("created_at") or "")
        ), reverse=False)

        if response:
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"

        return {
            "findings": findings,
            "status_filter": status_filter or "active",
            "suppressed_resolved_auditor_observations": suppressed_resolved,
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch learning candidates: {str(e)}")


# Phase 9 field-ownership policy, mirrored from tradingbot-bots
# ``trading/correction_policy.owner_for`` (the bot re-derives the owner at
# apply time, so this tagging only needs to match for evidence/escalation).
_LEARNING_DERIVED_CONFIG_KEYS = frozenset({
    "use_sma_slope_exit", "trend_capture_residence", "exit_on_regime_flip_to_bear",
    "max_hold_hours", "threshold_coordination.max_hold_hours",
    "exit_logic.use_sma_slope_exit", "exit_logic.trend_capture_residence",
    "use_option_midpoint_unwinds", "option_midpoint_timeout_sec",
})
_LEARNING_DECODER_FIELDS = frozenset({
    "stop_loss_threshold", "use_atr_targets", "use_covered_calls",
    "threshold_coordination.take_profit_without_call_atr",
    "threshold_coordination.overnight_gap_action",
    "threshold_coordination.enable_opportunity_exit",
})
_LEARNING_ARCHETYPE_FIELDS = frozenset({"stop_loss_atr_mult"})


def _learning_field_owner(field: str) -> str:
    """Mirror of bots ``correction_policy.owner_for`` for ledger evidence."""
    if not isinstance(field, str) or not field.strip():
        return "learning"
    f = field.strip()
    if f in _LEARNING_DERIVED_CONFIG_KEYS:
        return "decoder"
    if f == "adaptive_pnl" or f.startswith("adaptive_pnl."):
        return "adaptive"
    if f in _LEARNING_DECODER_FIELDS or f.startswith("threshold_coordination."):
        return "decoder"
    if f in _LEARNING_ARCHETYPE_FIELDS or f.startswith("archetype."):
        return "archetype"
    return "learning"


def _emit_learning_approval_ledger(db, finding_id: str, candidate, user_notes: str) -> int:
    """Phase 9 M5 (tools#189 review): on human approval, write one
    ``applied_changes`` ledger record per proposed config field so the running
    bot's governance refresh picks the approval up and auto-applies
    learning-owned fields. Mirrors bots ``LearningEngine._emit_approval_ledger_records``
    (which only runs in-process in the bot) — the dashboard is the only UI that
    approves findings, so it must emit here. Best-effort: ledger failures are
    logged and never fail the approval itself. Returns records emitted."""
    try:
        if not isinstance(candidate, dict):
            return 0
        changes = candidate.get("config_changes") or {}
        if not isinstance(changes, dict) or not changes:
            return 0
        symbol = candidate.get("symbol") or ""
        candidate_evidence = candidate.get("evidence") or {}
        if not isinstance(candidate_evidence, dict):
            candidate_evidence = {}
        origin_finding = (
            candidate_evidence.get("dedup_key")
            or candidate_evidence.get("origin_finding")
            or finding_id
        )
        config_fingerprint = candidate.get("config_fingerprint", "") or ""

        def _short_hash(seed: str) -> str:
            return hashlib.sha256(str(seed).encode("utf-8")).hexdigest()[:8]

        emitted = 0
        for field, new_value in changes.items():
            owner = _learning_field_owner(field)
            doc_id = (
                f"learning_{_short_hash(field)}_{_short_hash(config_fingerprint)}"
                f"_{uuid.uuid4().hex[:8]}"
            )
            payload = {
                "doc_id": doc_id,
                "engine": "learning",
                "symbol": symbol,
                "field": field,
                "old_value": None,  # resolved by the bot at apply time
                "new_value": new_value,
                "reason": f"learning candidate {finding_id} approved by human",
                "evidence": {
                    "finding_id": finding_id,
                    "origin_finding": origin_finding,
                    "dedup_key": origin_finding,
                    "origin_check": candidate_evidence.get("check_id", ""),
                    "title": candidate.get("title", ""),
                    "user_notes": user_notes,
                    "owner": owner,
                },
                "config_fingerprint": config_fingerprint,
                "owner": owner,
                "status": "approved",
                "decision": "",
                "attempts": 1,
                "applied_at": datetime.now(timezone.utc).isoformat(),
            }
            db.collection("applied_changes").document(doc_id).set(payload)
            emitted += 1
        if emitted:
            logger.info(
                "[LEARNING] Emitted %s ledger record(s) for approved finding %s",
                emitted, finding_id,
            )
        return emitted
    except Exception as e:  # best-effort, mirrors bots ledger contract
        logger.warning("[LEARNING] Failed to emit approval ledger for %s: %s", finding_id, e)
        return 0


class LearningDecision(BaseModel):
    """Request model for learning candidate decision."""
    finding_id: str
    # "approved" | "modified" | "rejected" | "archived" | "expired"
    # | "pending_review" (restore a retained record to the active queue)
    # | "keep_as_is" | "backtest_buffer" | "fix_telemetry" (structured review)
    decision: str
    user_notes: Optional[str] = ""


@app.post("/api/learning-candidates/decision")
async def handle_learning_decision(decision: LearningDecision,
                                   request: Request = None):
    """
    Handle user's decision on a learning candidate.

    Args:
        decision: LearningDecision with finding_id, decision, and optional notes

    Returns:
        {"status": "success", "message": "Finding approved"}
    """
    # Phase 4: browser session required — the X-API-Key machine credential
    # that passes middleware is deliberately not enough to approve learning
    # candidates (mirrors the audit-status endpoint guard).
    if not is_valid_session(
            request.cookies.get("dashboard_session") if request else None):
        raise HTTPException(status_code=401, detail="Unauthorized")

    if decision.decision not in LEARNING_DECISIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported decision: {decision.decision}. "
                   f"Expected one of {sorted(LEARNING_DECISIONS)}",
        )

    # finding_id becomes a Firestore document id; free text is bounded and
    # stripped of control characters before it is stored or rendered.
    finding_id = validate_document_id(decision.finding_id, field="finding_id")
    notes = clean_text(decision.user_notes, field="user_notes")

    try:
        db = firestore.Client()
        doc_ref = db.collection("learning_candidates").document(finding_id)

        # Verify document exists
        doc = doc_ref.get()
        if not doc.exists:
            raise HTTPException(status_code=404, detail="Finding not found")

        # Retained states: archived/expired keep the record in Firestore but remove
        # it from the active review queue (the list/stats endpoints filter it out).
        # INV_OFFSET_AWARE_UTC: audit decisions use UTC too; naive local stamps
        # could sort after a newer UTC suppression and hide a restored row.
        now = datetime.now(timezone.utc).isoformat()
        update_data = {
            "status": decision.decision,
            "user_notes": notes,
            f"{decision.decision}_at": now,
            "decided_at": now,
        }
        if decision.decision == "pending_review":
            # Restore: keep the original decision timestamps as audit history, but
            # clear an audit-side suppression so the row is actually visible again.
            update_data["restored_at"] = now
            existing = doc.to_dict() or {}
            if existing.get("suppressed_by_audit"):
                update_data["suppressed_by_audit"] = False
                update_data["suppressed_reason"] = ""
            # Auditor rows also carry closure stamps inside evidence/title
            # (written by the audit sync/mirror). Clearing only the top-level
            # suppression flag left the read-time resolved filter hiding the
            # restored row forever; clear those too (mirrors _sync reopen).
            evidence = existing.get("evidence")
            if isinstance(evidence, dict) and str(
                evidence.get("status") or ""
            ).lower() in ("resolved", "dismissed"):
                merged_evidence = dict(evidence)
                merged_evidence["status"] = "recurring"
                update_data["evidence"] = merged_evidence
            title = str(existing.get("title") or "")
            for prefix in ("[RESOLVED] ", "[DISMISSED] "):
                if title.startswith(prefix):
                    update_data["title"] = title[len(prefix):]
                    break

        doc_ref.update(update_data)

        # Phase 9 M5: approval must emit applied_changes ledger records or the
        # bot's governance refresh never sees it (tools#189 review). Best-effort
        # — _emit_learning_approval_ledger never raises into the decision.
        ledger_records_emitted = 0
        if decision.decision == "approved":
            candidate_data = doc.to_dict()
            ledger_records_emitted = _emit_learning_approval_ledger(
                db, finding_id, candidate_data, notes
            )

        return {
            "status": "success",
            "message": f"Finding {decision.decision} successfully",
            "finding_id": decision.finding_id,
            "ledger_records_emitted": ledger_records_emitted,
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to process decision: {str(e)}")


@app.get("/api/learning-candidates/stats")
async def get_learning_stats(response: Response = None, request: Request = None):
    """
    Get statistics about learning candidates.

    Returns:
        {
            "total_pending": 5,
            "total_approved": 10,
            "total_rejected": 3,
            "total_archived": 1,
            "total_expired": 2,
            "by_priority": {"high": 2, "medium": 3, "low": 0},
            "by_type": {"eliminate": 3, "amplify": 1, "new_rule": 1,
                        "config_change": 0, "observation": 0},
            "potential_savings": 450.50
        }
    """
    if not is_valid_session(
            request.cookies.get("dashboard_session") if request else None):
        raise HTTPException(status_code=401, detail="Unauthorized")
    try:
        db = firestore.Client()
        findings_ref = db.collection("learning_candidates")
        docs = findings_ref.stream()
        audit_status_by_key = _fetch_audit_status_map(db)

        stats = {
            "total_pending": 0,
            "total_approved": 0,
            "total_modified": 0,
            "total_rejected": 0,
            "total_archived": 0,
            "total_expired": 0,
            "total_keep_as_is": 0,
            "total_backtest_buffer": 0,
            "total_fix_telemetry": 0,
            # Writers emit critical/opportunity as well; buckets must exist or
            # those candidates vanish from the tiles even though they are listed.
            "by_priority": {"critical": 0, "high": 0, "medium": 0, "low": 0,
                            "opportunity": 0},
            "by_type": {"eliminate": 0, "amplify": 0, "new_rule": 0,
                        "config_change": 0, "observation": 0},
            "potential_savings": 0.0
        }

        for doc in docs:
            data = doc.to_dict() or {}
            if _is_resolved_auditor_observation(data, audit_status_by_key):
                # Closed auditor findings belong to /audit-review, not to the
                # learning queue (#269 stats must match the /learning-review list).
                continue
            status = str(data.get("status") or "pending_review")
            if status in LEARNING_ARCHIVED_STATUSES:
                # Retained history: counted separately, excluded from the active
                # queue breakdown so stats agree with the default list view.
                stats[f"total_{status}"] += 1
                continue

            if status == "pending_review":
                stats["total_pending"] += 1
            elif status == "approved":
                stats["total_approved"] += 1
            elif status == "modified":
                stats["total_modified"] += 1
            elif status == "rejected":
                stats["total_rejected"] += 1

            priority = data.get("priority", "low")
            if priority in stats["by_priority"]:
                stats["by_priority"][priority] += 1

            finding_type = data.get("type", "new_rule")
            if finding_type in stats["by_type"]:
                stats["by_type"][finding_type] += 1

            # Potential savings counts ONLY completed authoritative
            # simulations (quick_backtest_eval, non-advisory delta_pnl).
            # Analyzer-authored in_sample_counterfactual_pnl values are
            # unvalidated formulas (50%/30%/100% of losses) and heuristic
            # deltas are advisory estimates — summing either fabricated
            # money the fleet never validated (Phase 3 gate).
            if status == "pending_review" and data.get("backtest_status") == "completed":
                backtest = data.get("backtest_results", {}) or {}
                deltas = backtest.get("deltas", {}) or {}
                if (
                    backtest.get("engine") == "quick_backtest_eval"
                    and backtest.get("advisory") is not True
                    and isinstance(deltas.get("delta_pnl"), (int, float))
                    and deltas["delta_pnl"] > 0
                ):
                    stats["potential_savings"] += deltas["delta_pnl"]

        if response:
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"

        return stats

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch learning stats: {str(e)}")


# ---------------------------------------------------------------------------
# Governance review: exit-governance mirror, applied-changes ledger, adaptive
# engine actions, and the per-session exit-telemetry archive (Phase 6/7/9).
# ---------------------------------------------------------------------------

@app.get("/governance-review", response_class=HTMLResponse)
async def governance_review_page():
    """Serve the governance review dashboard page."""
    governance_path = os.path.join(TEMPLATES_DIR, "governance_review.html")
    try:
        return FileResponse(governance_path)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Governance review page not found")


@app.get("/api/exit-governance")
async def get_exit_governance():
    """
    Get the latest exit-governance mirror payload per symbol (Phase 7 live
    surfacing writes the strategy's decoded ExitDiff to the ``exit_governance``
    collection; this exposes it for the operator's review UI).

    Returns:
        {"governance": [{"symbol": "...", "data": {...}}]}
    """
    try:
        db = firestore.Client()
        docs = db.collection("exit_governance").stream()
        entries = []
        for doc in docs:
            data = doc.to_dict() or {}
            data.setdefault("doc_id", doc.id)
            if "auto_apply_governance" not in data:
                sym = data.get("symbol") or doc.id
                bot_params = load_bot_parameters(sym) if sym else None
                if bot_params and "auto_apply_governance" in bot_params:
                    data["auto_apply_governance"] = bool(bot_params["auto_apply_governance"])
                else:
                    data["auto_apply_governance"] = True  # TradingBotConfig default
            entries.append(data)
        return {"governance": entries}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch exit governance: {str(e)}")


@app.get("/api/applied-changes")
async def get_applied_changes(symbol: str = "", limit: int = 100):
    """
    Get applied-changes ledger records (Phase 9 M1 unified audit trail).

    Args:
        symbol: optional per-symbol filter
        limit: max records returned (newest first)

    Returns:
        {"changes": [{"engine": "...", "field": "...", "old_value": ...,
                      "new_value": ..., "status": ..., "applied_at": ...}]}
    """
    try:
        limit = max(1, min(limit, 500))
        db = firestore.Client()
        docs = db.collection("applied_changes").stream()
        changes = []
        for doc in docs:
            data = doc.to_dict() or {}
            data.setdefault("doc_id", doc.id)
            if symbol and data.get("symbol") != symbol:
                continue
            changes.append(data)
        changes.sort(key=lambda c: str(c.get("applied_at") or ""), reverse=True)
        return {"changes": changes[:limit]}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch applied changes: {str(e)}")


@app.get("/api/adaptive-actions")
async def get_adaptive_actions(limit: int = 100):
    """
    Get adaptive feedback engine actions (``adaptive_action_log``) with
    per-action resolution stats.

    Returns:
        {
            "actions": [ {...}, ... ],
            "stats": [ {"action_type": ..., "resolved": n, "unresolved": n,
                        "fired": n, "win_rate": 0.62} ]
        }
    """
    try:
        limit = max(1, min(limit, 500))
        db = firestore.Client()
        docs = db.collection("adaptive_action_log").stream()
        actions = []
        per_type = {}
        for doc in docs:
            data = doc.to_dict() or {}
            data.setdefault("doc_id", doc.id)
            actions.append(data)
            a_type = data.get("action_type", "unknown")
            bucket = per_type.setdefault(a_type, {"resolved": 0, "unresolved": 0, "wins": 0})
            if (data.get("outcome") or {}).get("resolved"):
                bucket["resolved"] += 1
                if (data.get("outcome") or {}).get("final_pnl", 0) > 0:
                    bucket["wins"] += 1
            else:
                bucket["unresolved"] += 1
        actions.sort(key=lambda a: str(a.get("created_at") or ""), reverse=True)
        stats = []
        for a_type, bucket in sorted(per_type.items()):
            fired = bucket["resolved"] + bucket["unresolved"]
            stats.append({
                "action_type": a_type,
                "fired": fired,
                "resolved": bucket["resolved"],
                "unresolved": bucket["unresolved"],
                "win_rate": round(bucket["wins"] / bucket["resolved"], 3) if bucket["resolved"] else None,
            })
        return {"actions": actions[:limit], "stats": stats}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch adaptive actions: {str(e)}")


def _telemetry_section(data: dict, key: str) -> dict:
    """Read a diagnostic section from the inventory, falling back to the raw
    snapshot for sessions archived before the inventory carried that section."""
    section = (data.get("inventory") or {}).get(key)
    if section is None:
        section = (data.get("snapshot") or {}).get(key)
    return section or {}


def _has_telemetry_analytical_value(data: dict) -> bool:
    inv = data.get("inventory") or {}
    branches = inv.get("branches") or {}
    total_eval = sum(int(b.get("evaluated", 0) or 0) for b in branches.values())
    total_fired = sum(int(b.get("fired", 0) or 0) for b in branches.values())
    adaptive = inv.get("_adaptive_pnl") or {}
    total_eval += int(adaptive.get("evaluated", 0) or 0)
    total_fired += int(adaptive.get("fired", 0) or 0)
    stream = inv.get("_verdict_stream") or {}
    total_contended = sum(int(v or 0) for v in (stream.get("shadowed_satisfied") or {}).values())

    # #495/D3: a shield→trailing max-floor re-attribution changes only the exit
    # label, so it has no evaluated/fired branch counter. #493/B6 guard outcomes
    # are the same kind of label-only surface. Neither may be filtered out as an
    # "empty" session.
    overlap = _telemetry_section(data, "_shield_overlap")
    guard = _telemetry_section(data, "_weekend_guard")
    attribution_events = int(overlap.get("reattributed", 0) or 0)
    attribution_events += sum(int(guard.get(k, 0) or 0) for k in ("exits", "carried", "deferred"))

    return (total_eval + total_fired + total_contended + attribution_events) > 0


@app.get("/api/exit-telemetry/snapshots")
async def get_exit_telemetry_snapshots(symbol: str = "", limit: int = 50, include_empty: bool = False):
    """
    Get the per-session exit-telemetry snapshot archive (Phase 6/7 follow-up).

    Args:
        symbol: optional per-symbol filter
        limit: max sessions returned (newest first)
        include_empty: whether to return zero-activity / unexercised sessions (default False)

    Returns:
        {"sessions": [{"symbol": ..., "session_id": ..., "archived_at": ...,
                       "inventory": {...}}]}
    """
    try:
        limit = max(1, min(limit, 500))
        fetch_limit = min(limit * 3, 500) if not include_empty else limit
        db = firestore.Client()
        docs = db.collection("exit_telemetry_snapshots").order_by(
            "archived_at", direction="DESCENDING").limit(fetch_limit).stream()
        sessions = []
        for doc in docs:
            data = doc.to_dict() or {}
            data.setdefault("doc_id", doc.id)
            if symbol and data.get("symbol") != symbol:
                continue
            if not include_empty and not _has_telemetry_analytical_value(data):
                continue
            sessions.append(data)
            if len(sessions) >= limit:
                break
        return {"sessions": sessions}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch exit telemetry sessions: {str(e)}")


# ---------------------------------------------------------------------------
# Trade Log Auditor: Audit runs and findings review (Phase 2/3 / Issue #132).
# ---------------------------------------------------------------------------

@app.get("/audit", response_class=HTMLResponse)
@app.get("/audit-review", response_class=HTMLResponse)
async def audit_review_page():
    """Serve the Trade Log Auditor review dashboard page."""
    audit_review_path = os.path.join(TEMPLATES_DIR, "audit_review.html")
    if not os.path.exists(audit_review_path):
        raise HTTPException(status_code=404, detail="Audit review page not found")
    return FileResponse(audit_review_path)


@app.get("/api/audit/runs")
async def get_audit_runs(limit: int = 50, response: Response = None):
    """
    Get recent trade log audit runs from Firestore.

    Args:
        limit: max runs returned (newest first, 1..200)

    Returns:
        {"runs": [{"run_id": "...", "trade_date": "...", "status": "...", ...}]}
    """
    try:
        limit = max(1, min(limit, 200))
        db = getattr(dashboard_data, "db", None) or firestore.Client()
        runs_ref = db.collection("audit_runs")

        runs = []
        try:
            docs = runs_ref.order_by("created_at", direction=firestore.Query.DESCENDING).limit(limit).stream()
            for doc in docs:
                data = doc.to_dict() or {}
                data.setdefault("run_id", doc.id)
                runs.append(data)
        except Exception:
            # Fallback if composite index or order_by fails
            docs = runs_ref.stream()
            for doc in docs:
                data = doc.to_dict() or {}
                data.setdefault("run_id", doc.id)
                runs.append(data)
            runs.sort(key=lambda r: str(r.get("created_at") or r.get("trade_date") or ""), reverse=True)
            runs = runs[:limit]

        if response:
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"

        return {"runs": runs}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch audit runs: {str(e)}")


@app.get("/api/audit/runs/{run_id}")
async def get_audit_run(run_id: str, response: Response = None):
    """
    Get detailed information and full report markdown for a specific audit run.

    Args:
        run_id: identifier of the audit run (e.g. audit_1795090543833)

    Returns:
        Full audit run document dictionary.
    """
    try:
        db = getattr(dashboard_data, "db", None) or firestore.Client()
        doc = db.collection("audit_runs").document(run_id).get()
        if not doc.exists:
            raise HTTPException(status_code=404, detail=f"Audit run '{run_id}' not found")
        data = doc.to_dict() or {}
        data.setdefault("run_id", doc.id)
        if response:
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return data
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch audit run '{run_id}': {str(e)}")


@app.get("/api/audit/findings")
async def get_audit_findings(
    status: str = "",
    category: str = "",
    symbol: str = "",
    limit: int = 100,
    response: Response = None
):
    """
    Get audit findings from Firestore.

    Args:
        status: optional status filter ('open', 'recurring', 'resolved', 'dismissed', 'all')
        category: optional category filter ('INTEGRITY', 'ANOMALY', 'TRADE_LOGIC', 'GOOD_PRACTICE')
        symbol: optional symbol filter ('NVDA', 'IWM', 'MSFT', etc.)
        limit: max findings returned (1..500)

    Returns:
        {"findings": [...], "counts": {"total", "active", "resolved", "dismissed"}}
        Counts describe the whole collection, not the truncated page, so dashboard
        KPI badges stay correct when more than `limit` findings exist (#155 AUD-011).
    """
    try:
        limit = max(1, min(limit, 500))
        db = getattr(dashboard_data, "db", None) or firestore.Client()
        docs = db.collection("audit_findings").stream()

        all_findings = []
        status_norm = (status or "").strip().lower()
        cat_norm = (category or "").strip().upper()
        sym_norm = (symbol or "").strip().upper()

        for doc in docs:
            data = doc.to_dict() or {}
            data.setdefault("key", doc.id)
            all_findings.append(data)

        counts = {
            "total": len(all_findings),
            "active": sum(
                1 for f in all_findings
                if str(f.get("status") or "").lower() in ("open", "recurring")
            ),
            "resolved": sum(
                1 for f in all_findings
                if str(f.get("status") or "").lower() == "resolved"
            ),
            "dismissed": sum(
                1 for f in all_findings
                if str(f.get("status") or "").lower() == "dismissed"
            ),
        }

        findings = []
        for data in all_findings:
            f_status = str(data.get("status") or "").lower()
            if status_norm and status_norm != "all":
                if status_norm == "active" and f_status not in ("open", "recurring"):
                    continue
                elif status_norm != "active" and f_status != status_norm:
                    continue

            f_cat = str(data.get("category") or "").upper()
            if cat_norm and cat_norm != "ALL" and f_cat != cat_norm:
                continue

            f_sym = str(data.get("symbol") or "").upper()
            if sym_norm and sym_norm != "ALL" and f_sym != sym_norm:
                continue

            findings.append(data)

        # Sort: severity first (critical -> high -> medium -> low -> opportunity),
        # newest first within each severity. Two stable sorts avoid inverting the
        # timestamp key while keeping severity primary (#155 AUD-011).
        sev_rank = {"critical": 0, "high": 1, "medium": 2, "low": 3, "opportunity": 4}
        findings.sort(
            key=lambda x: str(x.get("last_seen") or x.get("created_at") or ""),
            reverse=True,
        )
        findings.sort(key=lambda x: sev_rank.get(str(x.get("severity", "low")).lower(), 5))

        if response:
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"

        return {
            "findings": findings[:limit],
            "counts": counts,
            "total": counts["total"],
            "active": counts["active"],
            "resolved": counts["resolved"],
            "dismissed": counts["dismissed"],
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch audit findings: {str(e)}")


class AuditFindingDecision(BaseModel):
    """Human lifecycle decision for one audit finding (#155 AUD-016)."""

    decision: str  # "resolve" | "dismiss" | "reopen"
    reason: str = ""
    actor: str = "operator"


@app.post("/api/audit/findings/{key}/status")
async def update_audit_finding_status(key: str, decision: AuditFindingDecision,
                                      request: Request):
    """Apply a human resolve/dismiss/reopen decision to an audit finding.

    The write lands on ``audit_findings/{key}`` with actor, reason and a UTC
    timestamp. ``audit_review.js`` offers the matching buttons. The auditor's
    memory consumes these fields: dismissed findings are suppressed from alerts
    and proposals, and a reopened finding becomes ``recurring`` so it pages once.
    """
    session_id = request.cookies.get("dashboard_session")
    if not is_valid_session(session_id):
        raise HTTPException(status_code=401, detail="Unauthorized")

    finding_key = validate_document_id(key, field="finding_key")
    decision_name = (decision.decision or "").strip().lower()
    target = {
        "resolve": "resolved",
        "dismiss": "dismissed",
        "reopen": "recurring",
    }.get(decision_name)
    if not target:
        raise HTTPException(
            status_code=400,
            detail="decision must be one of: resolve, dismiss, reopen",
        )

    reason = clean_text(decision.reason, field="reason")
    if not reason:
        reason = f"{decision_name}d by operator"
    if decision_name in ("dismiss", "reopen") and not clean_text(decision.reason, field="reason"):
        # A terminal decision without a stated reason is not auditable.
        raise HTTPException(status_code=400, detail="reason is required to dismiss or reopen")

    actor = clean_text(decision.actor, field="actor", max_length=100) or "operator"
    now = datetime.now(timezone.utc).isoformat()
    update = {
        "status": target,
        "decision": decision_name,
        "resolution_reason": reason,
        "resolved_at": now if decision_name != "reopen" else "",
        "decision_at": now,
        "actor": actor,
        "last_seen": now,
    }
    if decision_name == "reopen":
        update["reopened_at"] = now

    try:
        db = getattr(dashboard_data, "db", None) or firestore.Client()
        doc_ref = db.collection("audit_findings").document(finding_key)
        doc = doc_ref.get()
        if not doc.exists:
            raise HTTPException(status_code=404, detail=f"Audit finding '{key}' not found")
        doc_ref.update(update)
        mirrored = _sync_learning_rows_for_audit_decision(
            db, key, decision_name, target, reason, now
        )
        updated = doc_ref.get().to_dict() or {}
        updated.setdefault("key", key)
        updated.update(update)
        return {
            "status": "success",
            "finding": updated,
            "learning_rows_synced": mirrored,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update audit finding: {str(e)}")


# ─────────────────────────────────────────────────────────────────────────────
# Tier-2 sentinel advisory decisions (sentinel review item 1)
#
# Caller decision: an authenticated *human operator* with a valid browser
# session. The X-API-Key machine credential is deliberately not enough — a
# verdict is an operator judgement, not a bot-to-bot action.
#
# Execution decision: this endpoint only records the verdict. For accept_exit /
# harvest_now it returns a follow_up pointing at the existing
# POST /api/close-position route, which the operator (or UI) issues separately.
# It never queues a command itself and never touches the fleet/flatten paths.
# ─────────────────────────────────────────────────────────────────────────────

SENTINEL_ADVISORY_DECISIONS = frozenset({"accept_exit", "harvest_now", "dismiss"})
SENTINEL_ACTIONABLE_DECISIONS = frozenset({"accept_exit", "harvest_now"})
SENTINEL_DECIDED_STATUS = "OPERATOR_DECIDED"


class SentinelAdvisoryDecision(BaseModel):
    decision: str  # accept_exit | harvest_now | dismiss
    decided_by: str = "operator"
    reason: str = ""
    expected_last_evaluated: str = ""


def _decided_session_fingerprint(session_id: Optional[str]) -> str:
    """Attribute a verdict without persisting a live session credential."""
    if not session_id:
        return ""
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:12]


def _advisory_follow_up(symbol: str, advisory: dict, decision: str) -> dict:
    """Describe the normal dashboard command; never queue it here."""
    positions = advisory.get("positions")
    if not isinstance(positions, list):
        positions = []
    close_covered_calls = (
        decision == "harvest_now" or advisory.get("action") == "EARLY_CALL_HARVEST"
    )
    commands = []
    for position in positions:
        if not isinstance(position, dict):
            continue
        bucket_group = position.get("bucket_group")
        bucket_id = position.get("bucket_id")
        if bucket_group is None or bucket_id is None:
            continue
        body = {
            "symbol": symbol,
            "bucket_group": bucket_group,
            "bucket_id": bucket_id,
            "close_covered_calls": close_covered_calls,
        }
        client_id = advisory.get("client_id")
        if client_id:
            body["client_id"] = client_id
        commands.append(body)

    return {
        "endpoint": "/api/close-position",
        "method": "POST",
        "commands": commands,
        "close_covered_calls": close_covered_calls,
        "note": (
            "Decision recorded only. No order was queued by this endpoint. "
            "Issue the normal close-position command above from the operator "
            "session (market-hours rules still apply); if no target was "
            "published with the advisory, select the bucket in the bot view."
        ),
    }


@app.post("/api/bot-status/{symbol}/thesis-advisory/decision")
async def decide_thesis_advisory(symbol: str, decision: SentinelAdvisoryDecision,
                                 request: Request):
    """Record the operator verdict on a pending Tier-2 sentinel advisory.

    Only a valid dashboard browser session may call this. The verdict is
    written both to ``bot_status/{symbol}.thesis_advisory`` and to an immutable
    ``sentinel_advisory_decisions`` record so reporting can count actioned
    advisories. An accepted exit/harvest is *not* executed here: the response
    carries the ordinary ``/api/close-position`` request to issue separately.
    """
    session_id = request.cookies.get("dashboard_session")
    if not is_valid_session(session_id):
        raise HTTPException(status_code=401, detail="Unauthorized")

    ticker = validate_ticker(symbol)
    decision_name = (decision.decision or "").strip().lower()
    if decision_name not in SENTINEL_ADVISORY_DECISIONS:
        raise HTTPException(
            status_code=400,
            detail="decision must be one of: accept_exit, harvest_now, dismiss",
        )

    reason = clean_text(decision.reason, field="reason")
    if decision_name == "dismiss" and not reason:
        raise HTTPException(status_code=400, detail="reason is required to dismiss")
    decided_by = clean_text(decision.decided_by, field="decided_by", max_length=100) or "operator"
    expected_eval = clean_text(decision.expected_last_evaluated, field="expected_last_evaluated",
                               max_length=128)

    try:
        db = getattr(dashboard_data, "db", None) or firestore.Client()
        doc_ref = db.collection("bot_status").document(ticker.lower())
        doc = doc_ref.get()
        if not doc.exists:
            raise HTTPException(status_code=404, detail=f"bot_status for {ticker} not found")
        advisory = (doc.to_dict() or {}).get("thesis_advisory")
        if not isinstance(advisory, dict):
            raise HTTPException(status_code=404, detail=f"No thesis advisory for {ticker}")
        if advisory.get("status") != "PENDING_OPERATOR_REVIEW":
            raise HTTPException(status_code=409, detail="Advisory is no longer pending review")
        if expected_eval and expected_eval != str(advisory.get("last_evaluated") or ""):
            raise HTTPException(
                status_code=409,
                detail="Advisory changed since it was shown; re-open it and decide again",
            )

        now = datetime.now(timezone.utc).isoformat()
        fingerprint = _decided_session_fingerprint(session_id)
        eval_id = str(advisory.get("last_evaluated") or "unknown")
        action = str(advisory.get("action") or "unknown")
        record_id = re.sub(r"[^A-Za-z0-9_.:-]", "_", f"{ticker.lower()}:{eval_id}:{action}")[:150]
        record = {
            "symbol": ticker,
            "action": action,
            "advisory_last_evaluated": eval_id,
            "published_at": advisory.get("published_at"),
            "status": SENTINEL_DECIDED_STATUS,
            "decision": decision_name,
            "decided_by": decided_by,
            "decided_at": now,
            "reason": reason,
            "decided_session": fingerprint,
            "auto_executed": False,
        }
        update = {
            "thesis_advisory.status": SENTINEL_DECIDED_STATUS,
            "thesis_advisory.decision": decision_name,
            "thesis_advisory.decided_by": decided_by,
            "thesis_advisory.decided_at": now,
            "thesis_advisory.decision_reason": reason,
            "thesis_advisory.decided_session": fingerprint,
            "thesis_advisory.decision_record": f"sentinel_advisory_decisions/{record_id}",
            "thesis_advisory.auto_executed": False,
        }

        # Write the status transition first, then the append-only record. The
        # transition is the idempotency guard: a replayed verdict gets a 409
        # and cannot double-count in reporting.
        doc_ref.update(update)
        db.collection("sentinel_advisory_decisions").document(record_id).set(record, merge=True)

        result = {
            "status": "success",
            "symbol": ticker,
            "action": action,
            "decision": decision_name,
            "decided_by": decided_by,
            "decided_at": now,
            "decision_record": f"sentinel_advisory_decisions/{record_id}",
        }
        if decision_name in SENTINEL_ACTIONABLE_DECISIONS:
            result["follow_up"] = _advisory_follow_up(ticker, advisory, decision_name)
        else:
            result["follow_up"] = None
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to record advisory decision: {str(e)}")


@app.get("/api/sentinel-advisory-decisions")
async def get_sentinel_advisory_decisions(limit: int = 50, decision: Optional[str] = None):
    """Reporting feed: how many advisories were actioned, and by whom."""
    capped = max(1, min(limit, 200))
    wanted = (decision or "").strip().lower() or None
    try:
        db = getattr(dashboard_data, "db", None) or firestore.Client()
        docs = db.collection("sentinel_advisory_decisions").get()
        records = [doc.to_dict() or {} for doc in docs if getattr(doc, "exists", True)]
        if wanted:
            records = [r for r in records if str(r.get("decision") or "").lower() == wanted]
        records.sort(key=lambda r: str(r.get("decided_at") or ""), reverse=True)
        counts: Dict[str, int] = {}
        for record in records:
            key = str(record.get("decision") or "unknown")
            counts[key] = counts.get(key, 0) + 1
        return {
            "total": len(records),
            "counts": counts,
            "decisions": records[:capped],
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch advisory decisions: {str(e)}")


@app.get("/api/historical-bars/{symbol}")
async def get_historical_bars(symbol: str, bars: int = 50):
    """
    Get historical price bars for charting from Firestore.

    BAR SIZE: 1 hour (matches bot trading timeframe)

    This returns the SAME 1-hour bars that the bot uses for SMA calculations
    and trading decisions, ensuring chart display matches bot logic exactly.
    The bot writes bars to Firestore with pre-calculated SMA5, SMA20, and SMA200
    values - the dashboard displays these exact values without recalculation.

    Args:
        symbol: Stock symbol (e.g., "NVDA")
        bars: Number of recent bars to return (default 50, max 100)

    Returns:
        [
            {
                "timestamp": "2026-07-13T10:00:00",
                "open": 210.13,
                "high": 211.00,
                "low": 209.57,
                "close": 210.97,
                "volume": 1234567,
                "sma5": 207.66,
                "sma20": 205.78,
                "sma200": 203.45
            },
            ...
        ]
    """
    try:
        # Validate before using the symbol as a Firestore document id.
        bot_id = validate_ticker(symbol).lower()

        # Read historical bars from Firestore (stored by bot)
        doc = dashboard_data.db.collection('historical_bars').document(bot_id).get()

        if not doc.exists:
            print(f"No historical bars found for {bot_id}")
            return []

        data = doc.to_dict()
        stored_bars = data.get('bars', [])

        if not stored_bars:
            return []

        # Return the requested number of most recent bars (default 50, max 250)
        requested_bars = min(bars, 250)
        result = stored_bars[-requested_bars:] if len(stored_bars) > requested_bars else stored_bars

        print(f"Returning {len(result)} historical bars for {symbol} (from IBKR via Firestore)")
        return result

    except HTTPException:
        raise
    except Exception as e:
        print(f"Error fetching historical bars from Firestore: {e}")
        return []


# ============================================================================
# OPTION EVENTS API (Phase 3 - Unified Dashboard Update)
# ============================================================================
# These endpoints support the new option events tracking architecture.
# Design: DESIGN_unified_dashboard_update.md
# Implementation Date: 2026-07-26
# ============================================================================

@app.get("/api/option-events/{entry_order_id}")
async def get_option_events(entry_order_id: int):
    """
    Fetch all option events linked to a trade by entry order ID.

    Returns events sorted by timestamp (chronological order).
    Used by the trade details modal to display option timeline.

    Performance: Returns empty result instantly for non-existent data.
    """
    try:
        # Query option events with limit (performance optimization)
        events_ref = dashboard_data.db.collection('option_events') \
            .where('stock_entry_order_id', '==', entry_order_id) \
            .limit(100) \
            .stream()

        events = []
        for doc in events_ref:
            event_data = doc.to_dict()
            events.append(event_data)

        # Sort by timestamp in Python (no Firestore index needed)
        events.sort(key=lambda x: x.get('timestamp', ''))

        return {
            "status": "success",
            "entry_order_id": entry_order_id,
            "event_count": len(events),
            "events": events
        }

    except Exception as e:
        logger.error(f"Failed to fetch option events: {e}")
        return {
            "status": "error",
            "message": str(e),
            "events": []
        }


@app.get("/api/stock-picks")
async def get_stock_picks(request: Request, response: Response):
    """
    Get current stock picks (top 5 daily picks from StockPicker).

    Features:
    - Response caching (30s TTL) to reduce Firestore reads
    - X-Cache-Status header shows cache hit/miss
    - Authentication required

    Returns:
        - picks: List of 0-5 dicts with ticker, scores, fundamentals
        - run_timestamp: When picks were last generated (ISO string)
        - pick_count: Number of picks (0-5)
        - avg_explosiveness: Average explosiveness score
        - sources_used: List of data sources used
        - message: Status message (if no picks)
        - status: Status code ('success', 'no_news', 'error', etc.)
    """
    # Check authentication (using existing pattern - same as other endpoints)
    session_id = request.cookies.get("dashboard_session")
    if not is_valid_session(session_id):
        raise HTTPException(status_code=401, detail="Unauthorized")

    # Set strict anti-caching headers so browsers never display stale runs
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'

    now = datetime.now()

    # Check cache first (thread-safe), unless client requested a fresh run via _t
    force_refresh = request.query_params.get("_t") is not None
    if not force_refresh:
        with _stock_picks_cache['lock']:
            cached_data = _stock_picks_cache['data']
            cached_time = _stock_picks_cache['timestamp']

            if cached_data and cached_time:
                age_seconds = (now - cached_time).total_seconds()
                if age_seconds < STOCK_PICKS_CACHE_TTL_SECONDS:
                    response.headers['X-Cache-Status'] = f'HIT (age: {int(age_seconds)}s)'
                    return cached_data

    # Cache miss - fetch from Firestore
    response.headers['X-Cache-Status'] = 'MISS'

    try:
        # Read from Firestore (using existing pattern)
        doc = dashboard_data.stock_picks_ref.document('current').get()

        if doc.exists:
            data = doc.to_dict()

            # Convert Firestore Timestamp to ISO string for JSON serialization
            if 'run_timestamp' in data and data['run_timestamp']:
                try:
                    data['run_timestamp'] = data['run_timestamp'].isoformat()
                except AttributeError:
                    # Already a string (shouldn't happen, but handle gracefully)
                    pass

            # Cache the result
            with _stock_picks_cache['lock']:
                _stock_picks_cache['data'] = data
                _stock_picks_cache['timestamp'] = now

            return data
        else:
            # No picks available yet (not an error - just empty state)
            empty_result = {
                'picks': [],
                'pick_count': 0,
                'run_timestamp': None,
                'avg_explosiveness': 0,
                'sources_used': [],
                'message': 'No picks available yet - click "Run Now" to generate picks',
                'status': 'empty'
            }

            # Cache empty result too (avoid repeated Firestore reads)
            with _stock_picks_cache['lock']:
                _stock_picks_cache['data'] = empty_result
                _stock_picks_cache['timestamp'] = now

            return empty_result

    except Exception as e:
        logger.exception("Error fetching stock picks")
        raise HTTPException(status_code=500, detail=f"Failed to fetch stock picks: {str(e)}")


@app.post("/api/stock-picks/run")
async def run_stock_picker(request: Request):
    """
    Trigger StockPicker run on-demand (manual trigger).

    This runs the full pipeline: fetch news, rank, score, select top 5.
    Results are written to Firestore and immediately available.

    Features:
    - Concurrency control (only one run at a time globally)
    - Rate limiting (10 runs per hour per user)
    - Timeout (180 seconds max)
    - Invalidates cache after successful run

    Returns:
        - status: "success" or "error"
        - picks: List of selected picks (if successful)
        - pick_count: Number of picks generated (0-5)
        - message: Status message
        - duration_seconds: How long the run took

    Rate Limit:
        HTTP 429 if user exceeds 10 runs per hour

    Errors:
        - 401: Unauthorized (no valid session)
        - 429: Rate limit exceeded
        - 409: Already running (conflict)
        - 500: Internal error
        - 504: Timeout (exceeded 2 minutes)
    """
    # =========================================================================
    # AUTHENTICATION CHECK (using existing pattern - same as other endpoints)
    # =========================================================================
    session_id = request.cookies.get("dashboard_session")
    if not is_valid_session(session_id):
        raise HTTPException(status_code=401, detail="Unauthorized")

    # =========================================================================
    # RATE LIMITING (10 runs per hour per user)
    # =========================================================================
    now = datetime.now()
    one_hour_ago = now - timedelta(hours=1)

    # Clean old entries and check limit
    _stockpicker_run_history[session_id] = [
        ts for ts in _stockpicker_run_history[session_id] if ts > one_hour_ago
    ]

    if len(_stockpicker_run_history[session_id]) >= MAX_STOCKPICKER_RUNS_PER_HOUR:
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded: {MAX_STOCKPICKER_RUNS_PER_HOUR} runs per hour. "
                   f"Please wait before trying again."
        )

    # Record this run attempt
    _stockpicker_run_history[session_id].append(now)

    # =========================================================================
    # CONCURRENCY CONTROL (only one run at a time globally)
    # =========================================================================
    with _stockpicker_lock:
        global _stockpicker_running, _stockpicker_future
        # Opportunistic recovery: if the previous run's done-callback has not
        # been dispatched yet, but the future is already finished, free the slot.
        if _stockpicker_running and _stockpicker_future is not None and _stockpicker_future.done():
            _stockpicker_running = False
            _stockpicker_future = None
        if _stockpicker_running:
            raise HTTPException(
                status_code=409,
                detail="StockPicker is already running. Please wait for current run to complete."
            )
        _stockpicker_running = True

    # =========================================================================
    # RUN STOCKPICKER WITH TIMEOUT
    # =========================================================================
    import time
    import asyncio
    start_time = time.time()

    try:
        # Import here to avoid circular dependencies
        from stockpicker.runner import run_stockpicker

        loop = asyncio.get_running_loop()
        # Feedback engine is bookkeeping after Firestore write; run it in the
        # runner's own background thread so this request returns as soon as
        # picks are persisted (saves ~18s; see runner Step 8).
        future = loop.run_in_executor(
            _stockpicker_executor,
            lambda: run_stockpicker(background_feedback=True),
        )
    except Exception:
        # Could not even start the run - release the slot we just claimed,
        # otherwise every subsequent run would be rejected with 409 forever.
        _release_stockpicker_run_flag()
        logger.exception("Could not submit StockPicker run to executor")
        raise HTTPException(status_code=503, detail="Could not start StockPicker run")

    # The concurrency flag is released ONLY when the runner thread actually
    # finishes. A timeout below cancels our *wait*, not the thread - so the
    # flag must not be reset in a finally block (that allowed a second
    # pipeline run to execute concurrently with the first).
    _stockpicker_future = future
    future.add_done_callback(lambda _f: _release_stockpicker_run_flag())

    try:
        logger.info(f"Manual StockPicker run triggered by session: {session_id[:10]}...")

        # Run in thread pool with 180-second timeout (a 2026-12-23 run took
        # 114s against the old 120s limit; Cloud Run request timeout is 300s).
        # asyncio.shield() prevents wait_for() from cancelling the underlying
        # future, keeping the done-callback tied to real thread completion.
        picks = await asyncio.wait_for(
            asyncio.shield(future),
            timeout=180.0
        )

        duration = round(time.time() - start_time, 2)

        # Invalidate cache so next GET request fetches fresh data
        with _stock_picks_cache['lock']:
            _stock_picks_cache['data'] = None
            _stock_picks_cache['timestamp'] = None

        picks_list = picks.get('picks', []) if isinstance(picks, dict) else (picks or [])
        custom_msg = picks.get('message') if isinstance(picks, dict) else None
        status_msgs = picks.get('status_messages', []) if isinstance(picks, dict) else []
        fallback_reasons = picks.get('fallback_reasons', []) if isinstance(picks, dict) else []

        # Build response
        resp = {
            'status': 'success',
            'picks': picks_list,
            'pick_count': len(picks_list),
            'message': custom_msg or (
                f'Generated {len(picks_list)} picks successfully'
                if picks_list else
                'No picks generated (no explosive news found with threshold ≥7.5)'
            ),
            'status_messages': status_msgs,
            'fallback_reasons': fallback_reasons,
            'duration_seconds': duration
        }
        if isinstance(picks, dict):
            resp['actionable_leads'] = picks.get('actionable_leads', [])
            resp['growth_picks'] = picks.get('growth_picks', [])
            resp['income_picks'] = picks.get('income_picks', [])
            resp['already_accepted'] = picks.get('already_accepted', [])
            resp['rejected_cooldown'] = picks.get('rejected_cooldown', [])
            resp['summary'] = picks.get('summary', {})
            resp['overall_data_quality'] = picks.get('overall_data_quality', 'FULL')
            resp['degraded_candidate_count'] = picks.get('degraded_candidate_count', 0)
            resp['missing_sources_detected'] = picks.get('missing_sources_detected', [])
            resp['run_timestamp'] = datetime.now(timezone.utc).isoformat()
        return resp

    except asyncio.TimeoutError:
        # Timeout after 2 minutes
        duration = round(time.time() - start_time, 2)
        logger.error(f"StockPicker run exceeded 180-second timeout (ran for {duration}s)")

        return {
            'status': 'error',
            'picks': [],
            'pick_count': 0,
            'message': f'StockPicker run exceeded 3-minute timeout (ran for {duration}s). '
                      'This may indicate an issue with external APIs.',
            'duration_seconds': duration
        }

    except Exception as e:
        # Any other error
        duration = round(time.time() - start_time, 2)
        logger.exception(f"Manual StockPicker run failed after {duration}s")

        return {
            'status': 'error',
            'picks': [],
            'pick_count': 0,
            'message': f'StockPicker run failed: {str(e)}',
            'duration_seconds': duration
        }

    # NOTE: no `finally` clause here. _stockpicker_running is released by the
    # done-callback registered above, i.e. only once the runner thread has
    # genuinely finished (including after a 180s timeout, where the thread
    # keeps running in the background and must keep holding the slot).


# =============================================================================
# STOCKPICKER HITL & BOT PROVISIONING GATEWAYS
# =============================================================================

@app.post("/api/stock-picks/accept")
async def accept_stock_pick(request: Request):
    """
    Accept a StockPicker lead candidate.
    Advances status: PENDING_REVIEW -> ACCEPTED.
    """
    session_id = request.cookies.get("dashboard_session")
    if not is_valid_session(session_id):
        raise HTTPException(status_code=401, detail="Unauthorized")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    symbol = validate_ticker(body.get("symbol"))

    notes = clean_text(body.get("notes", ""), field="notes")

    try:
        from stockpicker.firestore_utils import run_stock_pick_rmw

        doc_ref = dashboard_data.stock_picks_ref.document("current")
        now_str = datetime.now(timezone.utc).isoformat()

        def _mutate_accept(data):
            found = False
            target_candidate = None
            for key in ["actionable_leads", "growth_picks", "income_picks", "picks"]:
                if key in data and isinstance(data[key], list):
                    for item in data[key]:
                        if (item.get("ticker") or item.get("symbol") or "").upper() == symbol:
                            item["status"] = "ACCEPTED"
                            item["accepted_at"] = now_str
                            item["notes"] = notes
                            found = True
                            if not target_candidate:
                                target_candidate = dict(item)

            if not found:
                target_candidate = {
                    "symbol": symbol,
                    "ticker": symbol,
                    "status": "ACCEPTED",
                    "accepted_at": now_str,
                    "notes": notes,
                }

            # Stamp the fields the In-Flight Sentinel needs as its ΔS baseline
            # and Track-2 switch. UI-accepted leads store `composite_score`, not
            # `score`, so without this the sentinel saw no score and defaulted to
            # a fabricated 75.0 baseline + a non-canonical track vocabulary.
            if not target_candidate.get("strategy_track"):
                target_candidate["strategy_track"] = (
                    target_candidate.get("track")
                    or (body.get("strategy_track") or "").upper()
                    or "TOTAL_RETURN"
                )
            if target_candidate.get("initial_score") is None:
                target_candidate["initial_score"] = (
                    target_candidate.get("composite_score")
                    or target_candidate.get("fundamental_score")
                    or target_candidate.get("score")
                )
            if target_candidate.get("composite_score") is None and target_candidate.get("initial_score") is not None:
                target_candidate["composite_score"] = target_candidate["initial_score"]
            if target_candidate.get("score") is None and target_candidate.get("initial_score") is not None:
                target_candidate["score"] = target_candidate["initial_score"]

            already_accepted = data.get("already_accepted", [])
            exists_idx = next((i for i, x in enumerate(already_accepted) if (x.get("ticker") or x.get("symbol") or "").upper() == symbol), None)
            if exists_idx is not None:
                already_accepted[exists_idx].update(target_candidate)
            else:
                already_accepted.append(target_candidate)
            data["already_accepted"] = already_accepted

            for key in ["actionable_leads", "growth_picks", "income_picks"]:
                if key in data and isinstance(data[key], list):
                    data[key] = [x for x in data[key] if (x.get("ticker") or x.get("symbol") or "").upper() != symbol]
            return True

        # Read-modify-write `stock_picks/current` atomically. The document's HITL
        # arrays make every transition a full read-modify-write; a bare
        # get()->set() is last-write-wins across Cloud Run instances. The helper
        # uses a Firestore transaction in production and a plain RMW in tests /
        # local dev (see stockpicker/firestore_utils.py). `False` here means the
        # document was missing, so it maps to the same 404 as before.
        if not run_stock_pick_rmw(_mutate_accept, doc_ref=doc_ref, db=getattr(dashboard_data, "db", None)):
            raise HTTPException(status_code=404, detail="No stock picks found")

        with _stock_picks_cache["lock"]:
            _stock_picks_cache["data"] = None
            _stock_picks_cache["timestamp"] = None

        return {"status": "success", "symbol": symbol, "lead_status": "ACCEPTED", "updated_at": now_str}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Error accepting stock pick {symbol}")
        raise HTTPException(status_code=500, detail=f"Failed to accept stock pick: {str(e)}")


@app.post("/api/stock-picks/reject")
async def reject_stock_pick(request: Request):
    """
    Reject a StockPicker lead candidate with structured reason tag.
    Advances status: PENDING_REVIEW -> REJECTED and enforces 7-day cooldown.
    """
    session_id = request.cookies.get("dashboard_session")
    if not is_valid_session(session_id):
        raise HTTPException(status_code=401, detail="Unauthorized")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    symbol = validate_ticker(body.get("symbol"))

    reason = clean_text(body.get("reason", "OPERATOR_DISCRETION"), field="reason", max_length=200)
    notes = clean_text(body.get("notes", ""), field="notes")

    try:
        from stockpicker.firestore_utils import run_stock_pick_rmw

        doc_ref = dashboard_data.stock_picks_ref.document("current")
        now_dt = datetime.now(timezone.utc)
        now_str = now_dt.isoformat()
        cooldown_expires = (now_dt + timedelta(days=7)).isoformat()

        def _mutate_reject(data):
            for key in ["actionable_leads", "growth_picks", "income_picks", "picks"]:
                if key in data and isinstance(data[key], list):
                    data[key] = [x for x in data[key] if (x.get("ticker") or x.get("symbol") or "").upper() != symbol]

            rejected_cooldown = data.get("rejected_cooldown", [])
            rej_entry = {
                "symbol": symbol,
                "ticker": symbol,
                "status": "REJECTED",
                "rejection_reason": reason,
                "notes": notes,
                "rejected_at": now_str,
                "cooldown_expires": cooldown_expires
            }
            idx = next((i for i, x in enumerate(rejected_cooldown) if (x.get("ticker") or x.get("symbol") or "").upper() == symbol), None)
            if idx is not None:
                rejected_cooldown[idx] = rej_entry
            else:
                rejected_cooldown.append(rej_entry)
            data["rejected_cooldown"] = rejected_cooldown
            return True

        # Same atomic RMW as accept (see stockpicker/firestore_utils.py); the
        # `rejected_cooldown` array is the shared resource being raced on.
        if not run_stock_pick_rmw(_mutate_reject, doc_ref=doc_ref, db=getattr(dashboard_data, "db", None)):
            raise HTTPException(status_code=404, detail="No stock picks found")

        with _stock_picks_cache["lock"]:
            _stock_picks_cache["data"] = None
            _stock_picks_cache["timestamp"] = None

        return {"status": "success", "symbol": symbol, "lead_status": "REJECTED", "cooldown_expires": cooldown_expires}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"Error rejecting stock pick {symbol}")
        raise HTTPException(status_code=500, detail=f"Failed to reject stock pick: {str(e)}")


@app.get("/api/stock-picks/parameter-advice")
async def get_parameter_advice(
    request: Request,
    symbol: str,
    strategy_track: str = "TOTAL_RETURN",
    capital_allocation: float = 10000.0,
    cc_mode: Optional[str] = None
):
    """
    Get dynamic Quant/AI expert parameter advice for a candidate symbol.
    """
    session_id = request.cookies.get("dashboard_session")
    if not is_valid_session(session_id):
        raise HTTPException(status_code=401, detail="Unauthorized")

    sym = validate_ticker(symbol)

    from stockpicker.parameter_advisor import generate_expert_parameter_advice

    price = None
    atr_pct = None
    iv = None
    solvency = None

    try:
        cached = {}
        with _stock_picks_cache['lock']:
            cached = _stock_picks_cache.get('data') or {}
        if not cached:
            doc = dashboard_data.stock_picks_ref.document('current').get()
            if doc.exists:
                cached = doc.to_dict() or {}
        all_picks = (cached.get("actionable_leads", []) +
                     cached.get("growth_picks", []) +
                     cached.get("income_picks", []) +
                     cached.get("already_accepted", []))
        match = next((p for p in all_picks if (p.get("ticker") or p.get("symbol") or "").upper() == sym), None)
        if match:
            price = match.get("current_price")
            atr_val = match.get("est_atr_pct")
            atr_pct = (atr_val / 100.0) if (atr_val and atr_val > 0) else None
            iv = match.get("implied_volatility")
            dossier = match.get("evidence_dossier") or {}
            solvency = dossier.get("solvency_rating")
            is_degraded = match.get("is_degraded") or dossier.get("is_degraded", False)
            missing_sources = match.get("missing_sources") or dossier.get("missing_sources", [])
            degradation_warnings = match.get("degradation_warnings") or dossier.get("degradation_warnings", [])
    except Exception:
        pass

    try:
        advice = generate_expert_parameter_advice(
            symbol=sym,
            strategy_track=strategy_track,
            capital_allocation=capital_allocation,
            current_price=price,
            est_atr_pct=atr_pct,
            implied_volatility=iv,
            solvency_rating=solvency,
            is_degraded=is_degraded if 'is_degraded' in locals() else False,
            missing_sources=missing_sources if 'missing_sources' in locals() else None,
            degradation_warnings=degradation_warnings if 'degradation_warnings' in locals() else None,
            cc_mode=cc_mode
        )
        return advice
    except Exception as e:
        logger.exception(f"Error generating parameter advice for {sym}")
        raise HTTPException(status_code=500, detail=f"Failed to generate parameter advice: {e}")


@app.post("/api/stock-picks/provision-bot")
async def provision_bot_from_pick(request: Request):
    """
    Automated bot provisioning workflow with expert parameter tailoring and rollback:
    1. Allocate next sequential client_id
    2. Instantiate bots/{symbol.lower()}.json using expert quant defaults or customized parameters
    3. Update bots.json registry
    4. Update Firestore stock_picks/current status to PROVISIONED
    5. On error: rollback registry changes and record PROVISIONING_FAILED status with root-cause reason
    """
    session_id = request.cookies.get("dashboard_session")
    if not is_valid_session(session_id):
        raise HTTPException(status_code=401, detail="Unauthorized")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    symbol = validate_ticker(body.get("symbol"))

    strategy_track = (body.get("strategy_track") or "TOTAL_RETURN").upper()
    capital_allocation = float(body.get("capital_allocation") or 10000.0)
    # #228: only registry-known strategy names may be provisioned (bots fail closed).
    strategy = _validate_registered_strategy(body.get("strategy") or "sma_crossover")
    custom_params = body.get("custom_params") or {}

    config_paths = [
        os.path.join(os.path.dirname(__file__), "..", "tradingbot-bots", "config", "bots.json"),
        os.path.join(os.path.dirname(__file__), "config", "bots.json"),
        os.path.join(os.path.dirname(__file__), "..", "tradingbot-config", "bots.json"),  # legacy fallback
    ]
    bots_config_path = None
    for p in config_paths:
        if os.path.exists(p):
            bots_config_path = p
            break

    stage = "LOCATING_CONFIG"
    bots_json_modified = False
    written_bot_files = []
    bot_id = f"{symbol.lower()}_sma"

    try:
        if not bots_config_path:
            raise RuntimeError("bots.json configuration file not found in known config paths")

        # Load the real candidate record so (a) the expert advisor is fed actual
        # price / ATR / solvency instead of its $100 & 2% defaults, and (b) the
        # registry + accepted record carry the score/track the Sentinel needs
        # for ΔS and the INCOME (Track-2) switch.
        pick_ctx = {}
        try:
            _pdoc = dashboard_data.stock_picks_ref.document("current").get()
            if getattr(_pdoc, "exists", False):
                _pdata = _pdoc.to_dict() or {}
                _pool = (_pdata.get("actionable_leads", []) + _pdata.get("growth_picks", []) +
                         _pdata.get("income_picks", []) + _pdata.get("already_accepted", []))
                pick_ctx = next((p for p in _pool
                                 if (p.get("ticker") or p.get("symbol") or "").upper() == symbol), {}) or {}
        except Exception as _pick_err:
            logger.info(f"[PROVISION] Candidate context lookup skipped for {symbol}: {_pick_err}")

        initial_score = (pick_ctx.get("initial_score") or pick_ctx.get("composite_score")
                         or pick_ctx.get("fundamental_score") or pick_ctx.get("score"))

        stage = "UPDATING_BOTS_REGISTRY"
        with _bot_config_cache['lock']:
            with open(bots_config_path, "r") as f:
                bots_config = json.load(f)

            bots = bots_config.get("bots", [])
            for b in bots:
                if b.get("symbol", "").upper() == symbol:
                    return {
                        "status": "already_exists",
                        "symbol": symbol,
                        "bot_id": b.get("name"),
                        "client_id": b.get("client_id"),
                        "message": f"Bot for {symbol} is already registered as {b.get('name')} (client_id: {b.get('client_id')})"
                    }

            max_id = max([b.get("client_id", 0) for b in bots], default=2)
            next_id = max(3, max_id + 1)

            new_bot_entry = {
                "name": bot_id,
                "symbol": symbol,
                "client_id": next_id,
                "script": "bots/UniversalSMABot.py",
                "strategy": strategy,
                "enabled": True,
                "strategy_track": strategy_track,
                "initial_score": initial_score,
                "description": f"{symbol} SMA 5/20 trader ({strategy_track.lower()})"
            }
            bots.append(new_bot_entry)
            bots_config["bots"] = bots

            with open(bots_config_path, "w") as f:
                json.dump(bots_config, f, indent=2)
            bots_json_modified = True

            _bot_config_cache["config"] = None
            _bot_config_cache["mtime"] = None

        stage = "WRITING_BOT_PARAMS"
        target_dirs = [
            os.path.join(os.path.dirname(bots_config_path), "bots")
        ]

        from stockpicker.parameter_advisor import generate_expert_parameter_advice

        # F6: feed the advisor the real candidate metrics (None when unknown ->
        # parameter_advisor's explicit defaults), rather than calling it with no
        # inputs at all and silently sizing against a fabricated $100 / 2% ATR.
        _atr_val = pick_ctx.get("est_atr_pct")
        _dossier = pick_ctx.get("evidence_dossier") or {}
        chosen_cc_mode = (custom_params.get("cc_mode") or "").upper().strip()
        advice = generate_expert_parameter_advice(
            symbol=symbol,
            strategy_track=strategy_track,
            capital_allocation=capital_allocation,
            current_price=pick_ctx.get("current_price") or pick_ctx.get("price"),
            est_atr_pct=(_atr_val / 100.0) if (_atr_val and _atr_val > 0) else None,
            implied_volatility=pick_ctx.get("implied_volatility"),
            solvency_rating=_dossier.get("solvency_rating"),
            is_degraded=bool(pick_ctx.get("is_degraded") or _dossier.get("is_degraded", False)),
            missing_sources=pick_ctx.get("missing_sources") or _dossier.get("missing_sources", []),
            degradation_warnings=pick_ctx.get("degradation_warnings") or _dossier.get("degradation_warnings", []),
            cc_mode=chosen_cc_mode or None,
        )
        recommended = advice["recommended_params"]

        template_path = os.path.join(os.path.dirname(bots_config_path), "bots", "nvda.json")
        bot_params = {}
        if os.path.exists(template_path):
            with open(template_path, "r") as f:
                bot_params = json.load(f)

        # Merge base with expert quant parameters
        bot_params["symbol"] = symbol
        bot_params["description"] = f"{symbol} automated trader - {strategy_track} strategy ({advice['risk_tier']} risk)"

        if "capital" not in bot_params:
            bot_params["capital"] = {}
        bot_params["capital"].update(recommended["capital"])
        if custom_params.get("capital_per_bucket_long"):
            bot_params["capital"]["capital_per_bucket_long"] = float(custom_params["capital_per_bucket_long"])

        if "atr_parameters" not in bot_params:
            bot_params["atr_parameters"] = {}
        bot_params["atr_parameters"].update(recommended["atr_parameters"])
        if custom_params.get("trailing_stop_atr_multiplier"):
            bot_params["atr_parameters"]["trailing_stop_atr_multiplier"] = float(custom_params["trailing_stop_atr_multiplier"])
        if custom_params.get("position_min_shares"):
            bot_params["atr_parameters"]["position_min_shares"] = int(custom_params["position_min_shares"])

        if "covered_calls" not in bot_params:
            bot_params["covered_calls"] = {}
        bot_params["covered_calls"].update(recommended["covered_calls"])
        # Runtime CC contract: only cc_mode/use_covered_calls supported.
        if chosen_cc_mode == "EQUITY" or custom_params.get("use_covered_calls") is False:
            bot_params["covered_calls"]["use_covered_calls"] = False
            bot_params["covered_calls"]["cc_mode"] = "EQUITY"
        elif chosen_cc_mode:
            bot_params["covered_calls"]["use_covered_calls"] = True
            bot_params["covered_calls"]["cc_mode"] = chosen_cc_mode
        # Removed CC tuning knobs (e.g. call_expiration_days) are intentionally ignored.

        for b_dir in target_dirs:
            os.makedirs(b_dir, exist_ok=True)
            target_json = os.path.join(b_dir, f"{symbol.lower()}.json")
            with open(target_json, "w") as f:
                json.dump(bot_params, f, indent=2)
            # Track for rollback so a later failure cannot leave an orphan
            # bot config that is absent from bots.json.
            written_bot_files.append(target_json)

        stage = "UPDATING_FIRESTORE"
        now_str = datetime.now(timezone.utc).isoformat()
        try:
            db_client = getattr(dashboard_data, "db", None) or firestore.Client()
            db_client.collection("bots").document(f"bot_{next_id}").set({
                "bot_id": bot_id,
                "client_id": next_id,
                "symbol": symbol,
                "strategy_track": strategy_track,
                "bot_params": bot_params,
                "provisioned_at": now_str
            }, merge=True)
        except Exception as fs_bot_err:
            logger.warning(f"Could not persist bot params to Firestore bots/bot_{next_id}: {fs_bot_err}")

        try:
            from stockpicker.firestore_utils import run_stock_pick_rmw

            doc_ref = dashboard_data.stock_picks_ref.document("current")

            def _mutate_provision(data):
                nonlocal pick_ctx
                # Locate candidate in data if pick_ctx was empty during pre-fetch
                if not pick_ctx:
                    for k in ["actionable_leads", "growth_picks", "income_picks", "already_accepted"]:
                        for x in data.get(k, []):
                            if (x.get("ticker") or x.get("symbol") or "").upper() == symbol:
                                pick_ctx = dict(x)
                                break
                        if pick_ctx:
                            break

                for k in ["actionable_leads", "growth_picks", "income_picks"]:
                    if k in data and isinstance(data[k], list):
                        data[k] = [x for x in data[k] if (x.get("ticker") or x.get("symbol") or "").upper() != symbol]

                already_accepted = data.get("already_accepted", [])
                match = next((x for x in already_accepted if (x.get("ticker") or x.get("symbol") or "").upper() == symbol), None)
                if match:
                    match["status"] = "PROVISIONED"
                    match["bot_id"] = bot_id
                    match["client_id"] = next_id
                    match["provisioned_at"] = now_str
                    match["dashboard_link"] = f"/bot-focus?bot={next_id}"
                    match["status_label"] = f"Bot Active (client_id: {next_id})"
                    match.pop("provisioning_error", None)
                    match.pop("failure_stage", None)
                    # Persist the Sentinel's ΔS baseline & Track-2 switch.
                    if not match.get("strategy_track"):
                        match["strategy_track"] = strategy_track
                    if match.get("initial_score") is None and initial_score is not None:
                        match["initial_score"] = initial_score
                    if match.get("composite_score") is None and initial_score is not None:
                        match["composite_score"] = initial_score
                    if match.get("score") is None and initial_score is not None:
                        match["score"] = initial_score
                    if pick_ctx:
                        for field in ["evidence_dossier", "catalyst", "fundamental_reasons", "industry", "current_price", "est_atr_pct"]:
                            if not match.get(field) and pick_ctx.get(field):
                                match[field] = pick_ctx[field]
                else:
                    cand_entry = dict(pick_ctx) if pick_ctx else {}
                    cand_entry.update({
                        "symbol": symbol,
                        "ticker": symbol,
                        "strategy_track": strategy_track,
                        "initial_score": initial_score,
                        "composite_score": cand_entry.get("composite_score") if cand_entry.get("composite_score") is not None else initial_score,
                        "score": cand_entry.get("score") if cand_entry.get("score") is not None else initial_score,
                        "status": "PROVISIONED",
                        "bot_id": bot_id,
                        "client_id": next_id,
                        "provisioned_at": now_str,
                        "dashboard_link": f"/bot-focus?bot={next_id}",
                        "status_label": f"Bot Active (client_id: {next_id})"
                    })
                    already_accepted.append(cand_entry)
                data["already_accepted"] = already_accepted
                return True

            # Atomic RMW (see stockpicker/firestore_utils.py). A missing document
            # is a no-op, matching the previous `if doc.exists` guard, and any
            # write error stays non-fatal for the already-provisioned bot.
            run_stock_pick_rmw(_mutate_provision, doc_ref=doc_ref, db=getattr(dashboard_data, "db", None))
        except Exception as fs_err:
            logger.warning(f"Could not update Firestore stock picks status: {fs_err}")

        with _bot_config_cache["lock"]:
            _bot_config_cache["config"] = None
            _bot_config_cache["mtime"] = None
        with _stock_picks_cache["lock"]:
            _stock_picks_cache["data"] = None
            _stock_picks_cache["timestamp"] = None

        # Step 4: Notify VM Bot Control API to persist & start bot dynamically
        try:
            import httpx
            default_profile = bots_config.get("defaults", {}).get("default_profile", "paper")
            async with httpx.AsyncClient(timeout=8.0) as client:
                vm_resp = await client.post(
                    f"{_bot_control_base_url()}/provision-bot",
                    json={
                        "bot_id": bot_id,
                        "client_id": next_id,
                        "symbol": symbol,
                        "strategy": strategy,
                        "strategy_track": strategy_track,
                        "initial_score": initial_score,
                        "description": new_bot_entry["description"],
                        "profile": default_profile,
                        "bot_params": bot_params,
                    },
                    headers=_bot_control_headers()
                )
                logger.info(f"VM /provision-bot response for {symbol}: {vm_resp.status_code}")
        except Exception as vm_err:
            logger.info(f"VM bot control API notification skipped or unreachable (non-fatal): {vm_err}")

        return {
            "status": "success",
            "bot_id": bot_id,
            "client_id": next_id,
            "symbol": symbol,
            "message": f"Successfully provisioned bot {bot_id} (client_id: {next_id}) for {symbol}",
            "applied_params": bot_params.get("capital")
        }

    except Exception as e:
        logger.exception(f"Error provisioning bot for {symbol} at stage {stage}")
        # Rollback bots.json addition if failure happened afterwards
        if bots_json_modified and bots_config_path and os.path.exists(bots_config_path):
            try:
                with _bot_config_cache['lock']:
                    with open(bots_config_path, "r") as f:
                        rollback_cfg = json.load(f)
                    rollback_cfg["bots"] = [b for b in rollback_cfg.get("bots", []) if b.get("name") != bot_id]
                    with open(bots_config_path, "w") as f:
                        json.dump(rollback_cfg, f, indent=2)
                    _bot_config_cache["config"] = None
                    _bot_config_cache["mtime"] = None
                logger.info(f"Successfully rolled back bots.json entry for {bot_id}")
            except Exception as rb_err:
                logger.error(f"Rollback failed for {bot_id}: {rb_err}")

        # Remove orphan bot parameter files written before the failure, so a
        # rolled-back bots.json entry does not leave a dangling bots/{symbol}.json.
        for _bf in written_bot_files:
            try:
                if os.path.exists(_bf):
                    os.remove(_bf)
                    logger.info(f"Rollback removed bot params file {_bf}")
            except Exception as rb_file_err:
                logger.error(f"Rollback failed to remove {_bf}: {rb_file_err}")

        # Update Firestore with PROVISIONING_FAILED status and failure reason
        try:
            doc_ref = dashboard_data.stock_picks_ref.document("current")
            doc = doc_ref.get()
            if doc.exists:
                data = doc.to_dict() or {}
                now_fail = datetime.now(timezone.utc).isoformat()
                suggested_actions = {
                    "LOCATING_CONFIG": "Verify bots.json exists in tradingbot-bots/config/ or the bundled config/ directory.",
                    "UPDATING_BOTS_REGISTRY": "Inspect bots.json file write permissions and disk availability.",
                    "WRITING_BOT_PARAMS": "Ensure config/bots/ directory exists with write permissions.",
                    "UPDATING_FIRESTORE": "Check Firestore database connectivity and retry."
                }
                action_text = suggested_actions.get(stage, "Check application logs, verify permissions, and retry.")

                for track_key in ["actionable_leads", "growth_picks", "income_picks"]:
                    for item in data.get(track_key, []):
                        if (item.get("ticker") or item.get("symbol") or "").upper() == symbol:
                            item["status"] = "PROVISIONING_FAILED"
                            item["failure_reason"] = str(e)
                            item["failure_stage"] = stage
                            item["failed_at"] = now_fail
                            item["suggested_action"] = action_text

                for item in data.get("already_accepted", []):
                    if (item.get("ticker") or item.get("symbol") or "").upper() == symbol:
                        item["status"] = "PROVISIONING_FAILED"
                        item["failure_reason"] = str(e)
                        item["failure_stage"] = stage
                        item["failed_at"] = now_fail
                        item["suggested_action"] = action_text

                doc_ref.set(data)
                with _stock_picks_cache["lock"]:
                    _stock_picks_cache["data"] = None
                    _stock_picks_cache["timestamp"] = None
        except Exception as fs_fail_err:
            logger.warning(f"Could not persist PROVISIONING_FAILED status to Firestore: {fs_fail_err}")

        raise HTTPException(
            status_code=500,
            detail=f"Provisioning failed at stage [{stage}]: {str(e)}"
        )


# =============================================================================
# STOCKPICKER CLOSED-LOOP FEEDBACK ENDPOINTS (Phase 7)
# =============================================================================

@app.get("/api/stock-picks/feedback/status")
async def get_feedback_status(request: Request):
    """
    Get the current status of the Closed-Loop Feedback Engine (Phase 7):
    - Factor IC ledger & active dynamic weight multipliers (Loop A)
    - Execution performance feedback aggregates (Loop B)
    - Rejection pattern analysis & suggested filter adjustments
    """
    session_id = request.cookies.get("dashboard_session")
    if not is_valid_session(session_id):
        raise HTTPException(status_code=401, detail="Unauthorized")

    try:
        from stockpicker.feedback_engine import (
            compute_execution_summary,
            load_weight_adjustments,
        )

        db = dashboard_data.db
        factor_ledger = {}
        rejection_analysis = {}

        if db:
            fl_doc = db.collection("stockpicker_factor_ledger").document("current").get()
            if fl_doc.exists:
                factor_ledger = fl_doc.to_dict()

            rej_doc = db.collection("stockpicker_rejection_analysis").document("current").get()
            if rej_doc.exists:
                rejection_analysis = rej_doc.to_dict()

            execution_summary = compute_execution_summary(db)
            weight_multipliers = load_weight_adjustments(db)
        else:
            execution_summary = {"status": "no_database"}
            weight_multipliers = {}

        return {
            "status": "success",
            "factor_ledger": factor_ledger,
            "weight_multipliers": weight_multipliers,
            "execution_summary": execution_summary,
            "rejection_analysis": rejection_analysis,
        }
    except Exception as e:
        logger.exception("Error getting feedback status")
        raise HTTPException(status_code=500, detail=f"Failed to fetch feedback status: {e}")


@app.post("/api/stock-picks/feedback/run-audit")
async def trigger_feedback_audit(request: Request):
    """
    Manually trigger the full closed-loop feedback engine:
    1. Forward alpha audit (t+1, t+5, t+20 vs benchmarks)
    2. Factor IC computation & dynamic weight adaptation
    3. Trade execution summary
    4. Rejection pattern analysis
    5. 90-day archive TTL cleanup
    """
    session_id = request.cookies.get("dashboard_session")
    if not is_valid_session(session_id):
        raise HTTPException(status_code=401, detail="Unauthorized")

    try:
        from stockpicker.feedback_engine import run_feedback_loop
        db = dashboard_data.db
        if not db:
            raise HTTPException(status_code=500, detail="Firestore database unavailable")

        results = run_feedback_loop(db)
        return {"status": "success", "feedback_results": results}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error running feedback audit")
        raise HTTPException(status_code=500, detail=f"Feedback audit failed: {e}")


@app.post("/api/stock-picks/feedback/execution")
async def submit_execution_feedback(request: Request):
    """
    Ingest trade execution feedback from trading bots when a position is closed.
    Links realized P&L and holding duration back to the immutable stock pick snapshot.
    """
    session_id = request.cookies.get("dashboard_session")
    if not is_valid_session(session_id):
        raise HTTPException(status_code=401, detail="Unauthorized")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    pick_id = body.get("pick_id")
    if not pick_id:
        raise HTTPException(status_code=400, detail="Missing required field: pick_id")

    realized_pnl = body.get("realized_pnl")
    if realized_pnl is None:
        raise HTTPException(status_code=400, detail="Missing required field: realized_pnl")

    trade_duration_days = body.get("trade_duration_days", 1)
    exit_reason = body.get("exit_reason", "manual_exit")
    slippage = body.get("slippage")
    execution_mode = body.get("execution_mode", "PAPER")
    metadata = body.get("metadata", {})

    try:
        from stockpicker.feedback_engine import ingest_execution_feedback
        db = dashboard_data.db
        res = ingest_execution_feedback(
            db=db,
            pick_id=pick_id,
            realized_pnl=float(realized_pnl),
            trade_duration_days=int(trade_duration_days),
            exit_reason=str(exit_reason),
            slippage=float(slippage) if slippage is not None else None,
            execution_mode=str(execution_mode),
            metadata=metadata,
        )
        return res
    except Exception as e:
        logger.exception(f"Error ingesting execution feedback for {pick_id}")
        raise HTTPException(status_code=500, detail=f"Failed to ingest feedback: {e}")


# =============================================================================
# IN-FLIGHT THESIS SENTINEL ENDPOINTS (Phase 6)
# =============================================================================

@app.get("/api/stock-picks/sentinel/status")
async def get_sentinel_status(request: Request):
    """
    Get current thesis telemetry and degradation states for all active bot positions.
    Returns status: 'disabled' if the feature is switched off.
    """
    session_id = request.cookies.get("dashboard_session")
    if not is_valid_session(session_id):
        raise HTTPException(status_code=401, detail="Unauthorized")

    try:
        from stockpicker.sentinel import audit_in_flight_positions, is_sentinel_enabled
        if not is_sentinel_enabled():
            return {
                "status": "disabled",
                "enabled": False,
                "message": "In-Flight Thesis Sentinel & Downstream Adaptive Gateway is currently switched off.",
            }
        db = dashboard_data.db
        summary = audit_in_flight_positions(db)
        return summary
    except Exception as e:
        logger.exception("Error checking sentinel status")
        raise HTTPException(status_code=500, detail=f"Failed to check sentinel status: {e}")


@app.post("/api/stock-picks/sentinel/audit")
async def trigger_sentinel_audit(request: Request):
    """
    Trigger manual pre-market in-flight position health audit.
    Evaluates score deltas, flags invalidations, and communicates action instructions to bots.
    If switched off, returns disabled status unless ?force=true is provided.
    """
    session_id = request.cookies.get("dashboard_session")
    if not is_valid_session(session_id):
        raise HTTPException(status_code=401, detail="Unauthorized")

    try:
        force = request.query_params.get("force", "").lower() in ("true", "1", "yes")
        from stockpicker.sentinel import audit_in_flight_positions, is_sentinel_enabled
        if not is_sentinel_enabled() and not force:
            return {
                "status": "disabled",
                "enabled": False,
                "message": "In-Flight Thesis Sentinel is currently switched off. Set SENTINEL_ENABLED=true or pass ?force=true to audit."
            }
        db = dashboard_data.db
        summary = audit_in_flight_positions(db, force=force)
        return {"status": "success", "sentinel_audit": summary}
    except Exception as e:
        logger.exception("Error running sentinel audit")
        raise HTTPException(status_code=500, detail=f"Failed to run sentinel audit: {e}")


@app.post("/api/stock-picks/sentinel/audit/internal")
async def trigger_internal_sentinel_audit(request: Request):
    """
    Token-guarded trigger for the VM systemd timer (bots#214).

    This route is exempt from the browser-session middleware because automated
    clients have no session cookie; authentication is performed here with a
    constant-time comparison against SENTINEL_AUDIT_TOKEN. 503 (not 401) when
    the server has no token configured makes a misconfigured deployment visible
    instead of indistinguishable from a bad credential.
    """
    supplied = request.headers.get("X-Sentinel-Token", "")
    if not SENTINEL_AUDIT_TOKEN:
        raise HTTPException(status_code=503, detail="Sentinel audit token not configured")
    if not supplied or not hmac.compare_digest(supplied.strip(), SENTINEL_AUDIT_TOKEN.strip()):
        raise HTTPException(status_code=401, detail="Unauthorized")

    try:
        from stockpicker.sentinel import audit_in_flight_positions
        db = dashboard_data.db
        summary = audit_in_flight_positions(db)
        return {"status": "success", "sentinel_audit": summary}
    except Exception as e:
        logger.exception("Error running scheduled sentinel audit")
        raise HTTPException(status_code=500, detail=f"Failed to run scheduled sentinel audit: {e}")


@app.post("/api/stock-picks/sentinel/toggle")
async def toggle_sentinel(request: Request):
    """
    Enable or disable the In-Flight Thesis Sentinel feature at runtime.
    Body: {"enabled": true} or {"enabled": false}
    """
    session_id = request.cookies.get("dashboard_session")
    if not is_valid_session(session_id):
        raise HTTPException(status_code=401, detail="Unauthorized")

    try:
        data = await request.json()
        enable = bool(data.get("enabled", False))
        from stockpicker.sentinel import set_sentinel_enabled, is_sentinel_enabled
        set_sentinel_enabled(enable)
        return {
            "status": "success",
            "enabled": is_sentinel_enabled(),
            "message": f"In-Flight Thesis Sentinel has been {'enabled' if enable else 'disabled'}."
        }
    except Exception as e:
        logger.exception("Error toggling sentinel status")
        raise HTTPException(status_code=500, detail=f"Failed to toggle sentinel: {e}")


@app.get("/api/entry-decisions")
async def get_entry_decisions(limit: int = 50, symbol: Optional[str] = None):
    """
    Get latest entry decisions (ALLOWED vs BLOCKED) from Firestore entry_decisions collection.

    Query params:
        limit: Number of records to return (default: 50, max: 200)
        symbol: Optional filter by ticker symbol (e.g. "IWM")

    Returns:
        {"decisions": [...]}
    """
    try:
        db = firestore.Client()
        query = db.collection("entry_decisions")

        if symbol:
            query = query.where(filter=firestore.FieldFilter("symbol", "==", symbol.upper()))

        docs = query.limit(min(limit, 200)).stream()
        decisions = []

        for doc in docs:
            d = doc.to_dict()
            d["id"] = doc.id
            if "timestamp" in d and hasattr(d["timestamp"], "isoformat"):
                d["timestamp"] = d["timestamp"].isoformat()
            decisions.append(d)

        return {"status": "success", "count": len(decisions), "decisions": decisions}

    except Exception as e:
        logger.error(f"Error fetching entry decisions: {e}")
        return {"status": "error", "message": str(e), "decisions": []}


# ===========================================================================
# Agent Efficiency Monitoring Subsystem (Issue #139)
# ===========================================================================

_agent_efficiency_service_instance: Optional[AgentEfficiencyService] = None


def get_agent_efficiency_service() -> AgentEfficiencyService:
    """Get or initialize the shared AgentEfficiencyService singleton."""
    global _agent_efficiency_service_instance
    if _agent_efficiency_service_instance is None:
        db = getattr(dashboard_data, "db", None)
        _agent_efficiency_service_instance = AgentEfficiencyService(db=db)
    elif getattr(_agent_efficiency_service_instance, "_db", None) is None and getattr(dashboard_data, "db", None) is not None:
        setattr(_agent_efficiency_service_instance, "_db", dashboard_data.db)
    return _agent_efficiency_service_instance




@app.get("/agent-efficiency", response_class=HTMLResponse)
async def agent_efficiency_page():
    """Serve the Agent Efficiency Measurement & Regular Monitoring page."""
    page_path = os.path.join(TEMPLATES_DIR, "agent_efficiency.html")
    if not os.path.exists(page_path):
        raise HTTPException(status_code=404, detail="Agent efficiency page not found")
    return FileResponse(page_path)


@app.get("/api/agent-efficiency/summary")
async def get_agent_efficiency_summary(response: Response = None, date: str = None):
    """
    Fleet-wide summary metrics, SLA compliance, and agent performance scorecard.
    Optional ``date=YYYY-MM-DD`` (ET) selects the day for the
    MarketForecastAgent daily situation (#873); invalid values fall back
    to today inside the service.
    """
    try:
        service = get_agent_efficiency_service()
        data = service.get_summary(date_str=date)
        if response:
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return data
    except Exception as e:
        logger.error(f"Error fetching agent efficiency summary: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to fetch efficiency summary: {str(e)}")


@app.get("/api/agent-efficiency/bot/{symbol}")
async def get_bot_agent_efficiency(symbol: str, response: Response = None):
    """
    Bot-specific agent efficiency metrics and parameter drift.
    """
    try:
        if not symbol or not symbol.strip():
            raise HTTPException(status_code=400, detail="Symbol parameter is required")
        service = get_agent_efficiency_service()
        data = service.get_bot_efficiency(symbol=symbol.strip().upper())
        if response:
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return data
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching bot efficiency for {symbol}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to fetch bot efficiency: {str(e)}")


@app.get("/api/agent-efficiency/history")
async def get_agent_efficiency_history(
    agent: str = "all",
    window: int = 7,
    response: Response = None
):
    """
    Historical time-series telemetry for agent scores, latency, and drift.
    """
    try:
        window_days = max(1, min(int(window), 90))
        service = get_agent_efficiency_service()
        data = service.get_history(agent=agent, window_days=window_days)
        if response:
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return data
    except Exception as e:
        logger.error(f"Error fetching agent efficiency history: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to fetch efficiency history: {str(e)}")


@app.get("/api/agent-efficiency/alerts")
async def get_agent_efficiency_alerts(response: Response = None):
    """
    Active alerts for latency breaches, parameter pinning, and negative alpha.
    """
    try:
        service = get_agent_efficiency_service()
        data = service.get_alerts()
        if response:
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return data
    except Exception as e:
        logger.error(f"Error fetching agent efficiency alerts: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to fetch efficiency alerts: {str(e)}")


@app.post("/api/agent-efficiency/daily-digest")
async def send_agent_efficiency_daily_digest(
    webhook_url: Optional[str] = None
):
    """
    Trigger immediate post-market session digest generation and dispatch (Phase 4 integration).
    """
    try:
        service = get_agent_efficiency_service()
        summary = service.get_summary()
        notifier = AgentEfficiencyNotifier(webhook_url=webhook_url)
        text_digest = notifier.format_daily_digest_text(summary)
        html_digest = notifier.format_daily_digest_html(summary)

        dispatched = False
        target_url = webhook_url or notifier.webhook_url
        if target_url:
            payload = {
                "text": text_digest,
                "html": html_digest,
                "summary": summary,
            }
            dispatched = notifier.dispatch_webhook(payload=payload, webhook_url=target_url)

        # Generate & persist consolidated daily rollup snapshot
        rollup = None
        try:
            rollup = service.generate_daily_rollup()
        except Exception as ex:
            logger.warning(f"Could not persist daily rollup snapshot: {ex}")

        return {
            "status": "success",
            "digest": {
                "text": text_digest,
                "html": html_digest,
            },
            "dispatched": dispatched,
            "rollup": rollup,
        }
    except Exception as e:
        logger.error(f"Error generating daily efficiency digest: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to generate daily digest: {str(e)}")


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8080))
    host = os.environ.get("HOST", "0.0.0.0")  # nosec B104
    uvicorn.run(app, host=host, port=port)

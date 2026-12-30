<!-- Auto-generated from AGENT_CONTEXT.md — do not edit manually -->
# Dashboard — AI Agent Context

## Strategy Objective (Goal Contract)

**Canonical contract:** `.agents/rules/agent_orchestration_spec.md` at the workspace root;
identical copy at `tradingbot-documentation/architecture/AGENT_ORCHESTRATION_SPEC.md`.
Load it before reasoning about entries, exits or risk.

Two distinct modes — do not conflate them:

- `cc_mode = INCOME` (covered-call income): maximize **retained net premium**
  (collected − buybacks − option costs) while preserving the 100-share underlying.
  **No fixed hold floor or minimum holding period** — the former 7–14 day / ≥168h
  median-hold rule was retired 2026-11-22 (bots#502): measured median stock hold is
  ~21–22h, so this is an assignment-tolerant, short-hold strategy with a small option
  overlay (**1-DTE calls fleet-wide, both modes: no buy-to-close on ordinary stock
  exits — exits defer to call expiry, ITM expiry assigns at the strike**; hard stops /
  emergency exits and a negative combined-profit check still BTC + sell immediately),
  **not** a 7–14 day theta-harvesting strategy. Success = net premium yield/retention,
  assignment/roll churn, and risk-adjusted return/max-DD vs same-symbol buy-and-hold.
  The stock hold is core-capped at 144h (`exit_policy.py`) — a ceiling, not a floor.
- `cc_mode = TOTAL_RETURN` (default, growth): maximize risk-adjusted net return (Sharpe)
  versus per-symbol buy-and-hold. **No fixed holding period** — winners run under trailing /
  trend-residence / ATR-target rules. Covered calls are a defensive yield overlay only.

Regime (`BULL` / `NEUTRAL` / `BEAR`) determines *posture*; `cc_mode` determines the
*objective*. **Neither mode has a fixed holding period**: do not impose the retired
7–14 day / ≥168h hold floor on INCOME bots (bots#502), and never impose any fixed
hold on growth bots. Hard risk exits and the BEAR defensive freeze always override
income posture (§2 of the contract).

**Return aim (both modes, §10 of the contract):** 15–18% p.a. in bull, 12–15% p.a. in
neutral, net of costs. These are aims backed by binding measurement and miss-review
duties — not guaranteed returns. Current status: not achieved.

## Main entry points
- API routes: `main.py` (FastAPI app, ~2800 lines — all routes defined here)
- Frontend (NVDA/bot focus view): `static/js/bot_focus.js` (primary UI logic)
- Frontend (main dashboard): `static/js/dashboard.js`
- Frontend (P&L reporting): `static/js/pnl-reporting.js`
- Frontend (stock picker): `static/js/stock_picker.js`
- Frontend shared config: `static/js/config.js` (API_ENDPOINTS, UPDATE_INTERVALS)
- Frontend utilities: `static/js/utils.js`, `static/js/pnl-utils.js`
- HTML templates: `templates/` (Jinja2 — bot_focus.html, index.html, learning_review.html)
- Bot config (read at startup): `config/bots.json`
- Stock picker logic: `stockpicker/core.py`, `stockpicker/runner.py`
- Tests: `tests/` (test_api.py, test_bot_control.py, test_dashboard_api.py)

## Important commands
- Start dev server: `cd tradingbot-dashboard && python main.py` → http://localhost:8080
- Run all tests: `pytest tests/ -v`
- Run API tests only: `pytest tests/api -q`
- Branching & Deploy: Regular work goes via `feat/*` or `fix/*` PRs into **`develop`** (`pr-checks.yml` runs on both `develop` and `main`). `main` is **protected on GitHub** (PR required, no force pushes/deletions) and blocked locally by `.git/hooks/pre-push`. **Any merge to `main` immediately triggers Cloud Run auto-deploy (~3 min)**, so promote `develop` → `main` with a **regular merge commit** (never squash) during a downtime window. For critical hotfixes, branch `hotfix/*` off `main` (PR → `main`, then back-merge `main` into `develop`) or cherry-pick the fix from `develop` onto a `hotfix/*` branch off `main`.
- Production URL: https://trading-dashboard-w2n5czslna-uc.a.run.app
- Update Cloud Run env vars & secrets: Sensitive credentials (`BOT_CONTROL_API_KEY`, `DASHBOARD_AUTHORIZED_EMAILS`, `NEWSAPI_KEY`, `FINNHUB_API_KEY`, `ALPHAVANTAGE_API_KEY`, `SEC_USER_AGENT`) are managed in Google Cloud Secret Manager (project `project-dfe26779-9849-4c97-9b6`) and mounted in Cloud Run via `--update-secrets`. Plain configuration variables (like `BOT_CONTROL_API_URL`) use `--update-env-vars KEY=VAL` (merges). NEVER use partial `--set-env-vars` as it deletes all other literal env vars (Issue #97 / Finding D25).

## Common mappings
- All API route definitions: `main.py` (search for `@app.get` / `@app.post`)
- API endpoint constants: `API_ENDPOINTS` object in `static/js/config.js`
- Polling intervals: `UPDATE_INTERVALS` in `static/js/config.js` (BOT_OVERVIEW: 15s, CHART: 60s, TABLES/LOGS: 30s)
- Event listeners (UI wiring): `attachEventListeners()` in `static/js/bot_focus.js`
- DOM updates helper: `updateElement(id, val, cls)` in `static/js/bot_focus.js`
- Chart rendering: `initializeChart()`, `updateChartData()`, `updateChart()` in `static/js/bot_focus.js`
- Bot position data: `GET /api/bot-overview` → Firestore `bot_overview` collection
- Bot health/status: `GET /api/bot-status/{symbol}` → Firestore `bot_status` collection
- Price chart data: `GET /api/historical-bars/{symbol}` → Firestore `historical_bars` collection
- Trade history: `GET /api/trade-history/all` → Firestore `trades` collection
- Bot logs: `GET /api/logs?botId=X` → Firestore `bot_logs` collection
- Stock picks: `GET /api/stock-picks`, `POST /api/stock-picks/run`
- Bot control (stop/start/reset): `POST /api/bot-control/stop|restart|reset/{bot_name}`
- Profile switching: `GET /api/bot-control/current-profile`, `POST /api/bot-control/switch-profile`
- Position orders: `POST /api/create-position|close-position` — refuse with 409 outside the resolved bot's market hours (#98); close-position routes scoped `(bucket_group, bucket_id)` pairs to disambiguate upward vs downward buckets (#65); session rules come from the vendored `market_hours.py` (verbatim copy of `tradingbot-bots/trading/market_hours.py`; per-bot `market_region`/`allow_extended_hours` optional in `bots.json`, defaults US/RTH)
- P&L statement: `GET /api/pnl-statement`
- Authentication: Firebase Google sign-in (issue #174) — ID token exchanged at `POST /api/auth/session`, verified server-side and checked against the `DASHBOARD_AUTHORIZED_EMAILS` allowlist (Secret Manager); `POST /logout` ends the session. The legacy TOTP `/authenticate` path was deleted after live verification

## Debugging rules
- Follow adaptation guidelines in `.agents/rules/agent_adaptation_rules.md` for fast diagnostics and incident logging
- Before exploratory debugging, check `.agents/knowledge/error_fingerprints.json` or run `python3 ../tradingbot-tools/scripts/diagnose_incident.py -q "<error>"`
- Automatically log fixed bugs to `../tradingbot-documentation/bug-resolution/BUG_RESOLUTION_LOG.md` without prompting the user
- For API errors: inspect `main.py` route handler and Firestore collection access first
- For UI changes that seem invisible: check `dataset.lastContent` on DOM elements — it suppresses duplicate updates; clear it or set a force-update flag
- For chart rendering issues: check SMA array length — must match chart data length exactly; extend when adding padding
- For event listener issues: check `attachEventListeners()` in `bot_focus.js` — listeners added inline won't survive re-renders
- For bot control failures: the bot control API is a separate service; check `tradingbot-services/` and the GCP VM
- For auth issues: Firebase failures (401 = token rejected, 403 = not on allowlist, 503 = allowlist/SDK not configured) are logged server-side with the SDK error code — check the logs first
- Never read the entire repository unless explicitly required

## Architecture notes
- Firestore is the source of truth; trading bots write, dashboard only reads — never write to Firestore from dashboard JS
- The one exception: dashboard writes to `dashboard_sessions`, `profile_switch_audit`, `learning_candidates` via POST endpoints
- SMA arrays must be extended when adding chart padding or Chart.js throws index-out-of-bounds errors
- Alpha Vantage rate limits chart refresh to 60s minimum interval
- `bot_focus.js` / `bot_focus.html` is the NVDA-focused view (primary); `dashboard.js` / `index.html` is the overview view
- Human login is Firebase-only since #174 — there is no access-code fallback

## Firestore collections
| Collection | Written by | Read by | Purpose |
|---|---|---|---|
| `bot_overview` | trading bots | dashboard | Position data, SMA values, bucket |
| `bot_status` | trading bots | dashboard | Health metrics, strategy state |
| `trades` | trading bots | dashboard | Trade history |
| `bot_logs` | trading bots | dashboard | Bot log messages |
| `historical_bars` | trading bots / Alpha Vantage | dashboard | OHLCV price data |
| `option_events` | trading bots | dashboard | Options chain events |
| `stock_picks` | stock picker | dashboard | Stock screener results |
| `bots` | dashboard | dashboard | Per-bot state (bot_{client_id}) |
| `dashboard_sessions` | dashboard | dashboard | Auth sessions |
| `profile_switch_audit` | dashboard | dashboard | Profile change log |
| `learning_candidates` | dashboard | dashboard | ML learning review queue |

### bot_overview document shape
`{ symbol, position_size, avg_cost, current_price, unrealized_pnl, sma5, sma20, bucket, last_updated }`

### bot_status document shape
`{ symbol, health, last_trade_time, error_count, strategy_state }`

## Task recipes

### Add a new GET API endpoint
1. Add route in `main.py`: `@app.get("/api/your-endpoint")`
2. Add constant to `API_ENDPOINTS` in `static/js/config.js`
3. Add fetch call in the appropriate polling function in `bot_focus.js`
4. Wire any UI trigger in `attachEventListeners()` in `bot_focus.js`

### Add a new POST API endpoint (bot control action)
1. Add route in `main.py`: `@app.post("/api/your-action")`
2. Add to `API_ENDPOINTS.BOT_CONTROL` in `static/js/config.js`
3. Add handler function in `bot_focus.js`
4. Register button click in `attachEventListeners()`

### Add a new chart feature
1. Update `updateChartData()` or `initializeChart()` in `bot_focus.js`
2. If adding a new data series, extend its array to match chart data length
3. Always call `priceChart.update()` after data changes
4. Test auto-scale enabled and disabled

### Deploy dashboard
Merge confirmed `develop` → `main` via PR (regular merge commit, never squash) during a downtime window → GitHub Actions auto-builds and deploys to Cloud Run (~3 min). Regular work goes to `develop`; critical fixes use `hotfix/*` off `main` (back-merged to `develop`) or cherry-pick from `develop`.

## Documentation
- System overview: `../tradingbot-documentation/guides/SYSTEM_OVERVIEW.md`
- Architecture overview: `../tradingbot-documentation/architecture/ARCHITECTURE.md`
- Dashboard architecture: `../tradingbot-documentation/architecture/DASHBOARD_ARCHITECTURE.md`
- Bot strategy: `../tradingbot-documentation/architecture/bot_strategy_document.md`
- StockPicker user guide: `../tradingbot-documentation/featureDocs/STOCKPICKER_GUIDE.md`
- StockPicker technical: `../tradingbot-documentation/featureDocs/STOCKPICKER_TECHNICAL.md`
- Deployment guide: `../tradingbot-documentation/deployment/README_DEPLOY.md`
- Dashboard deployment: `../tradingbot-documentation/deployment/DASHBOARD_DEPLOYMENT.md`
- Operator runbook: `../tradingbot-documentation/guides/OPERATOR_RUNBOOK.md`
- Changelog: `../tradingbot-documentation/CHANGELOG.md`

## Code Knowledge Graph
_Auto-updated 2026-12-30. Full graph: `tradingbot-tools/knowledge-graph/output/`_

### Key Classes
| Class | File | Role |
|---|---|---|
| `ActionRecord` | `adaptive_feedback_engine.py` | In-memory mirror of a single Firestore adaptive_action_log d |
| `AdapterMetrics` | `ibkr_adapter.py` | Thread-safe in-memory transport counters (no external I/O). |
| `AdaptiveCoveredCallAgent` | `adaptive_covered_call_agent.py` | Adaptive Covered Call Agent. |
| `AdaptiveCoveredCallConfig` | `config.py` | AdaptiveCoveredCallAgent config (#645 Option B: live agent). |
| `AdaptiveEntryAgent` | `adaptive_entry_agent.py` | Regime/volatility/macro adaptivity for the opportunity entry |
| `AdaptiveEntryConfig` | `config.py` | Adaptive entry-quality tuning for the #528 Opportunity Engin |
| `AdaptiveFeedbackEngine` | `adaptive_feedback_engine.py` | Records adaptive agent decisions, links outcomes on position |
| `AdaptivePnLAgent` | `adaptive_pnl_agent.py` | Adaptive Profit Loss Agent. |
| `AdaptivePnLConfig` | `config.py` | Configuration for Adaptive Profit Loss Agent. |
| `AddVerdict` | `exit_policy_engine.py` | Pyramid/scale-in verdict (ADR D4 rule 3: partial actions are |
| `AgentEfficiencyNotifier` | `services/agent_efficiency_notifier.py` | Handles formatting and webhook/email dispatch for agent effi |
| `AgentEfficiencyService` | `services/agent_efficiency_service.py` | Core aggregator service for evaluating agent performance, al |
| `AgentOrchestrator` | `agent_orchestrator.py` | Agent Orchestrator. |
| `AgentScoreCard` | `services/agent_efficiency_service.py` |  |
| `AlertRateLimiter` | `services/alert_rate_limiter.py` | Thread-safe rate limiter enforcing cooldowns, backoff, and h |

### Trade Entry Lifecycle
SMACrossoverTrader detects SMA5/SMA20 crossover on 1-hour bar → EntryFilterChain validates: RegimeFilter, RVolFloorFilter (15-min closes feed Opportunity features only) → UnifiedEntryHandler.execute_entry() → ExecutionManager.execute() → BasePaperTrader.on_entry_fill()

### Trade Exit Lifecycle
UnifiedExitHandler monitors per price tick: ATR profit target (2.0x ATR), trailing stop (0.5x ATR from peak), hard stop (-5%) → Exit condition met → ExecutionManager.execute() → BasePaperTrader.on_exit_fill() → DashboardClient.log_trade()

### Covered Call Lifecycle
SMACrossoverTrader checks covered call eligibility on each bar when in long position → CoveredCallManager.check_and_sell_call() → ExecutionManager.execute() → on_call_fill() → DashboardClient.log_option_event(type='sold')

### SMA Signal Pipeline
BasePaperTrader.reqHistoricalData() → SMACrossoverTrader._compute_sma() → SMACrossoverTrader detects crossover signal (LONG_ENTRY | LONG_EXIT | NEUTRAL) → BasePaperTrader._store_historical_bars_to_firestore() → SMACrossoverTrader._send_heartbeat()

### Bot Heartbeat
BasePaperTrader._heartbeat_loop() → Writes last_heartbeat timestamp, connection status, and SMA values to Firestore bot_status/{bot_id}

### Exit Priority Cascade (11-Level Short-Circuit)
`overnight_gap → emergency → stop_loss → atr_stop → peak_giveback_shield → trailing_stop → regime_flip → sma_slope → profit_target → max_hold → hold`

### Critical Order Invariants
| Invariant | Rule Summary | Enforced In |
|---|---|---|
| `INV_RTH_ORDER_ROUTING` | US equity market orders are prohibited outside RTH (9:3 | `execution_manager.py` |
| `INV_BUCKET_ALLOCATION_LIMIT` | Active positions are strictly partitioned by Bucket slo | `base.py`, `entry_handler.py` |
| `INV_CIRCUIT_BREAKER_COOLDOWN` | If consecutive order timeouts reach 7, the bot activate | `exit_handler.py`, `execution_manager.py` |
| `INV_COVERED_CALL_COLLATERAL` | Covered calls require holding >= 100 shares of underlyi | `options_manager.py`, `sma_covered_calls.py` |
| `INV_OFFSET_AWARE_UTC` | All timestamps across Firestore documents, state calcul | `base.py`, `dashboard.py`, `timestamp_utils.py` |

- Full contracts: `tradingbot-tools/knowledge-graph/output/invariants_and_contracts.md`

### Known Failure Modes & Diagnostic Playbook
| Error ID | Symptom | Quick Resolution |
|---|---|---|
| `ERR_TRAILING_STOP_BELOW_BREAK_EVEN` | A profit-protection trailing stop remains below en | Synchronize break_even_locked into trailing-stop state, persist i |
| `ERR_EXIT_HANDLER_REMAINING_QTY_UPSCALE` | Either (a) the Trade Log Auditor raises entry_exit | Validate and guard against bucket.remaining_quantity when positiv |
| `ERR_AUDITOR_FALSE_SLIPPAGE_INDUCED_STOP` | The Trade Log Auditor pages a stop/shield loss as  | Capture bid/ask and midpoint at order submission for both legs, p |
| `ERR_AUDITOR_HISTORICAL_BROKER_MISSING_FILL` | Operator receives high-severity audit notification | In auditor/pipeline.py, capture same-day broker execution snapsho |
| `ERR_IBKR_COMPETING_SESSION_10197` | Market data is frozen across all bots; tick stream | Stop competing gateway/session (e.g. 'sudo docker stop ib-gateway |
| `ERR_NAIVE_DATETIME` | Trade timestamps mismatched or offset datetime err | Use datetime.now(timezone.utc) or utcnow() helper. All Firestore  |

### Quick Verification Tools
- Fast parameter eval: `python3 tradingbot-tools/scripts/quick_backtest_eval.py --symbol <TICKER> --compact`
- Hypothesis comparison: `python3 tradingbot-tools/scripts/quick_backtest_eval.py --symbol <TICKER> --compare --param <key=val>`
- Incident diagnostic: `python3 tradingbot-tools/scripts/diagnose_incident.py -q '<error>'`

### For deeper questions
- Code structure: `tradingbot-tools/knowledge-graph/output/bots_graph.md`
- Runtime flows: `tradingbot-tools/knowledge-graph/output/flows.md`
- Order invariants & contracts: `tradingbot-tools/knowledge-graph/output/invariants_and_contracts.md`
- Incident diagnostics: `tradingbot-tools/knowledge-graph/output/error_catalog.md`

<!-- END CODE KNOWLEDGE GRAPH -->

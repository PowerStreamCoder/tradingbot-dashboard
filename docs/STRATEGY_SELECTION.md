# Strategy Selection — Dashboard Obligations (#730 Modular Engine)

**Related:** [tradingbot-bots#730](https://github.com/PowerStreamCoder/tradingbot-bots/issues/730) (modular trading engine), [ADR_MODULAR_TRADING_ENGINE.md](https://github.com/PowerStreamCoder/tradingbot-documentation/blob/main/architecture/ADR_MODULAR_TRADING_ENGINE.md) (tradingbot-documentation), [#594](https://github.com/PowerStreamCoder/tradingbot-bots/issues/594) (retire `tradingbot-config` repo)
**Status:** Phase A′ shipped in bots (PRs #731/#732); dashboard code adjustments tracked below.

## How strategy selection works now (bots side, Phase A′)

- The bots engine selects a trader class from a **static registry** (`tradingbot-bots/trading/strategy_registry.py`). Today the only registered name is `sma_crossover` (v1); unknown names fail closed at bot startup and at the bots deploy gate.
- `bots.json` `"strategy"` (set by this dashboard for provisioned bots, by Git config for core bots) is the selection input. The dashboard must only ever write **registered** names — today that means `sma_crossover` everywhere (current defaults in `main.py` provisioning paths already do this).
- Persisted bot state is stamped `{strategy_name, strategy_version, code_sha, config_sha}`. On a strategy switch (or registry version bump) the bot enters **manage-only mode**: exits/stops keep running, but *all* new entries — including manual `create_position` commands from this dashboard — are refused until an operator resolves the switch (flatten/ack) and the bot restarts in the off-hours window.

## Dashboard obligations

| # | Obligation | Current state |
|---|---|---|
| D1 | **Surface manage-only mode.** Read the bots-side flag (to be published to `bot_status`, see follow-up issue) and show “entries blocked — strategy switch pending” per bot; manual create/close commands must report the refusal reason instead of hanging as pending. | ⚠️ Not yet surfaced — bots currently log/print only. Tracked in the dashboard follow-up issue linked from #730. |
| D2 | **Strategy allowlist sync.** Provisioning defaults (`"sma_crossover"` literals in `main.py` stockpicker/manual paths) must stay within the bots registry. Long-term: derive the allowlist from the in-repo config snapshot (post-#594) rather than literals, so a second registered strategy becomes selectable without dashboard code edits. | ⚠️ Literals today (correct for the single registered strategy). |
| D3 | **Config-repo checkout removal.** `deploy-to-cloudrun.yml` checks out `tradingbot-config` and syncs `config/bots.json`; `main.py`/`stockpicker/` resolve sibling `../tradingbot-config` paths with bundled `config/` fallbacks. All of this consolidates under #594 (single-repo config in `tradingbot-bots/config/`). | **Done under #594** (2026-12-16): single-repo config, sibling repo deleted; dashboard load order is `../tradingbot-bots/config/bots.json` → bundled mirror → Firestore-provisioned. |
| D4 | **Display strategy + version.** Bot status already receives `strategy` via `update_strategy_name` at bot startup; trades carry `strategy_version`. Keep displaying both; recovered-trade path defaults version to `v1.0` until bots threads the stamp through (bots-side note in ADR §9). | ✅ Works for SMA v1 today. |
| D5 | **Manual entries under a switched strategy.** Manual positions are managed by the *selected* strategy's Exit section with `entry_source=manual_dashboard` provenance (excluded from calibration labels). Dashboard copy for manual create should not promise entries while a bot is in manage-only mode (D1). | ⚠️ Copy/behaviour pending D1. |

## What does NOT change for the dashboard in Phase A′

- Firestore collections/schemas (additive `strategy_name/version` fields only, bots side).
- Bot Control API command shapes (`create_position`, close, etc.).
- Sentinel premarket audit (`thesis_telemetry` consumption is bots-side `ctx`).
- StockPicker provisioning flow (#592) — provisioned bots get a registered `strategy` value and otherwise behave as today.

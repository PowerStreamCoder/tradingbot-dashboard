"""
Unit tests for the Institutional Multi-Bot P&L Statement Engine.
"""

import unittest
from datetime import datetime, timezone, timedelta
from services.pnl_statement_engine import (
    aggregate_portfolio_pnl,
    calculate_profit_factor,
    calculate_sharpe_and_sortino,
    calculate_max_drawdown,
    estimate_trade_commission,
    get_period_start_date,
    summarize_bot_strategy,
    PortfolioStatementResponse
)


class TestPnLStatementEngine(unittest.TestCase):
    def setUp(self):
        from services import pnl_statement_engine as _pse
        _pse._statement_cache.clear()
        self.now = datetime(2026, 10, 5, 12, 0, 0, tzinfo=timezone.utc)
        self.mock_configs = [
            {"name": "nvda_sma", "symbol": "NVDA", "client_id": 4, "strategy": "sma_crossover", "enabled": True, "allocated_capital": 70000.0},
            {"name": "iwm_sma", "symbol": "IWM", "client_id": 3, "strategy": "sma_momentum", "enabled": True, "allocated_capital": 46000.0},
            {"name": "spy_reversion", "symbol": "SPY", "client_id": 5, "strategy": "mean_reversion", "enabled": True, "allocated_capital": 36000.0}
        ]
        self.mock_bot_overview = {
            "nvda": {"symbol": "NVDA", "position_size": 100, "avg_cost": 120.0, "unrealized_pnl": 500.0},
            "iwm": {"symbol": "IWM", "position_size": 50, "avg_cost": 210.0, "unrealized_pnl": -150.0}
        }
        self.mock_trades = [
            {
                "timestamp": "2026-10-01T14:30:00Z",
                "symbol": "NVDA",
                "botId": 4,
                "profitLoss": 850.0,
                "option_pnl": 150.0,
                "commission": 2.50,
                "analysis_metadata": {"quantity": 100}
            },
            {
                "timestamp": "2026-10-02T15:00:00Z",
                "symbol": "NVDA",
                "botId": 4,
                "profitLoss": -200.0,
                "option_pnl": 50.0,
                "commission": 2.50,
                "analysis_metadata": {"quantity": 100}
            },
            {
                "timestamp": "2026-10-03T16:00:00Z",
                "symbol": "IWM",
                "botId": 3,
                "profitLoss": 420.0,
                "option_pnl": 0.0,
                "analysis_metadata": {"quantity": 50}
            }
        ]

    def test_profit_factor_calculation(self):
        # Normal
        self.assertEqual(calculate_profit_factor(1000.0, -500.0), 2.0)
        # Division by zero: 100% win rate -> undefined, never a fabricated sentinel
        self.assertIsNone(calculate_profit_factor(1000.0, 0.0))
        # No wins or losses
        self.assertIsNone(calculate_profit_factor(0.0, 0.0))

    def test_commission_estimation(self):
        # Explicit commission
        trade_with_comm = {"commission": 3.75}
        self.assertEqual(estimate_trade_commission(trade_with_comm), 3.75)

        # Fallback estimation: quantity = 500 -> 500 * 0.005 = 2.50 each way -> 5.00
        trade_est = {"analysis_metadata": {"quantity": 500}}
        self.assertEqual(estimate_trade_commission(trade_est), 5.00)

        # Min commission check: quantity = 10 -> $1.00 each way -> $2.00
        trade_min = {"analysis_metadata": {"quantity": 10}}
        self.assertEqual(estimate_trade_commission(trade_min), 2.00)

    def test_drawdown_calculation(self):
        nav_series = [100.0, 110.0, 105.0, 95.0, 100.0]
        # Peak is 110.0, trough is 95.0 -> (95 - 110) / 110 = -15 / 110 = -13.64%
        dd = calculate_max_drawdown(nav_series)
        self.assertEqual(dd, -13.64)

    def test_period_start_date(self):
        d_1d = get_period_start_date("1D", self.now)
        self.assertEqual(d_1d.day, self.now.day)
        self.assertEqual(d_1d.hour, 0)

        d_ytd = get_period_start_date("YTD", self.now)
        self.assertEqual(d_ytd.month, 1)
        self.assertEqual(d_ytd.day, 1)

    def test_aggregation_flow(self):
        statement = aggregate_portfolio_pnl(
            trades=self.mock_trades,
            bot_overview_data=self.mock_bot_overview,
            bot_configs=self.mock_configs,
            period="YTD",
            bot_scope="ALL",
            now=self.now
        )

        self.assertIsInstance(statement, PortfolioStatementResponse)
        self.assertEqual(statement.period, "YTD")
        self.assertEqual(statement.executive_kpis.total_trades, 3)

        # Realized PnL: 850 - 200 + 420 = 1070.0
        self.assertEqual(statement.executive_kpis.realized_pnl, 1070.0)

        # Unrealized PnL: 500 - 150 = 350.0
        self.assertEqual(statement.executive_kpis.unrealized_pnl, 350.0)

        # Total Net PnL = 1070 + 350 = 1420.0
        self.assertEqual(statement.executive_kpis.total_net_pnl, 1420.0)

        # Bot attribution records exist
        self.assertTrue(len(statement.bot_attribution) >= 2)
        nvda_bot = next(b for b in statement.bot_attribution if b.symbol == "NVDA")
        self.assertEqual(nvda_bot.trades_count, 2)
        self.assertEqual(nvda_bot.winning_trades, 1)
        self.assertEqual(nvda_bot.losing_trades, 1)
        self.assertEqual(nvda_bot.win_rate_pct, 50.0)

        # Cashflow Waterfall consolidation test
        wf = statement.cashflow_waterfall
        self.assertEqual(wf.winning_trades_count, 2)
        self.assertEqual(wf.losing_trades_count, 1)
        expected_net_cash = round(
            wf.gross_wins + wf.gross_losses + wf.option_premium_harvested + wf.commissions_and_fees + wf.net_financing,
            2
        )
        self.assertEqual(wf.net_cash_generated, expected_net_cash)

    def test_malformed_timestamp_is_skipped_in_daily_aggregation(self):
        """An unparseable trade timestamp must not break the daily heatmap."""
        baseline = aggregate_portfolio_pnl(
            trades=self.mock_trades,
            bot_overview_data=self.mock_bot_overview,
            bot_configs=self.mock_configs,
            period="YTD",
            bot_scope="ALL",
            now=self.now,
        )
        trades = self.mock_trades + [{
            "timestamp": "not-a-timestamp",
            "symbol": "NVDA",
            "botId": 4,
            "profitLoss": 999.0,
            "trading_mode": "live",
        }]
        with_bad = aggregate_portfolio_pnl(
            trades=trades,
            bot_overview_data=self.mock_bot_overview,
            bot_configs=self.mock_configs,
            period="YTD",
            bot_scope="ALL",
            now=self.now,
        )
        self.assertIsInstance(with_bad, PortfolioStatementResponse)
        self.assertEqual(
            [d.date for d in with_bad.calendar_heatmap],
            [d.date for d in baseline.calendar_heatmap],
        )

    def test_single_bot_scope(self):
        statement = aggregate_portfolio_pnl(
            trades=self.mock_trades,
            bot_overview_data=self.mock_bot_overview,
            bot_configs=self.mock_configs,
            period="YTD",
            bot_scope="NVDA",
            now=self.now
        )
        self.assertEqual(len(statement.bot_attribution), 1)
        self.assertEqual(statement.bot_attribution[0].symbol, "NVDA")

    def test_caching_behavior(self):
        # First call: cache miss
        st1 = aggregate_portfolio_pnl(
            trades=self.mock_trades,
            bot_overview_data=self.mock_bot_overview,
            bot_configs=self.mock_configs,
            now=self.now
        )
        self.assertFalse(st1.data_quality.cached)

        # Second call within TTL: cache hit
        now_later = self.now + timedelta(seconds=5)
        st2 = aggregate_portfolio_pnl(
            trades=self.mock_trades,
            bot_overview_data=self.mock_bot_overview,
            bot_configs=self.mock_configs,
            now=now_later
        )
        self.assertTrue(st2.data_quality.cached)
        self.assertEqual(st2.data_quality.cache_age_seconds, 5.0)

    def test_trading_mode_segmentation(self):
        # Setup trades with mixed paper and live modes
        mixed_trades = [
            {"timestamp": "2026-10-01T14:30:00Z", "symbol": "NVDA", "botId": 4, "profitLoss": 500.0, "trading_mode": "paper"},
            {"timestamp": "2026-10-02T14:30:00Z", "symbol": "NVDA", "botId": 4, "profitLoss": 300.0, "trading_mode": "live"},
            {"timestamp": "2026-10-03T14:30:00Z", "symbol": "IWM", "botId": 3, "profitLoss": -100.0, "trading_mode": "paper"},
            {"timestamp": "2026-10-04T14:30:00Z", "symbol": "IWM", "botId": 3, "profitLoss": 250.0, "trading_mode": "live"}
        ]

        # 1. Paper Mode: only paper trades (NVDA +500, IWM -100) -> 2 trades, realized = 400.0
        st_paper = aggregate_portfolio_pnl(
            trades=mixed_trades,
            bot_overview_data=self.mock_bot_overview,
            bot_configs=self.mock_configs,
            period="YTD",
            bot_scope="ALL",
            mode="paper",
            now=self.now
        )
        self.assertEqual(st_paper.trading_mode, "paper")
        self.assertEqual(st_paper.executive_kpis.total_trades, 2)
        self.assertEqual(st_paper.executive_kpis.realized_pnl, 400.0)
        self.assertEqual(st_paper.executive_kpis.nav, 100000.00)

        # 2. Live Mode: only live trades (NVDA +300, IWM +250) -> 2 trades, realized = 550.0
        st_live = aggregate_portfolio_pnl(
            trades=mixed_trades,
            bot_overview_data=self.mock_bot_overview,
            bot_configs=self.mock_configs,
            period="YTD",
            bot_scope="ALL",
            mode="live",
            now=self.now
        )
        self.assertEqual(st_live.trading_mode, "live")
        self.assertEqual(st_live.executive_kpis.total_trades, 2)
        self.assertEqual(st_live.executive_kpis.realized_pnl, 550.0)
        self.assertEqual(st_live.executive_kpis.nav, 184520.40)

        # 3. All / Both Mode: all 4 trades -> realized = 950.0
        st_all = aggregate_portfolio_pnl(
            trades=mixed_trades,
            bot_overview_data=self.mock_bot_overview,
            bot_configs=self.mock_configs,
            period="YTD",
            bot_scope="ALL",
            mode="all",
            now=self.now
        )
        self.assertEqual(st_all.trading_mode, "all")
        self.assertEqual(st_all.executive_kpis.total_trades, 4)
        self.assertEqual(st_all.executive_kpis.realized_pnl, 950.0)
        self.assertEqual(st_all.executive_kpis.nav, 284520.40)

        # Verify bot execution mode tagging
        nvda_bot = next(b for b in st_all.bot_attribution if b.symbol == "NVDA")
        self.assertEqual(nvda_bot.trading_mode, "BOTH")

    def test_trading_mode_cache_isolation(self):
        mixed_trades = [
            {"timestamp": "2026-10-01T14:30:00Z", "symbol": "NVDA", "botId": 4, "profitLoss": 500.0, "trading_mode": "paper"},
            {"timestamp": "2026-10-02T14:30:00Z", "symbol": "NVDA", "botId": 4, "profitLoss": 300.0, "trading_mode": "live"}
        ]
        # Query paper mode
        p1 = aggregate_portfolio_pnl(trades=mixed_trades, bot_overview_data={}, bot_configs=self.mock_configs, mode="paper", now=self.now)
        # Query live mode immediately after
        l1 = aggregate_portfolio_pnl(trades=mixed_trades, bot_overview_data={}, bot_configs=self.mock_configs, mode="live", now=self.now)
        # Must be different data, not a cache collision
        self.assertEqual(p1.trading_mode, "paper")
        self.assertEqual(l1.trading_mode, "live")
        self.assertEqual(p1.executive_kpis.realized_pnl, 500.0)
        self.assertEqual(l1.executive_kpis.realized_pnl, 300.0)
        self.assertFalse(l1.data_quality.cached)

    def test_live_mode_zero_state(self):
        # Scenario matching current production: trades exist but only in paper mode
        paper_only_trades = [
            {"timestamp": "2026-10-01T14:30:00Z", "symbol": "NVDA", "botId": 4, "profitLoss": 500.0, "trading_mode": "paper"},
            {"timestamp": "2026-10-02T14:30:00Z", "symbol": "IWM", "botId": 3, "profitLoss": -100.0, "trading_mode": "paper"}
        ]

        st_live = aggregate_portfolio_pnl(
            trades=paper_only_trades,
            bot_overview_data={},
            bot_configs=self.mock_configs,
            period="YTD",
            bot_scope="ALL",
            mode="live",
            now=self.now
        )

        self.assertEqual(st_live.trading_mode, "live")
        self.assertEqual(len(st_live.bot_attribution), 0)
        self.assertEqual(st_live.executive_kpis.total_trades, 0)
        self.assertEqual(st_live.executive_kpis.realized_pnl, 0.0)
        self.assertEqual(st_live.executive_kpis.unrealized_pnl, 0.0)
        self.assertEqual(st_live.executive_kpis.total_net_pnl, 0.0)
        self.assertEqual(st_live.executive_kpis.nav, 0.0)
        self.assertEqual(st_live.executive_kpis.starting_nav, 0.0)
        self.assertEqual(st_live.executive_kpis.free_cash, 0.0)
        self.assertEqual(st_live.executive_kpis.margin_utilization_pct, 0.0)
        self.assertEqual(st_live.executive_kpis.cash_buffer_pct, 0.0)
        self.assertEqual(st_live.executive_kpis.alpha_pct, 0.0)
        self.assertEqual(st_live.executive_kpis.benchmark_return_pct, 0.0)
        self.assertIsNone(st_live.executive_kpis.sharpe_ratio)
        self.assertIsNone(st_live.executive_kpis.sortino_ratio)
        self.assertEqual(st_live.executive_kpis.max_drawdown_pct, 0.0)
        self.assertEqual(st_live.cashflow_waterfall.margin_interest_paid, 0.0)
        self.assertEqual(st_live.cashflow_waterfall.cash_yield_earned, 0.0)
        self.assertTrue(all(pt == 0.0 for pt in st_live.equity_curve.portfolio_returns_pct))
        self.assertTrue(all(pt == 0.0 for pt in st_live.equity_curve.benchmark_returns_pct))
        self.assertEqual(st_live.risk_insights[0].title, "No Live Trading Bots Active")

    def test_bucketed_firestore_bot_overview_unrealized_pnl(self):
        """Production bot_overview/current stores botN -> bucketM -> unrealizedPnL (camelCase)."""
        firestore_overview = {
            # bot4 has explicit symbol and two active buckets + one cleared bucket with stale unrealizedPnL
            "bot4": {
                "symbol": "NVDA",
                "currentPrice": 135.0,
                "bucket1": {
                    "entryPrice": 130.0,
                    "quantity": 100,
                    "side": "long",
                    "currentPrice": 135.0,
                    "unrealizedPnL": 495.50,
                },
                "bucket2": {
                    "entryPrice": 132.0,
                    "quantity": 50,
                    "side": "long",
                    # Omit unrealizedPnL to verify mark-to-market fallback using parent currentPrice
                },
                "bucket3": {
                    "entryPrice": None,
                    # Stale field left behind by Firestore merge=True on bucket clear must be ignored
                    "unrealizedPnL": 9999.0,
                },
            },
            # bot3 omits top-level 'symbol' (resolved via client_id=3 -> IWM) and has a short downward bucket
            "bot3": {
                "bucket1001": {
                    "entryPrice": 215.0,
                    "quantity": 40,
                    "side": "short",
                    "currentPrice": 212.0,
                    "unrealizedPnL": 118.25,
                }
            },
        }

        statement = aggregate_portfolio_pnl(
            trades=self.mock_trades,
            bot_overview_data=firestore_overview,
            bot_configs=self.mock_configs,
            period="YTD",
            bot_scope="ALL",
            now=self.now,
        )

        # NVDA: 495.50 + (135.0 - 132.0) * 50 = 645.50
        # IWM:  118.25
        # Total unrealized = 763.75; realized = 1070.0; total_net = 1833.75
        self.assertEqual(statement.executive_kpis.unrealized_pnl, 763.75)
        self.assertEqual(statement.executive_kpis.total_net_pnl, 1833.75)

        nvda_bot = next(b for b in statement.bot_attribution if b.symbol == "NVDA")
        iwm_bot = next(b for b in statement.bot_attribution if b.symbol == "IWM")
        self.assertEqual(nvda_bot.unrealized_pnl, 645.50)
        self.assertEqual(nvda_bot.deployed_capital, 19600.0)  # 100*130 + 50*132
        self.assertEqual(iwm_bot.unrealized_pnl, 118.25)
        self.assertEqual(iwm_bot.deployed_capital, 8600.0)   # 40*215

    def test_bucketed_overview_extract_edge_cases(self):
        """extract_bot_overview_metrics handles raw Firestore envelope, lists, and bad numbers."""
        from services.pnl_statement_engine import extract_bot_overview_metrics

        envelope = {
            "data": {
                "bot4": {
                    "symbol": "NVDA",
                    "trading_mode": "paper",
                    "bucket1": {
                        "entryPrice": 120.0,
                        "quantity": 10,
                        "unrealizedPnL": "not-a-number",
                        "currentPrice": 125.0,
                    },
                    "bucket2": {
                        "entryPrice": 120.0,
                        "quantity": 10,
                        "unrealizedPnL": 50.0,
                        "trading_mode": "live",
                    },
                },
                "bot99": {"bucket1": {"entryPrice": 10.0, "unrealizedPnL": 25.0}},  # unknown bot99
                "bad_entry": "not-a-dict",
            },
            "updated_at": "2026-10-05T12:00:00Z",
        }
        unr_paper, dep_paper = extract_bot_overview_metrics(envelope, self.mock_configs, mode="paper")
        # bucket1 falls back to (125-120)*10=50; bucket2 is filtered out in paper mode
        self.assertEqual(unr_paper["NVDA"], 50.0)
        self.assertEqual(dep_paper["NVDA"], 1200.0)

        unr_live, _ = extract_bot_overview_metrics(envelope, self.mock_configs, mode="live")
        self.assertNotIn("NVDA", unr_live)

        # Top-level live bot filtered in paper mode, and paper bucket filtered in live mode
        mixed_modes = {
            "bot4": {"symbol": "NVDA", "trading_mode": "live", "bucket1": {"entryPrice": 100.0, "quantity": 1, "unrealizedPnL": 10.0}},
            "bot3": {"symbol": "IWM", "bucket1": {"entryPrice": 100.0, "quantity": 1, "unrealizedPnL": 20.0, "trading_mode": "paper"}},
        }
        unr_p, _ = extract_bot_overview_metrics(mixed_modes, self.mock_configs, mode="paper")
        self.assertNotIn("NVDA", unr_p)
        self.assertEqual(unr_p["IWM"], 20.0)
        unr_l, _ = extract_bot_overview_metrics(mixed_modes, self.mock_configs, mode="live")
        self.assertEqual(unr_l["NVDA"], 10.0)
        self.assertEqual(unr_l["IWM"], 0.0)

        list_overview = [{"client_id": 3, "bucket1": {"entryPrice": 200.0, "quantity": 5, "unrealizedPnL": -30.0}}]
        unr_list, dep_list = extract_bot_overview_metrics(list_overview, self.mock_configs, mode="both")
        self.assertEqual(unr_list["IWM"], -30.0)
        self.assertEqual(dep_list["IWM"], 1000.0)

        self.assertEqual(extract_bot_overview_metrics("invalid", self.mock_configs), ({}, {}))

    def test_summarize_bot_strategy_keeps_key_parameters_concise(self):
        cases = [
            # Real bots with runtime covered_calls enriched from config/bots/*.json
            (
                {
                    "strategy": "sma_crossover",
                    "strategy_track": "TOTAL_RETURN",
                    "covered_calls": {"use_covered_calls": True, "cc_mode": "TOTAL_RETURN"},
                    "description": "NVDA SMA 5/20 crossover trader with covered calls",
                },
                "Total Return · SMA 5/20 · CC",
            ),
            (
                {
                    "strategy": "sma_crossover",
                    "strategy_track": "GROWTH",
                    "covered_calls": {"use_covered_calls": False, "cc_mode": "TOTAL_RETURN"},
                    "description": "INSW automated trader - GROWTH strategy (Moderate risk)",
                },
                "Growth · SMA 5/20 · No CC · Mod. Risk",
            ),
            (
                {
                    "strategy": "sma_crossover",
                    "strategy_track": "INCOME",
                    "covered_calls": {"use_covered_calls": True, "cc_mode": "INCOME"},
                    "description": "IWM SMA 5/20 crossover trader with tick execution",
                },
                "Income Mode · SMA 5/20 · CC · Tick",
            ),
            (
                {
                    "strategy": "sma_crossover",
                    "strategy_track": "TOTAL_RETURN",
                    "covered_calls": {"use_covered_calls": False, "cc_mode": "TOTAL_RETURN"},
                    "description": "CAT growth: SMA 5/20 directional long AND short (short path bug fixed), no covered calls",
                },
                "Total Return · SMA 5/20 · No CC · Long/Short",
            ),
            (
                {
                    "strategy": "sma_crossover",
                    "strategy_track": "INCOME",
                    "covered_calls": {"use_covered_calls": True, "cc_mode": "INCOME"},
                    "description": "QQQ income: SMA 5/20 long base + covered-call premium harvest (INCOME mode, no rolls); .5k clears the 100-share contract floor; shorts enabled 2026-12-11 (flag-only, $2k short bucket)",
                },
                "Income Mode · SMA 5/20 · CC · Shorts",
            ),
            (
                {
                    "strategy": "sma_crossover",
                    "strategy_track": "TOTAL_RETURN",
                    "covered_calls": {"use_covered_calls": False, "cc_mode": "TOTAL_RETURN"},
                    "description": "AFRM growth: SMA 5/20 directional trader with covered calls disabled (TOTAL_RETURN strategy, moderate risk)",
                },
                "Total Return · SMA 5/20 · No CC · Mod. Risk",
            ),
            (
                {
                    "strategy": "daily_swing",
                    "strategy_track": "GROWTH",
                    "covered_calls": {"use_covered_calls": False, "cc_mode": "TOTAL_RETURN"},
                    "description": "#730 Phase C SHADOW bot: daily Donchian/SMA200 plugin records signals only (no orders). Paper canary later, gated on shadow evidence + dashboard#228.",
                },
                "Growth · Donchian/SMA200 · Shadow · No CC",
            ),
            (
                {
                    "strategy": "sma_crossover",
                    "strategy_track": "TOTAL_RETURN",
                    "covered_calls": {"use_covered_calls": True, "cc_mode": "TOTAL_RETURN"},
                    "description": "MSFT total-return: SMA 5/20 long + covered-call overlay; Opportunity Engine remains shadow-only pending label validation.",
                },
                "Total Return · SMA 5/20 · CC",
            ),
            # Structured cc_mode fallback when strategy_track is missing
            ({"strategy": "sma_crossover", "covered_calls": {"cc_mode": "INCOME"}}, "Income Mode · SMA 5/20"),
            ({"strategy": "sma_crossover", "covered_calls": {"cc_mode": "GROWTH"}}, "Growth · SMA 5/20"),
            ({"strategy": "sma_crossover", "covered_calls": {"cc_mode": "TOTAL_RETURN"}}, "Total Return · SMA 5/20"),
            # Negation-safe prose fallbacks (no structured track/cc_mode)
            ({"description": "Non-income growth trader without covered calls"}, "Growth · No CC"),
            ({"description": "Formerly income bot, now growth; no covered-call overlay"}, "Growth · No CC"),
            ({"description": "Covered calls off, no shorts enabled"}, "No CC"),
            ({"description": "Covered calls: false, shorts disabled"}, "No CC"),
            ({"description": "Total-return strategy, no orders yet"}, "Total Return"),
            # Critical flags never silently truncated even with 5+ signals
            (
                {
                    "strategy": "sma_crossover",
                    "strategy_track": "INCOME",
                    "covered_calls": {"use_covered_calls": True, "cc_mode": "INCOME"},
                    "description": "Shadow bot with shorts enabled and tick execution",
                },
                "Income Mode · SMA 5/20 · Shadow · CC · Shorts",
            ),
            # Other strategy names, Donchian without SMA200, and raw description fallback
            ({"description": "Daily Donchian breakout"}, "Donchian"),
            ({"strategy": "mean-reversion"}, "Mean Reversion"),
            ({"description": "Custom note, with comma"}, "Custom note, with comma"),
            ({"strategy": "sma_crossover"}, "SMA 5/20"),
            ({}, "Automated Execution"),
        ]
        for cfg, expected in cases:
            with self.subTest(cfg=cfg):
                self.assertEqual(summarize_bot_strategy(cfg), expected)

    def test_strategy_preserves_full_description_and_sets_summary(self):
        long_desc = "QQQ income: SMA 5/20 long base + covered-call premium harvest (INCOME mode, no rolls); shorts enabled"
        configs = [
            {
                "name": "qqq_sma",
                "symbol": "QQQ",
                "client_id": 7,
                "strategy": "sma_crossover",
                "strategy_track": "INCOME",
                "covered_calls": {"use_covered_calls": True, "cc_mode": "INCOME"},
                "enabled": True,
                "description": long_desc,
            }
        ]
        statement = aggregate_portfolio_pnl(
            trades=[],
            bot_overview_data={},
            bot_configs=configs,
            period="YTD",
            bot_scope="ALL",
            now=self.now,
        )
        qqq = statement.bot_attribution[0]
        self.assertEqual(qqq.strategy, long_desc)
        self.assertEqual(qqq.strategy_summary, "Income Mode · SMA 5/20 · CC · Shorts")


if __name__ == '__main__':
    unittest.main()


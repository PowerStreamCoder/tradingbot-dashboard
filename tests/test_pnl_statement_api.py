"""
API tests for GET /api/pnl-statement in tradingbot-dashboard.
"""

import unittest
from unittest.mock import patch, MagicMock
from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient
from main import app, authenticated_sessions
from services import pnl_statement_engine


class TestPnLStatementAPI(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        pnl_statement_engine._statement_cache.clear()
        # Set up authenticated session (naive datetime to match main.py)
        self.session_id = "test-pnl-session-789"
        authenticated_sessions[self.session_id] = datetime.now() + timedelta(hours=2)
        self.client.cookies.set("dashboard_session", self.session_id)

    def tearDown(self):
        authenticated_sessions.pop(self.session_id, None)

    @patch("main.get_all_trade_history")
    @patch("main.load_bot_configs")
    @patch("main.dashboard_data._load_bot_data")
    def test_get_pnl_statement_success(self, mock_load_bot, mock_configs, mock_trades):
        # Setup mocks
        mock_trades.return_value = {
            "trades": [
                {
                    "timestamp": "2026-10-01T14:30:00Z",
                    "symbol": "NVDA",
                    "botId": 4,
                    "profitLoss": 500.0,
                    "option_pnl": 100.0,
                    "commission": 2.0
                },
                {
                    "timestamp": "2026-10-02T15:30:00Z",
                    "symbol": "IWM",
                    "botId": 3,
                    "profitLoss": -150.0,
                    "option_pnl": 0.0,
                    "commission": 2.0
                }
            ]
        }
        mock_configs.return_value = {
            "bots": [
                {"name": "nvda_sma", "symbol": "NVDA", "client_id": 4, "strategy": "sma_crossover", "enabled": True},
                {"name": "iwm_sma", "symbol": "IWM", "client_id": 3, "strategy": "sma_momentum", "enabled": True}
            ]
        }
        mock_load_bot.return_value = {
            "nvda": {"symbol": "NVDA", "position_size": 100, "avg_cost": 120.0, "unrealized_pnl": 250.0}
        }

        # Request
        response = self.client.get("/api/pnl-statement?period=YTD&bot=ALL")
        self.assertEqual(response.status_code, 200)

        data = response.json()
        self.assertEqual(data["period"], "YTD")
        self.assertEqual(data["bot_scope"], "ALL")
        self.assertIn("executive_kpis", data)
        self.assertIn("cashflow_waterfall", data)
        self.assertIn("bot_attribution", data)
        self.assertIn("equity_curve", data)
        self.assertIn("calendar_heatmap", data)

        # Check total trades and realized P&L (500 - 150 = 350.0)
        self.assertEqual(data["executive_kpis"]["total_trades"], 2)
        self.assertEqual(data["executive_kpis"]["realized_pnl"], 350.0)

    @patch("main.get_all_trade_history")
    @patch("main.load_bot_configs")
    @patch("main.dashboard_data._load_bot_data")
    def test_pnl_statement_caching_header(self, mock_load_bot, mock_configs, mock_trades):
        mock_trades.return_value = {"trades": []}
        mock_configs.return_value = {"bots": []}
        mock_load_bot.return_value = {}

        # 1st call -> MISS
        res1 = self.client.get("/api/pnl-statement?period=1M")
        self.assertEqual(res1.status_code, 200)
        self.assertIn("MISS", res1.headers.get("X-Cache-Status", ""))

        # 2nd call -> HIT
        res2 = self.client.get("/api/pnl-statement?period=1M")
        self.assertEqual(res2.status_code, 200)
        self.assertIn("HIT", res2.headers.get("X-Cache-Status", ""))

    @patch("main.get_all_trade_history")
    @patch("main.load_bot_configs")
    @patch("main.dashboard_data._load_bot_data")
    def test_pnl_statement_api_mode_parameter(self, mock_load_bot, mock_configs, mock_trades):
        mock_trades.return_value = {
            "trades": [
                {"timestamp": "2026-10-01T14:30:00Z", "symbol": "NVDA", "botId": 4, "profitLoss": 200.0, "trading_mode": "paper"},
                {"timestamp": "2026-10-02T15:30:00Z", "symbol": "NVDA", "botId": 4, "profitLoss": 400.0, "trading_mode": "live"}
            ]
        }
        mock_configs.return_value = {
            "bots": [{"name": "nvda_sma", "symbol": "NVDA", "client_id": 4, "strategy": "sma_crossover", "enabled": True}]
        }
        mock_load_bot.return_value = {}

        # 1. Paper Mode
        res_paper = self.client.get("/api/pnl-statement?mode=paper")
        self.assertEqual(res_paper.status_code, 200)
        d_paper = res_paper.json()
        self.assertEqual(d_paper["trading_mode"], "paper")
        self.assertEqual(d_paper["executive_kpis"]["total_trades"], 1)
        self.assertEqual(d_paper["executive_kpis"]["realized_pnl"], 200.0)

        # 2. Live Mode
        res_live = self.client.get("/api/pnl-statement?mode=live")
        self.assertEqual(res_live.status_code, 200)
        d_live = res_live.json()
        self.assertEqual(d_live["trading_mode"], "live")
        self.assertEqual(d_live["executive_kpis"]["total_trades"], 1)
        self.assertEqual(d_live["executive_kpis"]["realized_pnl"], 400.0)

        # 3. All / Both Mode
        res_all = self.client.get("/api/pnl-statement?mode=all")
        self.assertEqual(res_all.status_code, 200)
        d_all = res_all.json()
        self.assertEqual(d_all["trading_mode"], "all")
        self.assertEqual(d_all["executive_kpis"]["total_trades"], 2)
        self.assertEqual(d_all["executive_kpis"]["realized_pnl"], 600.0)

    @patch("main.get_all_trade_history")
    @patch("main.load_bot_configs")
    @patch("main.dashboard_data._load_bot_data")
    def test_pnl_statement_api_bucketed_unrealized_pnl(self, mock_load_bot, mock_configs, mock_trades):
        """API must surface unrealizedPnL from Firestore botN -> bucketM records."""
        mock_trades.return_value = {
            "trades": [
                {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "symbol": "IWM",
                    "botId": 3,
                    "profitLoss": -262.31,
                    "trading_mode": "paper",
                }
            ]
        }
        mock_configs.return_value = {
            "bots": [
                {"name": "iwm_sma", "symbol": "IWM", "client_id": 3, "strategy": "sma_crossover", "enabled": True, "profile": "paper"},
                {"name": "nvda_sma", "symbol": "NVDA", "client_id": 4, "strategy": "sma_crossover", "enabled": True, "profile": "paper"},
            ]
        }
        mock_load_bot.return_value = {
            "bot3": {
                "symbol": "IWM",
                "bucket1": {"entryPrice": 210.0, "quantity": 50, "unrealizedPnL": 325.50},
            },
            "bot4": {
                "bucket1": {"entryPrice": 130.0, "quantity": 100, "unrealizedPnL": 412.25},
                "bucket2": {"entryPrice": None, "unrealizedPnL": 999.0},
            },
        }

        res = self.client.get("/api/pnl-statement?period=1D&bot=ALL&mode=all")
        self.assertEqual(res.status_code, 200)
        kpis = res.json()["executive_kpis"]
        self.assertEqual(kpis["realized_pnl"], -262.31)
        self.assertEqual(kpis["unrealized_pnl"], 737.75)
        self.assertEqual(kpis["total_net_pnl"], 475.44)

    @patch("main.get_all_trade_history")
    @patch("main.load_bot_configs")
    @patch("main.load_bot_parameters")
    @patch("main.dashboard_data._load_bot_data")
    def test_pnl_statement_enriches_strategy_summary_without_mutating_cache(
        self, mock_load_bot, mock_load_params, mock_configs, mock_trades
    ):
        cached_iwm = {
            "name": "iwm_sma",
            "symbol": "IWM",
            "client_id": 3,
            "strategy": "sma_crossover",
            "strategy_track": "INCOME",
            "description": "IWM SMA 5/20 crossover trader with tick execution",
            "enabled": True,
        }
        cached_err = {
            "name": "err_sma",
            "symbol": "ERR",
            "client_id": 99,
            "strategy": "sma_crossover",
            "strategy_track": "GROWTH",
            "description": "ERR automated trader - GROWTH strategy",
            "enabled": True,
        }
        mock_trades.return_value = {"trades": []}
        mock_configs.return_value = {"bots": [cached_iwm, cached_err]}
        mock_load_bot.return_value = {}

        def _fake_params(sym):
            if sym == "IWM":
                return {"covered_calls": {"use_covered_calls": True, "cc_mode": "INCOME"}}
            raise RuntimeError("boom")

        mock_load_params.side_effect = _fake_params

        res = self.client.get("/api/pnl-statement?period=YTD&bot=ALL&mode=all")
        self.assertEqual(res.status_code, 200)
        by_sym = {b["symbol"]: b for b in res.json()["bot_attribution"]}
        self.assertEqual(by_sym["IWM"]["strategy"], cached_iwm["description"])
        self.assertEqual(by_sym["IWM"]["strategy_summary"], "Income Mode · SMA 5/20 · CC · Tick")
        self.assertEqual(by_sym["ERR"]["strategy_summary"], "Growth · SMA 5/20")
        # Original cached config dict must not be mutated
        self.assertNotIn("covered_calls", cached_iwm)


if __name__ == '__main__':
    unittest.main()


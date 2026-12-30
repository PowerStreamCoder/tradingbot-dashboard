"""
Hermetic unit tests for AgentEfficiencyService.
"""

import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch

from services.agent_efficiency_service import (
    AgentEfficiencyService,
    LatencyStats,
    HARD_SAFETY_CLAMPS,
    SLA_P99_THRESHOLD_MS,
    SLA_MAX_THRESHOLD_MS,
    NEGATIVE_ALPHA_THRESHOLD,
)


class _FakeDoc:
    def __init__(self, doc_id, data):
        self.id = doc_id
        self._data = dict(data)

    def to_dict(self):
        return dict(self._data)


class _FakeDocRef:
    def __init__(self, doc_id, storage):
        self.id = doc_id
        self._storage = storage

    def set(self, data):
        self._storage[self.id] = data


class _FakeStream:
    def __init__(self, docs):
        self._docs = list(docs)

    def stream(self):
        return iter(self._docs)


class _FakeCollection:
    def __init__(self, docs, storage=None, fail_order_by=False):
        self._docs = list(docs)
        self._storage = storage if storage is not None else {}
        self._fail_order_by = fail_order_by

    def limit(self, n):
        return _FakeStream(self._docs[:n])

    def stream(self):
        return iter(self._docs)

    def document(self, doc_id):
        return _FakeDocRef(doc_id, self._storage)

    def order_by(self, field, direction=None):
        if self._fail_order_by:
            raise RuntimeError(f"Missing index on {field}")
        rev = "DESC" in str(direction).upper()
        sorted_docs = sorted(self._docs, key=lambda d: str(d.to_dict().get(field) or ""), reverse=rev)
        return _FakeCollection(sorted_docs, storage=self._storage, fail_order_by=self._fail_order_by)


class _FakeDb:
    def __init__(self, collections=None, fail_order_by=False):
        self._collections = collections or {}
        self._fail_order_by = fail_order_by
        self.storage = {}

    def collection(self, name):
        docs = self._collections.get(name, [])
        coll_storage = self.storage.setdefault(name, {})
        return _FakeCollection(
            [_FakeDoc(d.get("doc_id", f"{name}_{i}"), d) for i, d in enumerate(docs)],
            storage=coll_storage,
            fail_order_by=self._fail_order_by
        )


class TestAgentEfficiencyService(unittest.TestCase):
    def setUp(self):
        self.mock_db = _FakeDb()
        self.service = AgentEfficiencyService(db=self.mock_db, cache_ttl=60.0)

    def test_categorize_rvol_block_reason(self):
        """Live RVOL floor gate (RVolFloorFilter) maps to the rvol_too_low bucket."""
        cat = AgentEfficiencyService._categorize_entry_block_reason
        self.assertEqual(
            cat({"filter_name": "RVolFloorFilter",
                 "reason": "RVOL 0.40x below floor 0.60x"}),
            "rvol_too_low",
        )

    def test_calculate_latency_percentiles_empty(self):
        stats = AgentEfficiencyService.calculate_latency_percentiles([])
        self.assertEqual(stats.count, 0)
        self.assertEqual(stats.p50_ms, 0.0)
        self.assertEqual(stats.p99_ms, 0.0)
        self.assertEqual(stats.max_ms, 0.0)
        self.assertEqual(stats.sla_breaches, 0)

    def test_calculate_latency_percentiles_populated(self):
        # 100 values from 1ms to 1000ms
        durations = [i * 10.0 for i in range(1, 101)]
        stats = AgentEfficiencyService.calculate_latency_percentiles(durations)
        self.assertEqual(stats.count, 100)
        self.assertEqual(stats.p50_ms, 500.0)
        self.assertEqual(stats.p95_ms, 950.0)
        self.assertEqual(stats.p99_ms, 990.0)
        self.assertEqual(stats.max_ms, 1000.0)
        # Breaches above 500ms: 510..1000 = 50 values
        self.assertEqual(stats.sla_breaches, 50)

    def test_calculate_effectiveness_score(self):
        # Empty actions
        self.assertEqual(AgentEfficiencyService.calculate_effectiveness_score([]), 0.0)

        # All positive actions
        actions_pos = [
            {"resolved": True, "final_pnl": 150.0, "realized_r": 1.5},
            {"resolved": True, "final_pnl": 50.0, "realized_r": 0.5},
        ]
        self.assertEqual(AgentEfficiencyService.calculate_effectiveness_score(actions_pos), 1.0)

        # All negative actions
        actions_neg = [
            {"resolved": True, "final_pnl": -150.0, "realized_r": -1.0},
            {"resolved": True, "final_pnl": -50.0, "realized_r": -0.5},
        ]
        self.assertEqual(AgentEfficiencyService.calculate_effectiveness_score(actions_neg), -1.0)

        # Mixed actions with outcome sub-dict
        actions_mixed = [
            {"outcome": {"resolved": True, "final_pnl": 100.0}},
            {"outcome": {"resolved": True, "final_pnl": -100.0}},
            {"outcome": {"resolved": False, "final_pnl": 0.0}},  # unresolved ignored
        ]
        self.assertEqual(AgentEfficiencyService.calculate_effectiveness_score(actions_mixed), 0.0)

        # Window limiting
        actions_rolling = [{"resolved": True, "final_pnl": -10.0}] * 20 + [{"resolved": True, "final_pnl": 10.0}] * 5
        # With window=5, should only take last 5 positive actions
        self.assertEqual(AgentEfficiencyService.calculate_effectiveness_score(actions_rolling, window=5), 1.0)

    def test_get_summary_empty_collections(self):
        summary = self.service.get_summary()
        self.assertIn("timestamp", summary)
        self.assertEqual(summary["fleet_health"], "HEALTHY")
        self.assertEqual(len(summary["agent_scores"]), 9)  # +1 MLExitArbitrator (#646), +1 MarketForecastAgent (#873)
        self.assertIn("AgentOrchestrator", summary["agent_scores"])
        self.assertIn("MLExitArbitrator", summary["agent_scores"])
        self.assertIn("AdaptivePnLAgent", summary["agent_scores"])
        self.assertIn("AdaptiveFeedbackEngine", summary["agent_scores"])
        self.assertIn("TradeLogAuditor", summary["agent_scores"])

    def test_get_summary_with_mock_data(self):
        db_data = {
            "adaptive_action_log": [
                {
                    "symbol": "NVDA",
                    "action_type": "break_even_lock",
                    "resolved": True,
                    "final_pnl": 250.0,
                    "realized_r": 1.2,
                    "context": {"peak_unrealized_pnl": 400.0},
                    "created_at": datetime.now(timezone.utc).isoformat(),
                },
                {
                    "symbol": "IWM",
                    "action_type": "entry_filter",
                    "resolved": True,
                    "final_pnl": 100.0,
                    "context": {"block_reason": "none"},
                    "created_at": datetime.now(timezone.utc).isoformat(),
                },
                {
                    "symbol": "IWM",
                    "action_type": "entry_blocked_mtf",
                    "context": {"block_reason": "entry_blocked_mtf"},
                    "created_at": datetime.now(timezone.utc).isoformat(),
                },
                {
                    "symbol": "QQQ",
                    "action_type": "covered_call_harvest",
                    "context": {
                        "premium_harvested": 180.0,
                        "equity_upside_capped": 50.0,
                        "assigned": False,
                    },
                    "created_at": datetime.now(timezone.utc).isoformat(),
                },
            ],
            "applied_changes": [
                {
                    "symbol": "NVDA",
                    "parameter": "break_even_lock_r_multiple",
                    "old_value": 1.0,
                    "new_value": 1.05,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            ],
            "execution_metrics": [
                {
                    "cascade_phase_adaptive_ns": 450_000_000,  # 450ms
                    "cascade_phase_marks_ns": 20_000_000,      # 20ms
                    "cascade_phase_orders_ns": 15_000_000,     # 15ms
                    "proximity_throttled": True,
                },
                {
                    "cascade_phase_adaptive_ns": 200_000_000,  # 200ms
                    "cascade_phase_marks_ns": 25_000_000,
                    "cascade_phase_orders_ns": 10_000_000,
                    "proximity_throttled": False,
                },
            ],
            "learning_candidates": [
                {"candidate_id": "c1", "status": "approved"},
                {"candidate_id": "c2", "status": "rejected"},
            ],
            "audit_findings": [
                {"finding_id": "f1", "severity": "LOW"},
            ],
            "bot_overview": [
                {"symbol": "NVDA", "regime_status": "BULL", "strategy_intent": "TREND_MOMENTUM_GROWTH"},
                {"symbol": "IWM", "regime_status": "NEUTRAL", "strategy_intent": "NEUTRAL_RANGE_HARVEST"},
            ],
        }
        service = AgentEfficiencyService(db=_FakeDb(db_data))
        summary = service.get_summary()

        self.assertEqual(summary["fleet_health"], "HEALTHY")
        self.assertAlmostEqual(summary["aggregate_alpha"]["net_giveback_saved"], 150.0)
        self.assertAlmostEqual(summary["aggregate_alpha"]["premium_harvested"], 180.0)

        # Check AgentOrchestrator
        orch = summary["agent_scores"]["AgentOrchestrator"]
        self.assertEqual(orch["status"], "HEALTHY")
        self.assertEqual(orch["metrics"]["intent_match_rate"], 1.0)

        # Check AdaptiveEntryAgent
        entry = summary["agent_scores"]["AdaptiveEntryAgent"]
        self.assertEqual(entry["metrics"]["total_signals_evaluated"], 2)
        self.assertEqual(entry["metrics"]["selectivity_ratio"], 0.5)

        # Check AdaptivePnLAgent
        pnl = summary["agent_scores"]["AdaptivePnLAgent"]
        self.assertEqual(pnl["metrics"]["realized_r_mean"], 1.2)
        self.assertEqual(pnl["metrics"]["breakeven_conversion_rate"], 1.0)

        # Check AdaptiveCoveredCallAgent
        cc = summary["agent_scores"]["AdaptiveCoveredCallAgent"]
        self.assertEqual(cc["metrics"]["premium_harvested_total"], 180.0)
        self.assertEqual(cc["metrics"]["opportunity_cost_delta"], 130.0)

        # Check LearningEngine
        learning = summary["agent_scores"]["LearningEngine"]
        self.assertEqual(learning["metrics"]["candidates_generated"], 2)
        self.assertEqual(learning["metrics"]["adoption_rate"], 0.5)

        # Check TradeLogAuditor
        auditor = summary["agent_scores"]["TradeLogAuditor"]
        self.assertEqual(auditor["status"], "HEALTHY")
        self.assertEqual(auditor["metrics"]["critical_findings"], 0)

        # Check caching: subsequent call returns identical object
        cached_summary = service.get_summary()
        self.assertEqual(summary["timestamp"], cached_summary["timestamp"])

    def test_card_parity_verification_metrics(self):
        """Every fleet card exposes verification-grade metrics (ML parity).

        PnL/CC/Learning/Auditor previously exposed only 2-4 metric keys while
        MLExitArbitrator exposed 9; the extra keys below are derived from the
        same already-fetched docs (no new collections) so each headline can
        be reconciled from its own card.
        """
        db_data = {
            "adaptive_action_log": [
                {
                    "symbol": "NVDA", "action_type": "break_even_lock",
                    "resolved": True, "final_pnl": 250.0, "realized_r": 1.2,
                    "context": {"peak_unrealized_pnl": 400.0},
                    "created_at": datetime.now(timezone.utc).isoformat(),
                },
                {
                    "symbol": "NVDA", "action_type": "scale_out",
                    "resolved": True, "final_pnl": -50.0, "realized_r": -0.5,
                    "context": {"peak_unrealized_pnl": 100.0},
                    "created_at": datetime.now(timezone.utc).isoformat(),
                },
                {
                    "symbol": "QQQ", "action_type": "covered_call_harvest",
                    "context": {"premium_harvested": 180.0, "equity_upside_capped": 50.0, "assigned": False},
                    "created_at": datetime.now(timezone.utc).isoformat(),
                },
                {
                    "symbol": "QQQ", "action_type": "covered_call_harvest",
                    "context": {"premium_harvested": 20.0, "equity_upside_capped": 80.0, "assigned": True},
                    "created_at": datetime.now(timezone.utc).isoformat(),
                },
            ],
            "learning_candidates": [
                {"candidate_id": "c1", "status": "approved"},
                {"candidate_id": "c2", "status": "modified"},
                {"candidate_id": "c3", "status": "rejected"},
                {"candidate_id": "c4", "status": "pending_review"},
            ],
            "audit_findings": [
                {"finding_id": "f1", "severity": "CRITICAL"},
                {"finding_id": "f2", "severity": "HIGH"},
                {"finding_id": "f3", "severity": "LOW"},
                {"finding_id": "f4"},
            ],
            "bot_overview": [
                {"symbol": "NVDA", "regime_status": "BULL", "strategy_intent": "TREND_MOMENTUM_GROWTH"},
                {"symbol": "IWM", "regime_status": "BEAR", "strategy_intent": "TREND_MOMENTUM_GROWTH"},
            ],
        }
        summary = AgentEfficiencyService(db=_FakeDb(db_data)).get_summary()
        self.assertEqual(summary["agent_count"], 9)
        self.assertEqual(len(summary["agent_scores"]), 9)  # +1 MarketForecastAgent (#873)

        orch = summary["agent_scores"]["AgentOrchestrator"]["metrics"]
        self.assertEqual(orch["total_regime_checks"], 2)
        self.assertEqual(orch["intent_matches"], 1)

        pnl = summary["agent_scores"]["AdaptivePnLAgent"]["metrics"]
        self.assertEqual(pnl["r_sample_count"], 2)
        self.assertEqual(pnl["positive_r_count"], 1)
        self.assertEqual(pnl["positive_r_rate"], 0.5)
        self.assertEqual(pnl["breakeven_green_closes"], 1)
        self.assertEqual(pnl["giveback_events_count"], 2)
        self.assertAlmostEqual(pnl["total_peak_unrealized_pnl"], 500.0)
        self.assertAlmostEqual(pnl["max_single_giveback_saved"], 150.0)

        cc = summary["agent_scores"]["AdaptiveCoveredCallAgent"]["metrics"]
        self.assertEqual(cc["covered_call_events_count"], 2)
        self.assertEqual(cc["assignments_avoided"], 1)
        self.assertEqual(cc["assigned_count"], 1)
        self.assertAlmostEqual(cc["equity_upside_capped_total"], 130.0)
        self.assertAlmostEqual(cc["mean_premium_per_event"], 100.0)

        learning = summary["agent_scores"]["LearningEngine"]["metrics"]
        self.assertEqual(learning["candidates_generated"], 4)
        self.assertEqual(learning["pending_review_count"], 1)
        self.assertEqual(learning["rejected_count"], 1)
        self.assertEqual(learning["modified_count"], 1)
        self.assertEqual(learning["candidates_by_status"]["approved"], 1)

        auditor = summary["agent_scores"]["TradeLogAuditor"]["metrics"]
        self.assertEqual(auditor["critical_severity_count"], 1)
        self.assertEqual(auditor["high_severity_count"], 1)
        self.assertEqual(auditor["non_critical_findings"], 2)
        self.assertEqual(auditor["severity_counts"]["LOW"], 1)
        self.assertEqual(auditor["severity_counts"]["UNKNOWN"], 1)
        # Combined count stays name-compatible for existing consumers.
        self.assertEqual(auditor["critical_findings"], 2)

    def test_ml_exit_status_aggregation_stub_and_approved(self):
        """#646: fleet ML status/policy aggregate from bot_overview docs."""
        stub_docs = [
            {
                "symbol": "NVDA",
                "regime_status": "BULL",
                "strategy_intent": "TREND_MOMENTUM_GROWTH",
                "ml_exit_arbitration_enabled": True,
                "ml_arbitration_invocations": 0,
                "ml_exit_arbitration_resolved_policy": "parity",
                "ml_exit_model_status": "stub",
                "ml_exit_model_trained_at": 0.0,
                "ml_exit_model_sample_count": 0,
                "ml_exit_model_profit_head_count": 0,
                "ml_exit_model_validation_approved": False,
            },
            {
                "symbol": "IWM",
                "regime_status": "NEUTRAL",
                "strategy_intent": "NEUTRAL_RANGE_HARVEST",
                "ml_exit_arbitration_enabled": True,
                "ml_arbitration_invocations": 0,
                "ml_exit_arbitration_resolved_policy": "parity",
                "ml_exit_model_status": "stub",
                "ml_exit_model_trained_at": 0.0,
                "ml_exit_model_sample_count": 0,
                "ml_exit_model_profit_head_count": 0,
                "ml_exit_model_validation_approved": False,
            },
        ]
        service = AgentEfficiencyService(db=_FakeDb({"bot_overview": stub_docs}))
        metrics = service.get_summary()["agent_scores"]["AgentOrchestrator"]["metrics"]
        self.assertEqual(metrics["ml_exit_model_status"], "stub")
        self.assertEqual(metrics["ml_exit_arbitration_resolved_policy"], "parity")
        self.assertTrue(metrics["ml_exit_arbitration_enabled"])  # flag on, model dormant
        self.assertEqual(metrics["ml_exit_model_sample_count"], 0)

        approved_docs = [
            dict(
                stub_docs[0],
                ml_exit_arbitration_resolved_policy="ml_weighted",
                ml_exit_model_status="approved",
                ml_exit_model_trained_at=1_800_000_000.0,
                ml_exit_model_sample_count=420,
                ml_exit_model_profit_head_count=4,
                ml_exit_model_validation_approved=True,
            ),
            stub_docs[1],
        ]
        service = AgentEfficiencyService(db=_FakeDb({"bot_overview": approved_docs}))
        metrics = service.get_summary()["agent_scores"]["AgentOrchestrator"]["metrics"]
        self.assertEqual(metrics["ml_exit_model_status"], "approved")
        self.assertEqual(metrics["ml_exit_arbitration_resolved_policy"], "ml_weighted")
        self.assertEqual(metrics["ml_exit_model_sample_count"], 420)
        self.assertEqual(metrics["ml_exit_model_profit_head_count"], 4)
        self.assertEqual(metrics["ml_exit_model_trained_at"], 1_800_000_000.0)
        self.assertTrue(metrics["ml_exit_model_validation_approved"])

    def test_mc_metrics_aggregation_shadow_gate_and_legacy(self):
        """bots#544: fleet MC status aggregates from bot_overview mc_* docs.

        Shadow counts sum and last-probabilities surface as fleet max;
        one gate-active bot wins over shadow peers; legacy docs without
        mc_* fields read as disabled/zero/None, never crash.
        """
        def docs(**overrides_by_symbol):
            base = [
                {"symbol": "NVDA", "regime_status": "BULL",
                 "strategy_intent": "TREND_MOMENTUM_GROWTH"},
                {"symbol": "IWM", "regime_status": "NEUTRAL",
                 "strategy_intent": "NEUTRAL_RANGE_HARVEST"},
            ]
            for d in base:
                d.update(overrides_by_symbol.get(d["symbol"], {}))
            return base

        def metrics_for(overview):
            svc = AgentEfficiencyService(db=_FakeDb({"bot_overview": overview}))
            return svc.get_summary()["agent_scores"]["AgentOrchestrator"]["metrics"]

        # Shadow fleet: evaluations sum, probabilities max.
        m = metrics_for(docs(
            NVDA={"mc_enabled": True, "mc_shadow_mode": True, "mc_evaluations": 10,
                  "mc_gate_defers": 0, "mc_last_p_assignment": 0.3, "mc_last_p_stop_hit": 0.2},
            IWM={"mc_enabled": True, "mc_shadow_mode": True, "mc_evaluations": 5,
                 "mc_gate_defers": 0, "mc_last_p_assignment": 0.7, "mc_last_p_stop_hit": 0.1},
        ))
        self.assertTrue(m["mc_enabled"])
        self.assertTrue(m["mc_shadow_mode"])
        self.assertFalse(m["mc_gate_active"])
        self.assertEqual(m["mc_evaluations"], 15)
        self.assertEqual(m["mc_gate_defers"], 0)
        self.assertEqual(m["mc_last_p_assignment"], 0.7)
        self.assertEqual(m["mc_last_p_stop_hit"], 0.2)

        # One gate-active bot wins over a shadowing peer.
        m = metrics_for(docs(
            NVDA={"mc_enabled": True, "mc_shadow_mode": False, "mc_evaluations": 3,
                  "mc_gate_defers": 2, "mc_last_p_assignment": 0.9, "mc_last_p_stop_hit": 0.4},
            IWM={"mc_enabled": True, "mc_shadow_mode": True, "mc_evaluations": 5,
                 "mc_gate_defers": 0, "mc_last_p_assignment": 0.7, "mc_last_p_stop_hit": 0.1},
        ))
        self.assertTrue(m["mc_gate_active"])
        self.assertFalse(m["mc_shadow_mode"])
        self.assertEqual(m["mc_gate_defers"], 2)

        # Legacy docs (pre-#544 bots): disabled, zeroed, None probabilities.
        m = metrics_for(docs())
        self.assertFalse(m["mc_enabled"])
        self.assertFalse(m["mc_gate_active"])
        self.assertEqual(m["mc_evaluations"], 0)
        self.assertIsNone(m["mc_last_p_assignment"])
        self.assertIsNone(m["mc_last_p_stop_hit"])

    def test_mc_ml_metrics_from_production_current_doc_shape(self):
        """Production bot_overview is ONE `current` doc with per-bot payloads
        nested under data.botN (+ stale flat data.mc_*/ml_* left by pre-fix
        publishers). Aggregation must read the per-bot payloads and ignore
        the stale flat scalars (no double-count) — regression for the
        bots#544 follow-up where the card always read Off/0."""
        overview = [{
            "doc_id": "current",
            "data": {
                "bot1": {"symbol": "NVDA", "mc_enabled": True, "mc_shadow_mode": True,
                         "mc_evaluations": 10, "mc_gate_defers": 0,
                         "mc_last_p_assignment": 0.3, "mc_last_p_stop_hit": 0.2,
                         "ml_exit_arbitration_enabled": True,
                         "ml_arbitration_invocations": 4},
                "bot2": {"symbol": "IWM", "mc_enabled": True, "mc_shadow_mode": True,
                         "mc_evaluations": 5, "mc_gate_defers": 1,
                         "mc_last_p_assignment": 0.7, "mc_last_p_stop_hit": 0.1,
                         "ml_exit_arbitration_enabled": True,
                         "ml_arbitration_invocations": 2},
                "mc_evaluations": 999,
                "ml_arbitration_invocations": 999,
            },
        }]
        svc = AgentEfficiencyService(db=_FakeDb({"bot_overview": overview}))
        m = svc.get_summary()["agent_scores"]["AgentOrchestrator"]["metrics"]
        self.assertTrue(m["mc_enabled"])
        self.assertEqual(m["mc_evaluations"], 15)
        self.assertEqual(m["mc_gate_defers"], 1)
        self.assertEqual(m["mc_last_p_assignment"], 0.7)
        self.assertEqual(m["ml_arbitration_invocations"], 6)

    def test_mc_ml_metrics_legacy_flat_data_fallback(self):
        """Pre-fix publishers wrote shared flat data.mc_*/ml_* scalars.
        With no per-bot payloads present they surface exactly once."""
        overview = [{
            "doc_id": "current",
            "data": {
                "mc_enabled": True, "mc_shadow_mode": True, "mc_evaluations": 7,
                "mc_gate_defers": 1, "mc_last_p_assignment": 0.55,
                "mc_last_p_stop_hit": None,
                "ml_exit_arbitration_enabled": True, "ml_arbitration_invocations": 9,
            },
        }]
        svc = AgentEfficiencyService(db=_FakeDb({"bot_overview": overview}))
        m = svc.get_summary()["agent_scores"]["AgentOrchestrator"]["metrics"]
        self.assertTrue(m["mc_enabled"])
        self.assertEqual(m["mc_evaluations"], 7)
        self.assertEqual(m["mc_gate_defers"], 1)
        self.assertEqual(m["mc_last_p_assignment"], 0.55)
        self.assertEqual(m["ml_arbitration_invocations"], 9)

    def test_ml_exit_card_status_mapping_and_fleet_health(self):
        """#646 viz: dedicated MLExitArbitrator card; stub=PAUSED (fleet stays
        HEALTHY), revoked=DEGRADED (fleet DEGRADED), approved=HEALTHY."""
        def docs(status, policy="parity", approved=False):
            return [{
                "symbol": "NVDA",
                "regime_status": "BULL",
                "strategy_intent": "TREND_MOMENTUM_GROWTH",
                "ml_exit_arbitration_enabled": True,
                "ml_arbitration_invocations": 3,
                "ml_critical_bypass_count": 1,
                "ml_exit_arbitration_resolved_policy": policy,
                "ml_exit_model_status": status,
                "ml_exit_model_trained_at": 1_727_000_000.0,
                "ml_exit_model_sample_count": 420,
                "ml_exit_model_profit_head_count": 4,
                "ml_exit_model_validation_approved": approved,
            }]

        summary = AgentEfficiencyService(db=_FakeDb({"bot_overview": docs("stub")})).get_summary()
        card = summary["agent_scores"]["MLExitArbitrator"]
        self.assertEqual(card["status"], "PAUSED")
        self.assertEqual(card["headline_metric_name"], "Model Status")
        self.assertEqual(card["headline_metric_value"], "stub")
        self.assertEqual(card["metrics"]["ml_arbitration_invocations"], 3)
        self.assertEqual(card["metrics"]["ml_critical_bypass_count"], 1)
        self.assertEqual(summary["fleet_health"], "HEALTHY")

        summary = AgentEfficiencyService(
            db=_FakeDb({"bot_overview": docs("validation_revoked")})
        ).get_summary()
        self.assertEqual(summary["agent_scores"]["MLExitArbitrator"]["status"], "DEGRADED")
        self.assertEqual(summary["fleet_health"], "DEGRADED")

        summary = AgentEfficiencyService(
            db=_FakeDb({"bot_overview": docs("approved", policy="ml_shadow", approved=True)})
        ).get_summary()
        card = summary["agent_scores"]["MLExitArbitrator"]
        self.assertEqual(card["status"], "HEALTHY")
        self.assertEqual(card["headline_metric_value"], "approved")
        self.assertEqual(summary["fleet_health"], "HEALTHY")

    def test_ml_exit_card_js(self):
        """#646 viz: MLExitArbitrator submetrics render policy/samples/trained."""
        import shutil
        import subprocess
        from pathlib import Path

        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        script = Path(__file__).parent / "js" / "test_ml_exit_card.js"
        result = subprocess.run([node, str(script)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_ml_exit_status_label_js(self):
        """#646: scorecard JS shows Parity (stub), never bare Enabled for a stub."""
        import shutil
        import subprocess
        from pathlib import Path

        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        script = Path(__file__).parent / "js" / "test_ml_exit_status_label.js"
        result = subprocess.run([node, str(script)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_get_bot_efficiency(self):
        db_data = {
            "adaptive_action_log": [
                {
                    "symbol": "NVDA",
                    "action_type": "break_even_lock",
                    "resolved": True,
                    "final_pnl": 200.0,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
            ],
            "applied_changes": [
                {
                    "symbol": "NVDA",
                    "parameter": "break_even_lock_r_multiple",
                    "baseline_value": 1.0,
                    "new_value": 2.0,  # Max clamp pinned
                }
            ]
        }
        service = AgentEfficiencyService(db=_FakeDb(db_data))
        res = service.get_bot_efficiency("NVDA")

        self.assertEqual(res["symbol"], "NVDA")
        self.assertEqual(res["status"], "HEALTHY")
        self.assertEqual(res["rolling_score"], 1.0)
        self.assertEqual(res["actions_count"], 1)

        # Check pinned clamp
        be_param = res["parameter_states"]["break_even_lock_r_multiple"]
        self.assertTrue(be_param["is_pinned"])
        self.assertEqual(be_param["current_value"], 2.0)
        self.assertEqual(be_param["drift_pct"], 100.0)

    def test_get_history(self):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        db_data = {
            "adaptive_action_log": [
                {
                    "symbol": "NVDA",
                    "resolved": True,
                    "final_pnl": 100.0,
                    "created_at": f"{today}T12:00:00Z",
                    "context": {"peak_unrealized_pnl": 150.0},
                }
            ],
            "execution_metrics": [
                {
                    "timestamp": f"{today}T12:00:00Z",
                    "cascade_phase_adaptive_ns": 300_000_000,
                }
            ]
        }
        service = AgentEfficiencyService(db=_FakeDb(db_data))
        hist = service.get_history(agent="AdaptivePnLAgent", window_days=7)

        self.assertEqual(hist["agent"], "AdaptivePnLAgent")
        self.assertEqual(hist["window_days"], 7)
        self.assertTrue(len(hist["series"]) >= 7)

        today_point = [p for p in hist["series"] if p["date"] == today][0]
        self.assertEqual(today_point["actions_count"], 1)
        self.assertEqual(today_point["rolling_score"], 1.0)
        self.assertEqual(today_point["p99_latency_ms"], 300.0)
        self.assertEqual(today_point["giveback_saved"], 50.0)

    def test_get_alerts_triggers(self):
        db_data = {
            "execution_metrics": [
                {"cascade_phase_adaptive_ns": 600_000_000},    # 600ms > 500ms SLA
                {"cascade_phase_adaptive_ns": 2_500_000_000},  # 2500ms > 2000ms MAX SLA
            ],
            "adaptive_action_log": [
                {"resolved": True, "final_pnl": -100.0} for _ in range(10)
            ],
            "applied_changes": [
                {
                    "doc_id": "trip_001",
                    "symbol": "NVDA",
                    "circuit_breaker_trip": True,
                    "param": "break_even_lock_r_multiple",
                    "delta_pf": -0.22,
                }
            ]
        }
        service = AgentEfficiencyService(db=_FakeDb(db_data))
        alerts_res = service.get_alerts()
        alerts = alerts_res["alerts"]

        self.assertTrue(any(a["metric"] == "p99_latency_ms" for a in alerts))
        self.assertTrue(any(a["metric"] == "max_latency_ms" for a in alerts))
        self.assertTrue(any(a["metric"] == "rolling_score" and a["value"] == -1.0 for a in alerts))
        self.assertTrue(any(a["metric"] == "circuit_breaker_trip" for a in alerts))

    def test_cache_clear_and_lazy_db(self):
        service = AgentEfficiencyService(db=None)
        with patch("google.cloud.firestore.Client") as mock_fs:
            mock_fs.return_value = self.mock_db
            db = service._get_db()
            self.assertEqual(db, self.mock_db)

        # Test error initializing db
        service_err = AgentEfficiencyService(db=None)
        with patch("google.cloud.firestore.Client", side_effect=Exception("client init error")):
            with self.assertRaises(Exception):
                service_err._get_db()

        # Test cache clear and expiration
        service._set_in_cache("test_key", "test_val")
        self.assertEqual(service._get_from_cache("test_key"), "test_val")
        service._cache.clear()
        self.assertIsNone(service._get_from_cache("test_key"))

        # Test TTL expiration
        service.cache_ttl = 0.001
        service._set_in_cache("exp_key", "exp_val")
        import time
        time.sleep(0.01)
        self.assertIsNone(service._get_from_cache("exp_key"))

    def test_edge_cases_and_coverage(self):
        # 1. Fallback when coll.limit() raises
        class _FailingLimitColl:
            def limit(self, n):
                raise RuntimeError("no limit supported")
            def stream(self):
                return iter([_FakeDoc("d1", {"val": 1})])

        class _DbWithFailingLimit:
            def collection(self, name):
                return _FailingLimitColl()

        svc = AgentEfficiencyService(db=_DbWithFailingLimit())
        docs = svc._fetch_collection_docs("any")
        self.assertEqual(len(docs), 1)

        # 2. Entire collection fetching raises exception
        class _CrashingDb:
            def collection(self, name):
                raise RuntimeError("db down")

        svc_crash = AgentEfficiencyService(db=_CrashingDb())
        docs_crash = svc_crash._fetch_collection_docs("any")
        self.assertEqual(docs_crash, [])

        # 3. Admitted loss and degraded status
        db_degraded = {
            "adaptive_action_log": [
                {
                    "symbol": "NVDA",
                    "action_type": "entry_admitted",
                    "outcome": {"resolved": True, "final_pnl": -50.0},
                    "final_pnl": -50.0,
                    "created_at": "2026-11-20T10:00:00Z"
                }
            ],
            "applied_changes": [
                {"circuit_breaker_trip": True, "symbol": "NVDA", "param": "p1"},
                {"circuit_breaker_trip": True, "symbol": "NVDA", "param": "p2"},
                {"circuit_breaker_trip": True, "symbol": "NVDA", "param": "p3"},
            ],
            "execution_metrics": [
                {"cascade_phase_adaptive_ns": 600_000_000}
            ],
            "bot_overview": [
                {"symbol": "NVDA", "regime_status": "BULL", "strategy_intent": "DEFENSIVE"}  # mismatch -> degraded
            ]
        }
        svc_deg = AgentEfficiencyService(db=_FakeDb(db_degraded))
        sum_deg = svc_deg.get_summary()
        self.assertEqual(sum_deg["fleet_health"], "DEGRADED")
        self.assertEqual(sum_deg["agent_scores"]["AdaptiveFeedbackEngine"]["status"], "DEGRADED")

        # 4. Cache hit branches for get_bot_efficiency, get_history, get_alerts
        bot_res1 = svc_deg.get_bot_efficiency("NVDA")
        bot_res2 = svc_deg.get_bot_efficiency("NVDA")
        self.assertEqual(bot_res1["timestamp"], bot_res2["timestamp"])

        hist_res1 = svc_deg.get_history("AdaptivePnLAgent", 3)
        hist_res2 = svc_deg.get_history("AdaptivePnLAgent", 3)
        self.assertEqual(hist_res1["agent"], hist_res2["agent"])

        alerts1 = svc_deg.get_alerts()
        alerts2 = svc_deg.get_alerts()
        self.assertEqual(len(alerts1["alerts"]), len(alerts2["alerts"]))

        # 5. Baseline value = 0 in param drift
        db_zero_base = {
            "applied_changes": [
                {"symbol": "NVDA", "parameter": "break_even_lock_r_multiple", "baseline_value": 0.0, "new_value": 1.0}
            ]
        }
        svc_zero = AgentEfficiencyService(db=_FakeDb(db_zero_base))
        bot_zero = svc_zero.get_bot_efficiency("NVDA")
        self.assertEqual(bot_zero["parameter_states"]["break_even_lock_r_multiple"]["drift_pct"], 0.0)

    def test_auditor_pass_rate_uses_registered_check_count(self):
        """TradeLogAuditor pass rate must use the 25-check registry denominator.

        Regression: the denominator was hardcoded /14.0 from when the auditor
        registry had 14 checks (registry v1.1.0 now registers 27 enabled,
        tools#225 added the last two), overstating
        degradation for any given critical/high finding count.
        """
        from services.agent_efficiency_service import REGISTERED_AUDITOR_CHECKS

        self.assertEqual(REGISTERED_AUDITOR_CHECKS, 27)
        db_data = {
            "audit_findings": [
                {"finding_id": f"f{i}", "severity": "HIGH"} for i in range(5)
            ],
        }
        service = AgentEfficiencyService(db=_FakeDb(db_data))
        auditor = service.get_summary()["agent_scores"]["TradeLogAuditor"]
        self.assertEqual(auditor["headline_metric_name"], "27-Check Pass Rate")
        self.assertEqual(auditor["metrics"]["registered_checks"], 27)
        self.assertEqual(auditor["metrics"]["critical_findings"], 5)
        # 1 - 5/27 = 0.81 (the old /14 denominator would give 0.64)
        self.assertEqual(auditor["metrics"]["pass_rate"], 0.81)
        self.assertEqual(auditor["status"], "DEGRADED")

    def test_active_symbols_cover_enabled_fleet(self):
        """ACTIVE_SYMBOLS must cover every enabled bot in the canonical registry.

        Regression (Dec 2026): INSW (client_id 9) was enabled in
        tradingbot-config/bots.json but missing here, so the agent-efficiency
        bot dropdown (fed by summary.active_bots) never offered it.
        """
        from services.agent_efficiency_service import ACTIVE_SYMBOLS, active_symbols

        self.assertIn("INSW", ACTIVE_SYMBOLS)
        self.assertEqual(len(ACTIVE_SYMBOLS), len(set(ACTIVE_SYMBOLS)))
        self.assertEqual(len(active_symbols()), len(set(active_symbols())))

        import json
        from pathlib import Path

        # Canonical registry post-#594 Phase 2: tradingbot-bots/config/bots.json
        # (sibling tradingbot-config kept as legacy fallback for old checkouts).
        registry = (
            Path(__file__).resolve().parents[2]
            / "tradingbot-bots" / "config" / "bots.json"
        )
        if not registry.exists():
            registry = (
                Path(__file__).resolve().parents[2]
                / "tradingbot-config" / "bots.json"
            )
        if not registry.exists():
            # Build-injected bundled copy (CI overlay / Cloud Run image):
            # config/ is no longer committed in this repo — canonical
            # config lives in tradingbot-bots/config.
            registry = Path(__file__).resolve().parents[1] / "config" / "bots.json"
        if not registry.exists():
            self.skipTest("canonical bots registry not present")
        bots = json.loads(registry.read_text(encoding="utf-8"))["bots"]
        enabled = {b["symbol"] for b in bots if b.get("enabled")}
        # Derived list (manifest union) must cover the enabled fleet even
        # when a symbol is not yet in the legacy ACTIVE_SYMBOLS fallback.
        self.assertLessEqual(enabled, set(active_symbols()))

    def test_registered_auditor_checks_matches_sibling_registry(self):
        """Pin REGISTERED_AUDITOR_CHECKS to the tools registry when present.

        Skips cleanly when the sibling tradingbot-tools checkout is absent
        (e.g. dashboard-only CI), so this never breaks isolated checkouts.
        """
        import json
        from pathlib import Path

        from services.agent_efficiency_service import REGISTERED_AUDITOR_CHECKS

        sibling = (
            Path(__file__).resolve().parents[2]
            / "tradingbot-tools" / "auditor" / "check_registry.json"
        )
        if not sibling.exists():
            self.skipTest("sibling tradingbot-tools registry not present")
        registry = json.loads(sibling.read_text(encoding="utf-8"))
        checks = registry["checks"]
        enabled = sum(1 for c in checks.values() if c.get("enabled", True)) if isinstance(checks, dict) else len(checks)
        self.assertEqual(REGISTERED_AUDITOR_CHECKS, enabled)

    def test_cache_lru_eviction(self):
        """Verifies LRU capacity clamping and expired entry eviction."""
        svc = AgentEfficiencyService(db=_FakeDb(), cache_ttl=1.0, max_cache_entries=16)
        # Verify min clamp
        self.assertEqual(svc.max_cache_entries, 16)

        # Manually set max_cache_entries to 3 to test eviction mechanics
        svc.max_cache_entries = 3

        svc._set_in_cache("k1", "v1")
        svc._set_in_cache("k2", "v2")
        svc._set_in_cache("k3", "v3")
        self.assertEqual(len(svc._cache), 3)

        # Adding k4 should evict oldest (k1)
        svc._set_in_cache("k4", "v4")
        self.assertEqual(len(svc._cache), 3)
        self.assertIsNone(svc._get_from_cache("k1"))
        self.assertEqual(svc._get_from_cache("k4"), "v4")

        # Manually expire k2 and verify expired eviction
        svc._cache["k2"] = (datetime.now(timezone.utc) - timedelta(seconds=10), "v2")
        svc._set_in_cache("k5", "v5")
        self.assertEqual(len(svc._cache), 3)
        self.assertNotIn("k2", svc._cache)
        self.assertEqual(svc._get_from_cache("k5"), "v5")

    def test_generate_daily_rollup_and_persist(self):
        """Verifies rollup generation, calculation, and persistence."""
        fake_db = _FakeDb()
        svc = AgentEfficiencyService(db=fake_db)
        rollup = svc.generate_daily_rollup("2026-11-21")

        self.assertEqual(rollup["date"], "2026-11-21")
        self.assertEqual(rollup["fleet_health"], "HEALTHY")
        self.assertIn("rolling_score", rollup)
        self.assertIn("p99_latency_ms", rollup)
        self.assertIn("agent_scores", rollup)

        # Check stored in fake db
        stored = fake_db.storage.get("agent_efficiency_rollups", {}).get("2026-11-21")
        self.assertIsNotNone(stored)
        self.assertEqual(stored["date"], "2026-11-21")

        # Test failure resilience when set() throws
        failing_db = MagicMock()
        failing_db.collection.return_value.document.return_value.set.side_effect = RuntimeError("Storage write failure")
        svc_fail = AgentEfficiencyService(db=failing_db)
        # Should not raise exception
        rollup_fail = svc_fail.generate_daily_rollup("2026-11-21")
        self.assertEqual(rollup_fail["date"], "2026-11-21")

    def test_history_with_preaggregated_rollups(self):
        """Verifies get_history utilizes pre-aggregated daily rollup documents."""
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")

        db_data = {
            "agent_efficiency_rollups": [
                {
                    "date": yesterday,
                    "rolling_score": 0.75,
                    "net_giveback_saved": 250.0,
                    "p99_latency_ms": 115.5,
                    "actions_count": 8,
                }
            ],
            "adaptive_action_log": [],  # no raw actions for yesterday
            "execution_metrics": [],
        }

        fake_db = _FakeDb(db_data)
        svc = AgentEfficiencyService(db=fake_db)
        hist = svc.get_history(agent="all", window_days=3)

        day_entry = next((s for s in hist["series"] if s["date"] == yesterday), None)
        self.assertIsNotNone(day_entry)
        self.assertEqual(day_entry["rolling_score"], 0.75)
        self.assertEqual(day_entry["giveback_saved"], 250.0)
        self.assertEqual(day_entry["p99_latency_ms"], 115.5)
        self.assertEqual(day_entry["actions_count"], 8)

    def test_fetch_collection_docs_native_and_fallback_sorting(self):
        """Verifies native order_by and fallback sorting mechanics."""
        raw_docs = [
            {"timestamp": "2026-11-20T10:00:00Z", "val": 10},
            {"timestamp": "2026-11-20T12:00:00Z", "val": 20},
            {"timestamp": "2026-11-20T08:00:00Z", "val": 5},
        ]

        # 1. Native order_by path
        db_native = _FakeDb({"test_coll": raw_docs}, fail_order_by=False)
        svc_native = AgentEfficiencyService(db=db_native)
        res_native = svc_native._fetch_collection_docs("test_coll", limit=2, order_by_field="timestamp")
        self.assertEqual(len(res_native), 2)
        self.assertEqual(res_native[0]["val"], 20)
        self.assertEqual(res_native[1]["val"], 10)

        # 2. Fallback in-memory sort path when order_by raises exception
        db_fallback = _FakeDb({"test_coll": raw_docs}, fail_order_by=True)
        svc_fallback = AgentEfficiencyService(db=db_fallback)
        res_fallback = svc_fallback._fetch_collection_docs("test_coll", limit=2, order_by_field="timestamp")
        self.assertEqual(len(res_fallback), 2)
        self.assertEqual(res_fallback[0]["val"], 20)
        self.assertEqual(res_fallback[1]["val"], 10)

    def test_entry_agent_reads_opportunity_candidates_and_archived_decisions(self):
        """Current candidate thresholds are surfaced; archived decisions remain readable."""
        db_data = {
            "entry_decisions": [
                {
                    "symbol": "NVDA",
                    "result": "ALLOWED",
                    "filter_name": "MultiTimeframeFilter",
                    "reason": "MTF confirmed - 75% bullish bars",
                    "timestamp": "2026-12-01T15:00:00Z",
                },
                {
                    "symbol": "IWM",
                    "result": "ALLOWED",
                    "filter_name": "MultiTimeframeFilter",
                    "reason": "MTF confirmed",
                    "timestamp": "2026-12-01T15:30:00Z",
                },
                {
                    "symbol": "NVDA",
                    "result": "BLOCKED",
                    "filter_name": "MultiTimeframeFilter",
                    "reason": "MTF failed - 25% bullish bars (need 60%)",
                    "timestamp": "2026-12-01T16:00:00Z",
                },
                {
                    "symbol": "CAT",
                    "result": "BLOCKED",
                    "filter_name": "MultiTimeframeFilter",
                    "reason": "Insufficient 15-min data (have 2, need 4)",
                    "timestamp": "2026-12-01T16:05:00Z",
                },
                {
                    "symbol": "MSFT",
                    "result": "BLOCKED",
                    "filter_name": "MultiTimeframeFilter",
                    "reason": "PORTFOLIO_CLUSTER_EXPOSURE_EXCEEDED",
                    "timestamp": "2026-12-01T16:10:00Z",
                },
                {
                    "symbol": "QQQ",
                    "result": "BLOCKED",
                    "filter_name": "MultiTimeframeFilter",
                    "reason": "MTF failed - net displacement below minimum",
                    "timestamp": "2026-12-01T16:15:00Z",
                },
                {
                    "symbol": "AFRM",
                    "result": "BLOCKED",
                    "filter_name": "MinEdgeFilter",
                    "reason": "Spread exceeds edge",
                    "timestamp": "2026-12-01T16:20:00Z",
                },
            ],
            "execution_metrics": [
                {
                    "symbol": "NVDA",
                    "timestamp": "2026-12-01T16:00:00Z",
                    "snapshot": {"counters": {"entry_blocked_mtf_blocked": 3, "entry_blocked_other": 0}},
                },
                {"symbol": "IWM", "timestamp": "2026-12-01T16:05:00Z", "snapshot": "not-a-dict"},
            ],
            "opportunity_candidates": [
                {
                    "symbol": "NVDA",
                    "generated_at": "2026-12-01T15:00:00Z",
                    "confidence": 0.8,
                    "features": {
                        "entry_quality_band": "relaxed",
                        "entry_quality_reason": "confirmed breakout",
                        "entry_quality_min_confidence": 0.0,
                        "entry_quality_rvol_floor": 0.4,
                        "entry_quality_adx_soft_floor": 12.0,
                        "entry_quality_breakout_atr_mult": 0.2,
                    },
                },
                {
                    "symbol": "IWM",
                    "generated_at": "2026-12-01T15:30:00Z",
                    "confidence": 0.6,
                    "features": {
                        "entry_quality_band": "strict",
                        "entry_quality_reason": "high macro volatility",
                        "entry_quality_min_confidence": 0.7,
                        "entry_quality_rvol_floor": 0.8,
                        "entry_quality_adx_soft_floor": 20.0,
                        "entry_quality_breakout_atr_mult": 0.4,
                    },
                },
            ],
            "trades": [
                # Matching engine win
                {
                    "symbol": "NVDA",
                    "entrySource": "engine",
                    "profitLoss": 140.0,
                    "entryTime": "2026-12-01T15:05:00Z",
                },
                # Matching engine loss (fallback pnl key)
                {
                    "symbol": "IWM",
                    "entrySource": "engine",
                    "pnl": -60.0,
                    "entryTime": "2026-12-01T15:35:00Z",
                },
                # Excluded manual dashboard trade
                {
                    "symbol": "NVDA",
                    "entrySource": "manual_dashboard",
                    "profitLoss": -500.0,
                    "entryTime": "2026-12-01T15:40:00Z",
                },
                # Excluded pre-window trade
                {
                    "symbol": "NVDA",
                    "entrySource": "engine",
                    "profitLoss": 999.0,
                    "entryTime": "2026-11-20T10:00:00Z",
                },
                # Excluded symbol with no ALLOWED decision
                {
                    "symbol": "TSLA",
                    "entrySource": "engine",
                    "profitLoss": 200.0,
                    "entryTime": "2026-12-01T15:45:00Z",
                },
                # Excluded non-numeric profitLoss
                {
                    "symbol": "NVDA",
                    "entrySource": "engine",
                    "profitLoss": True,
                    "entryTime": "2026-12-01T15:50:00Z",
                },
                # Excluded NaN profitLoss
                {
                    "symbol": "NVDA",
                    "entrySource": "engine",
                    "profitLoss": float("nan"),
                    "entryTime": "2026-12-01T15:52:00Z",
                },
                # Excluded manual closure
                {
                    "symbol": "NVDA",
                    "entrySource": "engine",
                    "reason": "manual_close",
                    "profitLoss": -300.0,
                    "entryTime": "2026-12-01T15:55:00Z",
                },
            ],
        }

        svc = AgentEfficiencyService(db=_FakeDb(db_data))
        summary = svc.get_summary()
        entry = summary["agent_scores"]["AdaptiveEntryAgent"]

        self.assertEqual(entry["status"], "HEALTHY")
        self.assertEqual(entry["headline_metric_name"], "Opportunity Candidates")
        self.assertEqual(entry["headline_metric_value"], "2")
        self.assertEqual(entry["metrics"]["opportunity_candidate_count"], 2)
        self.assertEqual(entry["metrics"]["opportunity_quality_bands"], {"relaxed": 1, "strict": 1})
        self.assertEqual(entry["metrics"]["mean_opportunity_confidence"], 0.7)
        self.assertEqual(
            entry["metrics"]["latest_quality_thresholds"],
            {
                "min_confidence": 0.7,
                "rvol_floor": 0.8,
                "adx_soft_floor": 20.0,
                "breakout_atr_mult": 0.4,
            },
        )
        self.assertEqual(entry["metrics"]["total_signals_evaluated"], 7)
        self.assertEqual(entry["metrics"]["rejected_candidates"], 5)
        self.assertEqual(entry["metrics"]["admitted_candidates"], 2)
        self.assertEqual(entry["metrics"]["selectivity_ratio"], round(5 / 7, 3))
        self.assertEqual(entry["metrics"]["admitted_win_rate"], 0.5)
        blocks = entry["metrics"]["pre_queue_blocks"]
        self.assertEqual(blocks["legacy_mtf_blocked"], 1)
        self.assertEqual(blocks["insufficient_15min_data"], 1)
        self.assertEqual(blocks["portfolio_budget"], 1)
        self.assertEqual(blocks["net_displacement"], 1)
        self.assertEqual(blocks["legacy_min_edge_gate"], 1)
        self.assertEqual(blocks["legacy_entry_blocked_mtf"], 3)

    def test_entry_agent_inline_outcomes_degraded_and_exec_fallback(self):
        """Verifies DEGRADED status on low inline admitted win rate and execution_metrics fallback."""
        # 1. Inline outcomes with < 35% win rate across >= 5 resolved allowed decisions -> DEGRADED
        decisions_degraded = [
            {"symbol": "NVDA", "result": "ALLOWED", "outcome": {"final_pnl": 25.0}, "timestamp": "2026-12-01T14:00:00Z"},
            {"symbol": "NVDA", "result": "ALLOWED", "outcome": {"final_pnl": -40.0}, "timestamp": "2026-12-01T14:10:00Z"},
            {"symbol": "NVDA", "result": "ALLOWED", "outcome": {"final_pnl": -50.0}, "timestamp": "2026-12-01T14:20:00Z"},
            {"symbol": "NVDA", "result": "ALLOWED", "outcome": {"final_pnl": -60.0}, "timestamp": "2026-12-01T14:30:00Z"},
            {"symbol": "NVDA", "result": "ALLOWED", "outcome": {"final_pnl": -70.0}, "timestamp": "2026-12-01T14:40:00Z"},
        ]
        svc_deg = AgentEfficiencyService(db=_FakeDb({"entry_decisions": decisions_degraded}))
        entry_deg = svc_deg.get_summary()["agent_scores"]["AdaptiveEntryAgent"]
        self.assertEqual(entry_deg["status"], "DEGRADED")
        self.assertEqual(entry_deg["metrics"]["admitted_win_rate"], 0.2)

        # 2. Fallback to execution_metrics + trades when entry_decisions and legacy actions are absent
        svc_fb = AgentEfficiencyService(db=_FakeDb({
            "execution_metrics": [
                {"counters": {"entry_blocked_mtf_blocked": 4, "entry_blocked_tick_confirm": 2}},
            ],
            "trades": [
                {"symbol": "NVDA", "entrySource": "engine", "profitLoss": 100.0},
                {"symbol": "IWM", "entrySource": "engine", "profitLoss": -30.0},
            ],
        }))
        entry_fb = svc_fb.get_summary()["agent_scores"]["AdaptiveEntryAgent"]
        self.assertEqual(entry_fb["metrics"]["total_signals_evaluated"], 8)
        self.assertEqual(entry_fb["metrics"]["rejected_candidates"], 6)
        self.assertEqual(entry_fb["metrics"]["admitted_candidates"], 2)
        self.assertEqual(entry_fb["metrics"]["selectivity_ratio"], 0.75)
        self.assertEqual(entry_fb["metrics"]["admitted_win_rate"], 0.5)

        # 3. Low win rate (< 35%) with positive net PnL stays HEALTHY (asymmetric R winners) + non-dict outcome
        decisions_asymmetric = [
            {"symbol": "NVDA", "result": "ALLOWED", "outcome": {"final_pnl": 400.0}, "timestamp": "2026-12-01T14:00:00Z"},
            {"symbol": "NVDA", "result": "ALLOWED", "outcome": {"final_pnl": -25.0}, "timestamp": "2026-12-01T14:10:00Z"},
            {"symbol": "NVDA", "result": "ALLOWED", "outcome": {"final_pnl": -25.0}, "timestamp": "2026-12-01T14:20:00Z"},
            {"symbol": "NVDA", "result": "ALLOWED", "outcome": {"final_pnl": -25.0}, "timestamp": "2026-12-01T14:30:00Z"},
            {"symbol": "NVDA", "result": "ALLOWED", "outcome": {"final_pnl": -25.0}, "timestamp": "2026-12-01T14:40:00Z"},
            {"symbol": "NVDA", "result": "ALLOWED", "outcome": "malformed", "timestamp": "2026-12-01T14:50:00Z"},
        ]
        svc_asym = AgentEfficiencyService(db=_FakeDb({"entry_decisions": decisions_asymmetric}))
        summary_asym = svc_asym.get_summary()
        self.assertEqual(summary_asym["agent_scores"]["AdaptiveEntryAgent"]["status"], "HEALTHY")
        self.assertEqual(summary_asym["agent_scores"]["AdaptiveEntryAgent"]["metrics"]["admitted_win_rate"], 0.2)
        self.assertEqual(summary_asym["fleet_health"], "HEALTHY")


if __name__ == "__main__":
    unittest.main()

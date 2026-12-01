"""Structured operator feedback contract tests for AgentEfficiencyService (bots#582 Item 7)."""

from services.agent_efficiency_service import AgentEfficiencyService
from tests.test_agent_efficiency_schema_contract_582 import _RecordingDb


def test_summary_and_bot_efficiency_expose_structured_operator_feedback():
    db = _RecordingDb({
        "adaptive_action_log": [],
        "execution_metrics": [],
        "applied_changes": [
            {
                "doc_id": "adaptive_nvda_new",
                "symbol": "NVDA",
                "engine": "adaptive",
                "field": "adaptive_pnl.effective_thresholds.scale_out_target_r.BULL|EXCELLENT",
                "old_value": 1.5,
                "new_value": 1.35,
                "status": "applied",
                "decision": "lowered",
                "applied_at": "2026-12-01T10:15:00+00:00",
                "evidence": {
                    "operator_feedback": {
                        "schema_version": "1.0",
                        "symbol": "NVDA",
                        "action": "scale_out",
                        "threshold_attr": "scale_out_target_r",
                        "regime": "BULL",
                        "bucket": "EXCELLENT",
                        "fork_key": "BULL|EXCELLENT",
                        "before": 1.5,
                        "after": 1.35,
                        "delta": -0.15,
                        "direction": "lowered",
                        "score": 0.85,
                        "n": 7,
                        "cf_coverage": 1.0,
                        "cf_confidence_avg": 0.92,
                        "top_contributing_outcomes": [
                            {"doc_id": "NVDA_scale_out_11", "verdict": "helped", "counterfactual_r": 0.7}
                        ],
                        "verdict": "helped",
                        "why": {"code": "counterfactual_helped", "attribution_basis": "counterfactual"},
                        "rollback_state": {
                            "status": "pending_verification",
                            "baseline_pf": 1.6,
                            "floor_pf": 1.44,
                            "measured_pf": None,
                            "pending": True,
                            "reverted": False,
                        },
                        "expected_effect": {
                            "parameter_change": "tighter_trigger",
                            "intent": "press_helping_edge",
                        },
                        "summary_text": "scale_out_target_r[BULL|EXCELLENT]: 1.5 -> 1.35",
                    }
                },
            },
            {
                "doc_id": "decoder_ignored",
                "symbol": "NVDA",
                "engine": "decoder",
                "field": "entry.rsi_threshold",
                "old_value": 30,
                "new_value": 32,
                "status": "applied",
                "applied_at": "2026-12-01T10:20:00+00:00",
            },
        ],
    })
    svc = AgentEfficiencyService(db=db)

    summary = svc.get_summary()
    fb_list = summary["operator_feedback"]
    assert len(fb_list) == 1
    item = fb_list[0]
    assert item["doc_id"] == "adaptive_nvda_new"
    assert item["action"] == "scale_out"
    assert item["regime"] == "BULL"
    assert item["bucket"] == "EXCELLENT"
    assert item["before"] == 1.5
    assert item["after"] == 1.35
    assert item["score"] == 0.85
    assert item["n"] == 7
    assert item["cf_coverage"] == 1.0
    assert item["cf_confidence_avg"] == 0.92
    assert item["top_contributing_outcomes"][0]["doc_id"] == "NVDA_scale_out_11"
    assert item["why"]["code"] == "counterfactual_helped"
    assert item["rollback_state"]["status"] == "pending_verification"
    assert item["expected_effect"]["intent"] == "press_helping_edge"

    ae_metrics = summary["agent_scores"]["AdaptiveFeedbackEngine"]["metrics"]
    assert ae_metrics["operator_feedback_count"] == 1
    assert ae_metrics["latest_operator_feedback"]["doc_id"] == "adaptive_nvda_new"

    bot = svc.get_bot_efficiency("NVDA")
    assert len(bot["operator_feedback"]) == 1
    assert bot["operator_feedback"][0]["fork_key"] == "BULL|EXCELLENT"


def test_legacy_adaptive_changes_and_rollback_normalize_into_operator_feedback():
    db = _RecordingDb({
        "adaptive_action_log": [],
        "execution_metrics": [],
        "applied_changes": [
            {
                "doc_id": "adaptive_aapl_revert",
                "symbol": "AAPL",
                "engine": "adaptive",
                "field": "adaptive_pnl.effective_thresholds.pyramid_trigger_r_multiple.BEAR|GOOD",
                "old_value": 1.1,
                "new_value": 1.2,
                "status": "reverted",
                "decision": "rollback",
                "reason": "adaptive PF pull-back: windowed PF regressed below floor",
                "applied_at": "2026-12-01T11:00:00+00:00",
                "evidence": {
                    "regime": "BEAR|GOOD",
                    "measured_pf": 1.02,
                    "floor_pf": 1.26,
                    "baseline_pf": 1.4,
                    "n": 6,
                },
            }
        ],
    })
    svc = AgentEfficiencyService(db=db)

    bot = svc.get_bot_efficiency("AAPL")
    assert len(bot["operator_feedback"]) == 1
    fb = bot["operator_feedback"][0]
    assert fb["schema_version"] == "1.0"
    assert fb["threshold_attr"] == "pyramid_trigger_r_multiple"
    assert fb["bucket"] == "GOOD"
    assert fb["before"] == 1.1
    assert fb["after"] == 1.2
    assert fb["n"] == 6
    assert fb["rollback_state"]["status"] == "reverted"
    assert fb["rollback_state"]["reverted"] is True
    assert fb["rollback_state"]["pending"] is False
    assert fb["rollback_state"]["measured_pf"] == 1.02
    assert fb["rollback_state"]["floor_pf"] == 1.26
    assert fb["rollback_state"]["baseline_pf"] == 1.4

"""Governance alerts & health visibility tests for AgentEfficiencyService (bots#582 Item 9)."""

from services.agent_efficiency_service import AgentEfficiencyService
from tests.test_agent_efficiency_schema_contract_582 import _RecordingDb


def test_governance_alerts_for_unresolved_rate_cf_drop_and_blocked_writes():
    # 10 resolved actions historically with CF in earlier 5 and NO CF in latest 5,
    # plus 4 additional unresolved actions (total 14 -> unresolved_rate = 4/14 = 28.6%).
    actions = []
    for i in range(5):
        actions.append({
            "doc_id": f"prior_cf_{i}",
            "symbol": "NVDA",
            "action_type": "scale_out",
            "created_at": f"2026-12-01T08:0{i}:00+00:00",
            "outcome": {
                "resolved": True,
                "final_pnl": 100.0,
                "counterfactual_r": 0.4,
                "cf_confidence": 1.0,
            },
        })
    for i in range(5):
        actions.append({
            "doc_id": f"recent_nocf_{i}",
            "symbol": "NVDA",
            "action_type": "scale_out",
            "created_at": f"2026-12-01T09:0{i}:00+00:00",
            "outcome": {"resolved": True, "final_pnl": 80.0},
        })
    for i in range(4):
        actions.append({
            "doc_id": f"unresolved_{i}",
            "symbol": "NVDA",
            "action_type": "break_even_lock",
            "created_at": f"2026-12-01T10:0{i}:00+00:00",
            "outcome": {"resolved": False, "final_pnl": None},
        })

    db = _RecordingDb({
        "adaptive_action_log": actions,
        "applied_changes": [
            {
                "doc_id": "chg_shadow_1",
                "symbol": "NVDA",
                "engine": "adaptive",
                "field": "adaptive_pnl.scale_out_target_r",
                "old_value": 1.5,
                "new_value": 1.4,
                "status": "recommended",
                "decision": "lowered",
                "applied_at": "2026-12-01T10:10:00+00:00",
                "evidence": {"shadow_mode": True},
            },
            {
                "doc_id": "chg_blocked_1",
                "symbol": "NVDA",
                "engine": "adaptive",
                "field": "adaptive_pnl.scale_out_target_r",
                "old_value": 1.5,
                "new_value": 1.4,
                "status": "blocked",
                "decision": "gate_rejected",
                "reason": "cf_coverage_below_write_gate(0.00 < 0.60)",
                "applied_at": "2026-12-01T10:15:00+00:00",
            },
        ],
        "execution_metrics": [],
    })

    svc = AgentEfficiencyService(db=db)
    summary = svc.get_summary()
    ae_card = summary["agent_scores"]["AdaptiveFeedbackEngine"]
    assert ae_card["status"] == "DEGRADED"
    gov = ae_card["metrics"]["governance"]
    assert gov["unresolved_rate_alert"] is True
    assert gov["cf_coverage_drop_alert"] is True
    assert gov["cf_coverage_drop"] == 1.0
    assert gov["recommended_only_count"] == 1
    assert gov["blocked_writes_count"] == 1
    assert gov["healthy"] is False

    bot = svc.get_bot_efficiency("NVDA")
    assert bot["status"] == "DEGRADED"
    assert bot["governance"]["unresolved_rate_alert"] is True
    assert bot["governance"]["cf_coverage_drop_alert"] is True

    alerts = svc.get_alerts()["alerts"]
    metrics = {a["metric"] for a in alerts}
    assert "unresolved_action_rate" in metrics
    assert "cf_coverage_drop" in metrics
    assert "governance_write_blocked" in metrics

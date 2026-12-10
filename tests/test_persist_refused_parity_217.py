"""dashboard#217 (bots#688): persist_refused blocked writes must not present
as pending PF verification in operator feedback, and must count as blocked
writes in the governance summary."""

from services.agent_efficiency_service import AgentEfficiencyService


def _blocked_change(decision="persist_refused"):
    return {
        "doc_id": "adaptive_nvda_blocked",
        "symbol": "NVDA",
        "engine": "adaptive",
        "field": "adaptive_pnl.scale_out_target_r",
        "old_value": 1.5,
        "new_value": 1.35,
        "status": "blocked",
        "decision": decision,
        "applied_at": "2026-12-01T10:15:00+00:00",
        "evidence": {
            "operator_feedback": {
                "schema_version": "1.0",
                "symbol": "NVDA",
                "action": "scale_out",
                "threshold_attr": "scale_out_target_r",
                "regime": "BULL",
                "bucket": None,
                "fork_key": None,
                "before": 1.5,
                "after": 1.35,
                "delta": -0.15,
                "direction": "lowered",
                "score": 0.85,
                "n": 7,
                "rollback_state": {
                    "status": "pending_verification",
                    "baseline_pf": 1.6,
                    "floor_pf": 1.44,
                    "measured_pf": None,
                    "pending": True,
                    "reverted": False,
                },
                "summary_text": "scale_out_target_r: 1.5 -> 1.35",
            }
        },
    }


def test_persist_refused_is_blocked_not_pending_verification():
    fb = AgentEfficiencyService._extract_operator_feedback(_blocked_change())
    assert fb is not None
    assert fb["decision"] == "persist_refused"
    assert fb["rollback_state"]["status"] == "blocked"
    assert fb["rollback_state"]["pending"] is False
    assert fb["rollback_state"]["reverted"] is False


def test_revert_persist_unpersisted_is_blocked_not_pending():
    fb = AgentEfficiencyService._extract_operator_feedback(
        _blocked_change(decision="revert_persist_unpersisted")
    )
    assert fb["rollback_state"]["status"] == "blocked"
    assert fb["rollback_state"]["pending"] is False

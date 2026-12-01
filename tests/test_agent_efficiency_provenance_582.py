"""CF provenance and auditability tests for AgentEfficiencyService (bots#582 Item 8)."""

from services.agent_efficiency_service import AgentEfficiencyService
from tests.test_agent_efficiency_schema_contract_582 import _RecordingDb


def test_dashboard_scorecards_surface_cf_and_audit_provenance():
    db = _RecordingDb({
        "adaptive_action_log": [
            {
                "doc_id": "NVDA_scale_out_1",
                "symbol": "NVDA",
                "action_type": "scale_out",
                "config_fingerprint": "fp_action_fallback",
                "created_at": "2026-12-01T09:00:00+00:00",
                "outcome": {
                    "resolved": True,
                    "final_pnl": 140.0,
                    "counterfactual_r": 0.6,
                    "cf_confidence": 1.0,
                    "cf_model_based": False,
                    "cf_coupled": False,
                    "cf_attribution_mode": "exact",
                    "reconciled": False,
                    "pnl_breakdown": {"stock_gross": 120.0, "option_pnl": 25.0, "expenses": 5.0, "net_pnl": 140.0},
                },
            },
            {
                "doc_id": "NVDA_peak_giveback_2",
                "symbol": "NVDA",
                "action_type": "peak_giveback_lock",
                "created_at": "2026-12-01T09:30:00+00:00",
                "outcome": {
                    "resolved": True,
                    "final_pnl": 80.0,
                    "counterfactual_r": 0.4,
                    "cf_confidence": 0.6,
                    "cf_model_based": True,
                    "cf_coupled": True,
                    "cf_attribution_mode": "model_based",
                    "reconciled": True,
                    "pnl_breakdown": {"stock_gross": 85.0, "expenses": 5.0, "net_pnl": 80.0},
                },
            },
            {
                "doc_id": "NVDA_time_decay_3",
                "symbol": "NVDA",
                "action_type": "time_decay_exit",
                "created_at": "2026-12-01T10:00:00+00:00",
                "outcome": {
                    "resolved": True,
                    "final_pnl": -50.0,
                    # Unattributed (no counterfactual_r)
                },
            },
        ],
        "applied_changes": [
            {
                "doc_id": "adaptive_nvda_change_1",
                "symbol": "NVDA",
                "engine": "adaptive",
                "field": "adaptive_pnl.scale_out_target_r",
                "old_value": 1.5,
                "new_value": 1.35,
                "status": "applied",
                "decision": "lowered",
                "config_fingerprint": "abc123fingerprint",
                "applied_at": "2026-12-01T10:05:00+00:00",
                "evidence": {
                    "config_fingerprint": "abc123fingerprint",
                    "outcome_doc_ids": ["NVDA_scale_out_1", "NVDA_peak_giveback_2"],
                    "seed_pool_provenance": {
                        "synthetic_seed_n": 1,
                        "live_n": 5,
                        "learning_pool": "semis",
                        "seeded_from_pool": {"pool": "semis", "value": 1.4},
                    },
                    "pnl_breakdown": {
                        "outcomes_with_breakdown": 2,
                        "total_outcomes": 3,
                        "net_pnl": 220.0,
                        "stock_gross": 205.0,
                        "option_pnl": 25.0,
                        "expenses": 10.0,
                    },
                },
            }
        ],
        "execution_metrics": [],
    })

    svc = AgentEfficiencyService(db=db)
    summary = svc.get_summary()

    ae_metrics = summary["agent_scores"]["AdaptiveFeedbackEngine"]["metrics"]
    cf_prov = ae_metrics["cf_provenance"]
    assert cf_prov["resolved_count"] == 3
    assert cf_prov["cf_count"] == 2
    assert cf_prov["cf_exact_count"] == 1
    assert cf_prov["cf_model_based_count"] == 1
    assert cf_prov["cf_coupled_count"] == 1
    assert cf_prov["unattributed_count"] == 1
    assert cf_prov["cf_confidence_avg"] == 0.8
    assert cf_prov["reconciled_count"] == 1
    assert cf_prov["actions_with_pnl_breakdown"] == 2
    assert ae_metrics["config_fingerprint"] == "abc123fingerprint"

    audit = ae_metrics["audit_provenance"]
    assert audit["config_fingerprint"] == "abc123fingerprint"
    assert audit["outcome_doc_ids"] == ["NVDA_scale_out_1", "NVDA_peak_giveback_2"]
    assert audit["seed_pool_provenance"]["learning_pool"] == "semis"
    assert audit["pnl_breakdown"]["option_pnl"] == 25.0

    assert summary["aggregate_alpha"]["cf_provenance"] == cf_prov

    bot = svc.get_bot_efficiency("NVDA")
    assert bot["cf_provenance"] == cf_prov
    assert bot["provenance"]["config_fingerprint"] == "abc123fingerprint"
    assert bot["provenance"]["outcome_doc_ids"] == ["NVDA_scale_out_1", "NVDA_peak_giveback_2"]

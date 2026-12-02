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


def test_governance_excludes_pre_582_legacy_orphans_and_open_positions():
    actions = []
    # 20 legacy pre-#582 timestamped unresolved docs (no dedup_key)
    for i in range(20):
        actions.append({
            "doc_id": f"AFRM_20261130_1500{i:02d}_gap_fade_shield_pos_afrm_{i:08x}",
            "symbol": "AFRM",
            "action_type": "gap_fade_shield",
            "created_at": f"2026-11-30T15:00:{i:02d}+00:00",
            "outcome": {"resolved": False, "final_pnl": None},
        })
    # 6 resolved post-#582 actions
    for i in range(6):
        actions.append({
            "doc_id": f"NVDA_scale_out_{1100 + i}",
            "dedup_key": f"NVDA_scale_out_{1100 + i}",
            "symbol": "NVDA",
            "action_type": "scale_out",
            "position_aliases": [str(1100 + i), "upward:1"],
            "created_at": f"2026-12-01T15:0{i}:00+00:00",
            "outcome": {
                "resolved": True,
                "final_pnl": 100.0,
                "counterfactual_r": 0.5,
                "cf_confidence": 1.0,
            },
        })
    # 2 unresolved actions on currently open NVDA bucket (upward:1 entered 19:35Z)
    actions.append({
        "doc_id": "NVDA_break_even_lock_12047_cost_basis",
        "dedup_key": "NVDA_break_even_lock_12047_cost_basis",
        "symbol": "NVDA",
        "action_type": "break_even_lock",
        "position_aliases": ["12047", "upward:1"],
        "created_at": "2026-12-01T20:09:00+00:00",
        "outcome": {"resolved": False, "final_pnl": None},
    })
    actions.append({
        "doc_id": "NVDA_scale_out_12047",
        "dedup_key": "NVDA_scale_out_12047",
        "symbol": "NVDA",
        "action_type": "scale_out",
        "position_aliases": ["12047", "upward:1"],
        "created_at": "2026-12-01T20:47:00+00:00",
        "outcome": {"resolved": False, "final_pnl": None},
    })
    # 1 genuinely unresolved post-#582 action on IWM (stale overview says open, but bot_status active_buckets=0)
    actions.append({
        "doc_id": "IWM_break_even_lock_12712_cost_basis",
        "dedup_key": "IWM_break_even_lock_12712_cost_basis",
        "symbol": "IWM",
        "action_type": "break_even_lock",
        "position_aliases": ["12712", "upward:2"],
        "created_at": "2026-12-01T18:03:00+00:00",
        "outcome": {"resolved": False, "final_pnl": None},
    })
    # 1 older unresolved action on NVDA's reused upward:1 slot from BEFORE current bucket entryTime -> still counted
    actions.append({
        "doc_id": "NVDA_scale_out_11892",
        "dedup_key": "NVDA_scale_out_11892",
        "symbol": "NVDA",
        "action_type": "scale_out",
        "position_aliases": ["11892", "upward:1"],
        "created_at": "2026-12-01T18:00:00+00:00",
        "outcome": {"resolved": False, "final_pnl": None},
    })

    db = _RecordingDb({
        "adaptive_action_log": actions,
        "applied_changes": [],
        "execution_metrics": [],
        "bot_status": [
            {"doc_id": "nvda", "symbol": "NVDA", "active_buckets": 1},
            {"doc_id": "iwm", "symbol": "IWM", "active_buckets": 0},
        ],
        "bot_overview": [
            {
                "doc_id": "current",
                "data": [
                    {
                        "symbol": "NVDA",
                        "bucket1": {
                            "group": "upward",
                            "bucket_id": 1,
                            "entryPrice": 157.25,
                            "entryTime": "2026-12-01T14:35:09-05:00",  # 19:35:09Z
                        },
                    },
                    {
                        "symbol": "IWM",
                        "bucket2": {
                            "group": "upward",
                            "bucket_id": 2,
                            "entryPrice": 275.97,
                            "entryTime": "2026-12-01T12:45:00-05:00",
                        },
                    },
                ],
            }
        ],
    })

    svc = AgentEfficiencyService(db=db)
    summary = svc.get_summary()
    ae_card = summary["agent_scores"]["AdaptiveFeedbackEngine"]
    gov = ae_card["metrics"]["governance"]

    assert gov["legacy_orphans_excluded"] == 20
    assert gov["open_position_actions_excluded"] == 2
    assert gov["total_actions"] == 8  # 6 resolved + 1 IWM + 1 pre-entry NVDA
    assert gov["resolved_actions"] == 6
    assert gov["unresolved_actions"] == 2
    assert gov["unresolved_action_rate"] == 0.25  # exactly at threshold (not > 0.25)
    assert gov["unresolved_rate_alert"] is False
    assert ae_card["status"] == "HEALTHY"
    assert not any(a["metric"] == "unresolved_action_rate" for a in svc.get_alerts()["alerts"])


def test_governance_helper_edge_cases():
    from datetime import datetime, timezone

    # _parse_iso_datetime variants: datetime (naive & aware), None/empty, invalid string
    naive = datetime(2026, 12, 1, 10, 0, 0)
    assert AgentEfficiencyService._parse_iso_datetime(naive) == naive.replace(tzinfo=timezone.utc)
    assert AgentEfficiencyService._parse_iso_datetime(None) is None
    assert AgentEfficiencyService._parse_iso_datetime("not-a-date") is None

    # Archived action flag
    assert AgentEfficiencyService._is_legacy_orphan_action({"outcome": {"archived": True}}) is True

    # _extract_open_position_buckets across dict-wrapped and flat overview docs + blank/empty buckets
    overview_docs = [
        {"data": {"bots": [{"symbol": "CAT", "bucket1": {"entryPrice": None}, "bucket2": {"group": "upward", "bucket_id": 2, "entryPrice": 500.0}}]}},
        {"data": {"symbol": "QQQ", "bucket1": {"group": "upward", "bucket_id": 1, "entryPrice": 600.0}}},
        {"data": {"MSFT": {"symbol": "MSFT", "bucket1": {"group": "downward", "bucket_id": 1, "entryPrice": 400.0}}}},
        {"data": [{"symbol": ""}, {"symbol": "IWM", "bucket1": {"group": "upward", "bucket_id": 1, "entryPrice": 270.0}}]},
    ]
    status_docs = [
        {"doc_id": "", "symbol": ""},
        {"symbol": "IWM", "active_buckets": 0},
    ]
    buckets = AgentEfficiencyService._extract_open_position_buckets(overview_docs, status_docs)
    assert set(buckets.keys()) == {"CAT", "QQQ", "MSFT"}

    # _is_open_position_action edge cases: no aliases, non-matching alias
    assert AgentEfficiencyService._is_open_position_action({"symbol": "CAT", "outcome": {"resolved": False}}, buckets) is False
    assert AgentEfficiencyService._is_open_position_action(
        {"symbol": "CAT", "position_aliases": ["upward:9"], "outcome": {"resolved": False}},
        buckets,
    ) is False



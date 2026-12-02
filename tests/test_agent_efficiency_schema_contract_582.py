"""Schema-contract tests for AgentEfficiencyService (bots#582 Item 3).

Verifies that the dashboard reads the actual Firestore schemas emitted by
``tradingbot-bots`` (``created_at``, ``applied_at``, ``field``, ``status``,
``decision``, ``evidence.*``, and ``outcome.counterfactual_r``) rather than
legacy/mismatched fields.
"""

from services.agent_efficiency_service import AgentEfficiencyService


class _OrderRecordingCollection:
    def __init__(self, rows):
        self._rows = list(rows)
        self.order_calls = []

    def order_by(self, field, direction=None):
        self.order_calls.append((field, direction))
        sorted_rows = sorted(
            self._rows,
            key=lambda r: str(r.get(field) or ""),
            reverse=True,
        )
        return _OrderRecordingCollection(sorted_rows)

    def limit(self, n):
        return _OrderRecordingCollection(self._rows[:n])

    def stream(self):
        out = []
        for idx, row in enumerate(self._rows):
            doc = type("Doc", (), {
                "id": row.get("doc_id", f"doc_{idx}"),
                "to_dict": lambda self, r=row: dict(r),
            })()
            out.append(doc)
        return iter(out)


class _RecordingDb:
    def __init__(self, collections):
        self.collections = {
            name: _OrderRecordingCollection(rows)
            for name, rows in collections.items()
        }

    def collection(self, name):
        return self.collections.setdefault(name, _OrderRecordingCollection([]))


def test_queries_use_created_at_and_applied_at_not_timestamp():
    db = _RecordingDb({
        "adaptive_action_log": [],
        "applied_changes": [],
        "execution_metrics": [],
    })
    svc = AgentEfficiencyService(db=db)
    svc.get_summary()
    svc.get_bot_efficiency("NVDA")
    svc.get_history()
    svc.get_alerts()

    action_orders = [f for f, _ in db.collections["adaptive_action_log"].order_calls]
    applied_orders = [f for f, _ in db.collections["applied_changes"].order_calls]
    assert action_orders and all(f == "created_at" for f in action_orders)
    assert applied_orders and all(f == "applied_at" for f in applied_orders)


def test_ledger_rollback_and_pf_evidence_parsed_into_summary_and_alerts():
    db = _RecordingDb({
        "applied_changes": [
            {
                "doc_id": "adaptive_abc_1",
                "symbol": "NVDA",
                "engine": "adaptive",
                "field": "adaptive_pnl.scale_out_target_r",
                "old_value": 1.35,
                "new_value": 1.5,
                "status": "reverted",
                "decision": "rollback",
                "applied_at": "2026-12-01T10:30:00+00:00",
                "evidence": {
                    "regime": "BULL",
                    "measured_pf": 1.05,
                    "floor_pf": 1.26,
                    "baseline_pf": 1.40,
                    "n": 8,
                },
            },
            {
                "doc_id": "adaptive_abc_0",
                "symbol": "NVDA",
                "engine": "adaptive",
                "field": "adaptive_pnl.scale_out_target_r",
                "old_value": 1.5,
                "new_value": 1.35,
                "status": "applied",
                "decision": "lowered",
                "applied_at": "2026-12-01T09:00:00+00:00",
                "evidence": {"pullback_baseline_pf": 1.40},
            },
        ],
    })
    svc = AgentEfficiencyService(db=db)
    summary = svc.get_summary()
    fb = summary["agent_scores"]["AdaptiveFeedbackEngine"]["metrics"]
    assert fb["applied_changes_count"] == 1
    assert fb["reverted_changes_count"] == 1
    assert fb["circuit_breaker_trips"] == 1

    alerts = svc.get_alerts()["alerts"]
    rb_alerts = [a for a in alerts if a["metric"] == "circuit_breaker_trip"]
    assert len(rb_alerts) == 1
    alert = rb_alerts[0]
    assert "scale_out_target_r" in alert["message"]
    assert "measured_pf=1.05" in alert["message"]
    assert "floor_pf=1.26" in alert["message"]
    assert "baseline_pf=1.40" in alert["message"]
    assert alert["threshold"] == 1.26
    assert abs(alert["value"] - (-0.35)) < 1e-6
    assert alert["timestamp"] == "2026-12-01T10:30:00+00:00"


def test_parameter_drift_reads_field_and_selects_newest_from_newest_first():
    db = _RecordingDb({
        "applied_changes": [
            {
                "symbol": "NVDA",
                "field": "adaptive_pnl.break_even_lock_r_multiple",
                "old_value": 1.0,
                "new_value": 1.1,
                "status": "applied",
                "applied_at": "2026-12-01T08:00:00+00:00",
            },
            {
                "symbol": "NVDA",
                "field": "adaptive_pnl.break_even_lock_r_multiple",
                "old_value": 1.1,
                "new_value": 1.25,
                "status": "applied",
                "applied_at": "2026-12-01T10:00:00+00:00",
            },
            {
                "symbol": "NVDA",
                "field": "adaptive_pnl.break_even_lock_r_multiple",
                "old_value": 1.25,
                "new_value": 1.9,
                "status": "pending",
                "applied_at": "2026-12-01T11:00:00+00:00",
            },
        ],
    })
    svc = AgentEfficiencyService(db=db)
    bot = svc.get_bot_efficiency("NVDA")
    be = bot["parameter_states"]["break_even_lock_r_multiple"]
    assert be["current_value"] == 1.25
    assert be["baseline_value"] == 1.0
    assert be["drift_pct"] == 25.0


def test_separates_raw_pnl_sign_rate_from_engine_effectiveness():
    # Trade lost money (-$100), yet counterfactual says break_even_lock HELPED (+0.8R, conf=1.0).
    actions = [
        {
            "symbol": "NVDA",
            "action_type": "break_even_lock",
            "created_at": "2026-12-01T10:00:00+00:00",
            "outcome": {
                "resolved": True,
                "final_pnl": -100.0,
                "realized_r": -0.5,
                "counterfactual_r": 0.8,
                "cf_confidence": 1.0,
            },
        },
        {
            "symbol": "NVDA",
            "action_type": "scale_out",
            "created_at": "2026-12-01T10:05:00+00:00",
            "outcome": {
                "resolved": True,
                "final_pnl": 200.0,
                "realized_r": 1.0,
                "counterfactual_r": -0.4,
                "cf_confidence": 0.5,
            },
        },
    ]
    svc = AgentEfficiencyService(db=_RecordingDb({"adaptive_action_log": actions}))
    summary = svc.get_summary()
    alpha = summary["aggregate_alpha"]
    fb = summary["agent_scores"]["AdaptiveFeedbackEngine"]["metrics"]

    # Raw P&L sign rate: 1 loss (-1) + 1 win (+1) => 0.0
    assert alpha["raw_pnl_sign_rate"] == 0.0
    assert fb["raw_pnl_sign_rate"] == 0.0
    # CF engine effectiveness: (+1 * 1.0 + -1 * 0.5) / 1.5 = +0.333
    assert alpha["engine_effectiveness"] == 0.333
    assert fb["engine_effectiveness"] == 0.333
    assert alpha["cf_coverage"] == 1.0

    # Without CF data, engine_effectiveness is None (not faked as raw P&L sign rate).
    no_cf_actions = [
        {
            "symbol": "NVDA",
            "action_type": "break_even_lock",
            "created_at": "2026-12-01T10:00:00+00:00",
            "outcome": {"resolved": True, "final_pnl": 150.0},
        }
    ]
    svc_no_cf = AgentEfficiencyService(db=_RecordingDb({"adaptive_action_log": no_cf_actions}))
    no_cf_summary = svc_no_cf.get_summary()
    assert no_cf_summary["aggregate_alpha"]["raw_pnl_sign_rate"] == 1.0
    assert no_cf_summary["aggregate_alpha"]["engine_effectiveness"] is None
    assert no_cf_summary["aggregate_alpha"]["cf_coverage"] == 0.0


def test_regime_fork_field_and_neutral_cf_and_non_dict_evidence():
    assert AgentEfficiencyService._extract_field_param(
        {"field": "adaptive_pnl.effective_thresholds.break_even_lock_r_multiple.BULL"}
    ) == ("break_even_lock_r_multiple", "BULL")
    assert AgentEfficiencyService._extract_field_param({"field": "time_decay_max_days"}) == ("time_decay_max_days", None)
    assert AgentEfficiencyService._extract_pf_evidence({"evidence": "not-a-dict"}) == {
        "measured_pf": None,
        "floor_pf": None,
        "baseline_pf": None,
        "delta_pf": None,
    }

    cf = AgentEfficiencyService.calculate_counterfactual_effectiveness([
        {
            "resolved": True,
            "counterfactual_r": 0.0,
            "cf_confidence": 0.0,
        }
    ])
    assert cf["cf_neutral_count"] == 1
    assert cf["score"] == 0.0


def test_rolling_effectiveness_selects_newest_actions_from_desc_firestore_stream():
    # 20 older hurting actions + 5 newer helping actions; _RecordingDb.order_by("created_at")
    # returns them newest-first (DESC), just like Firestore.
    actions = []
    for i in range(20):
        actions.append({
            "doc_id": f"old_{i:02d}",
            "symbol": "NVDA",
            "action_type": "scale_out",
            "created_at": f"2026-12-01T08:{i:02d}:00+00:00",
            "outcome": {
                "resolved": True,
                "final_pnl": -100.0,
                "counterfactual_r": -0.5,
                "cf_confidence": 1.0,
            },
        })
    for i in range(5):
        actions.append({
            "doc_id": f"new_{i:02d}",
            "symbol": "NVDA",
            "action_type": "scale_out",
            "created_at": f"2026-12-01T10:{i:02d}:00+00:00",
            "outcome": {
                "resolved": True,
                "final_pnl": 100.0,
                "counterfactual_r": 0.5,
                "cf_confidence": 1.0,
            },
        })

    # Window=5 over DESC input must pick the 5 newest (+1.0), not the 5 oldest (-1.0).
    desc_actions = list(reversed(actions))
    assert AgentEfficiencyService.calculate_raw_pnl_sign_rate(desc_actions, window=5) == 1.0
    cf5 = AgentEfficiencyService.calculate_counterfactual_effectiveness(desc_actions, window=5)
    assert cf5["score"] == 1.0
    assert cf5["cf_helped_count"] == 5
    assert cf5["cf_hurt_count"] == 0

    # End-to-end get_summary() with window=20: 5 newest (+1) + 15 older (-1) => -0.50, not -1.00.
    svc = AgentEfficiencyService(db=_RecordingDb({"adaptive_action_log": actions}))
    summary = svc.get_summary()
    ae_metrics = summary["agent_scores"]["AdaptiveFeedbackEngine"]["metrics"]
    assert ae_metrics["rolling_score"] == -0.5
    assert ae_metrics["raw_pnl_sign_rate"] == -0.5
    assert ae_metrics["cf_helped_actions_count"] == 5
    assert ae_metrics["cf_hurt_actions_count"] == 15

    # Unparseable timestamps still sort deterministically without raising
    mixed_ts = [
        {"resolved": True, "final_pnl": -10.0, "created_at": "bad-ts"},
        {"resolved": True, "final_pnl": 10.0, "created_at": "2026-12-01T10:00:00Z"},
    ]
    assert AgentEfficiencyService.calculate_raw_pnl_sign_rate(mixed_ts, window=1) == 1.0




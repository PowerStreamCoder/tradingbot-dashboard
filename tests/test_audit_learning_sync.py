"""Audit decisions must propagate to derived learning rows immediately."""

import datetime
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import main


class _Doc:
    def __init__(self, data, reference, exists=True):
        self._data = data
        self.reference = reference
        self.exists = exists

    def to_dict(self):
        return dict(self._data)


class _Ref:
    def __init__(self, data, exists=True):
        self._data = data
        self._exists = exists

    def get(self):
        return _Doc(self._data, self, exists=self._exists)

    def update(self, patch_data):
        self._data.update(patch_data)
        self._exists = True

    def set(self, payload, **kwargs):
        self._data.clear()
        self._data.update(payload)
        self._exists = True


class _Collection:
    def __init__(self, docs=None):
        self._docs = {
            key: value if isinstance(value, _Ref) else _Ref(dict(value or {}))
            for key, value in (docs or {}).items()
        }

    def document(self, doc_id=None):
        return self._docs.setdefault(doc_id, _Ref({}, exists=False))

    def stream(self):
        return [_Doc(ref._data, ref, exists=ref._exists) for ref in self._docs.values()]


class _DB:
    def __init__(self, findings=None, candidates=None):
        self._collections = {
            "audit_findings": _Collection(findings or {}),
            "learning_candidates": _Collection(candidates or {}),
        }

    def collection(self, name):
        return self._collections.setdefault(name, _Collection())

    def candidates(self):
        return {key: ref._data for key, ref in self._collections["learning_candidates"]._docs.items()}


@pytest.fixture
def auth_client():
    session_id = "auditsync-session"
    main.authenticated_sessions[session_id] = (
        datetime.datetime.now() + datetime.timedelta(hours=2)
    )
    client = TestClient(main.app)
    client.cookies.set("dashboard_session", session_id)
    yield client
    main.authenticated_sessions.pop(session_id, None)


def _candidate():
    return {
        "finding_id": "audit_k1",
        "status": "pending_review",
        "title": "[RESOLVED] stale auditor observation",
        "evidence": {"source": "trade_log_auditor", "dedup_key": "k1", "status": "resolved"},
    }


def test_resolve_then_reopen_syncs_learning_row_immediately():
    db = _DB(candidates={"audit_k1": _candidate()})
    now = "2026-11-28T18:00:00+00:00"

    count = main._sync_learning_rows_for_audit_decision(
        db, "k1", "resolve", "resolved", "verified", now
    )
    assert count == 1
    row = db.candidates()["audit_k1"]
    assert row["suppressed_by_audit"] is True
    assert row["suppressed_reason"] == "verified"
    assert row["evidence"]["status"] == "resolved"
    assert row["title"] == "stale auditor observation"
    assert main._is_resolved_auditor_observation(row) is True

    reopened = "2026-11-28T19:00:00+00:00"
    assert main._sync_learning_rows_for_audit_decision(
        db, "k1", "reopen", "recurring", "recurred", reopened
    ) == 1
    assert row["suppressed_by_audit"] is False
    assert row["restored_at"] == reopened
    assert row["evidence"]["status"] == "recurring"
    assert main._is_resolved_auditor_observation(row) is False


def test_audit_decision_endpoint_reports_mirrored_rows(auth_client, monkeypatch):
    db = _DB(
        findings={"k1": {"key": "k1", "status": "open"}},
        candidates={"audit_k1": _candidate()},
    )
    monkeypatch.setattr(main.dashboard_data, "db", db, raising=False)

    res = auth_client.post(
        "/api/audit/findings/k1/status",
        json={"decision": "resolve", "reason": "verified fixed"},
    )

    assert res.status_code == 200, res.text
    assert res.json()["learning_rows_synced"] == 1
    assert db.candidates()["audit_k1"]["suppressed_by_audit"] is True


def test_stats_counts_modified_and_all_writer_priorities(auth_client):
    db = _DB(candidates={
        "m1": {"status": "modified", "priority": "high"},
        "c1": {"status": "pending_review", "priority": "critical"},
        "o1": {"status": "pending_review", "priority": "opportunity"},
    })
    with patch("main.firestore.Client", return_value=db):
        res = auth_client.get("/api/learning-candidates/stats")

    assert res.status_code == 200, res.text
    stats = res.json()
    assert stats["total_modified"] == 1
    assert stats["by_priority"]["critical"] == 1
    assert stats["by_priority"]["opportunity"] == 1


def test_learning_decision_timestamp_is_offset_aware_utc(auth_client):
    db = _DB(candidates={"F1": {"status": "pending_review", "finding_id": "F1"}})
    with patch("main.firestore.Client", return_value=db):
        res = auth_client.post(
            "/api/learning-candidates/decision",
            json={"finding_id": "F1", "decision": "archived", "user_notes": "stale"},
        )

    assert res.status_code == 200, res.text
    decided_at = db.candidates()["F1"]["decided_at"]
    assert decided_at.endswith("+00:00")


def test_is_resolved_live_join_source_truth_wins():
    row_open_snapshot = {
        "finding_id": "audit_k1",
        "title": "Broker execution not recorded",
        "evidence": {"source": "trade_log_auditor", "dedup_key": "k1", "status": "open"},
    }
    row_resolved_snapshot = {
        "finding_id": "audit_k1",
        "title": "[RESOLVED] stale",
        "evidence": {"source": "trade_log_auditor", "dedup_key": "k1", "status": "resolved"},
    }
    # Live resolved hides even when the fold-time snapshot says open.
    assert main._is_resolved_auditor_observation(row_open_snapshot, {"k1": "resolved"}) is True
    # Live recurring (reopened at source) shows even when snapshot says resolved.
    assert main._is_resolved_auditor_observation(row_resolved_snapshot, {"k1": "recurring"}) is False
    # Without a live map, snapshot behaviour is unchanged.
    assert main._is_resolved_auditor_observation(row_open_snapshot) is False
    assert main._is_resolved_auditor_observation(row_resolved_snapshot) is True
    # Dedup key absent from the live map -> snapshot behaviour.
    assert main._is_resolved_auditor_observation(row_resolved_snapshot, {"other": "open"}) is True


def test_learning_list_live_join_hides_aged_out_mirror(auth_client):
    db = _DB(
        findings={"k1": {"key": "k1", "status": "resolved", "resolution_reason": "aged_out"}},
        candidates={"audit_k1": {
            "finding_id": "audit_k1",
            "status": "pending_review",
            "priority": "high",
            "title": "Broker execution not recorded",
            "evidence": {"source": "trade_log_auditor", "dedup_key": "k1", "status": "open"},
        }},
    )
    with patch("main.firestore.Client", return_value=db):
        res = auth_client.get("/api/learning-candidates")

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["findings"] == []
    assert body["suppressed_resolved_auditor_observations"] == 1


def test_learning_list_live_join_shows_reopened_source(auth_client):
    db = _DB(
        findings={"k1": {"key": "k1", "status": "recurring"}},
        candidates={"audit_k1": {
            "finding_id": "audit_k1",
            "status": "pending_review",
            "priority": "high",
            "title": "[RESOLVED] stale snapshot",
            "evidence": {"source": "trade_log_auditor", "dedup_key": "k1", "status": "resolved"},
        }},
    )
    with patch("main.firestore.Client", return_value=db):
        res = auth_client.get("/api/learning-candidates")

    assert res.status_code == 200, res.text
    assert [f["finding_id"] for f in res.json()["findings"]] == ["audit_k1"]


def test_restore_clears_auditor_closure_stamps(auth_client):
    db = _DB(candidates={"audit_k1": {
        "finding_id": "audit_k1",
        "status": "pending_review",
        "title": "[RESOLVED] stale auditor observation",
        "suppressed_by_audit": True,
        "suppressed_reason": "aged_out",
        "suppressed_at": "2026-12-08T14:34:14+00:00",
        "evidence": {"source": "trade_log_auditor", "dedup_key": "k1", "status": "resolved"},
    }})
    with patch("main.firestore.Client", return_value=db):
        res = auth_client.post(
            "/api/learning-candidates/decision",
            json={"finding_id": "audit_k1", "decision": "pending_review",
                  "user_notes": "recheck please"},
        )

    assert res.status_code == 200, res.text
    row = db.candidates()["audit_k1"]
    assert row["status"] == "pending_review"
    assert row["suppressed_by_audit"] is False
    assert row["suppressed_reason"] == ""
    assert row["restored_at"]
    assert row["evidence"]["status"] == "recurring"
    assert row["title"] == "stale auditor observation"
    assert main._is_resolved_auditor_observation(row) is False


def test_agent_efficiency_suppression_live_join_and_gate():
    from services.agent_efficiency_service import AgentEfficiencyService

    cand = {
        "finding_id": "audit_k1",
        "evidence": {"source": "trade_log_auditor", "dedup_key": "k1", "status": "open"},
    }
    assert AgentEfficiencyService._is_suppressed_learning_candidate(cand, {"k1": "resolved"}) is True
    assert AgentEfficiencyService._is_suppressed_learning_candidate(cand, {"k1": "recurring"}) is False
    # Non-auditor rows are never suppressed by auditor state.
    non_auditor = {"finding_id": "REGIME_X", "evidence": {"status": "resolved"}}
    assert AgentEfficiencyService._is_suppressed_learning_candidate(non_auditor, {"k1": "resolved"}) is False


def test_learning_list_sorts_by_priority_score_desc(auth_client):
    """Phase 2: severity score is the primary sort (label breaks ties)."""
    db = _DB(candidates={
        "low_score_critical": {
            "finding_id": "low_score_critical", "status": "pending_review",
            "priority": "critical", "priority_score": 0.0,
            "created_at": "2026-12-01T00:00:00+00:00",
        },
        "high_score_obs": {
            "finding_id": "high_score_obs", "status": "pending_review",
            "priority": "high", "priority_score": 95.0,
            "created_at": "2026-12-10T00:00:00+00:00",
        },
        "mid_score": {
            "finding_id": "mid_score", "status": "pending_review",
            "priority": "medium", "priority_score": 50.0,
            "created_at": "2026-12-05T00:00:00+00:00",
        },
        "no_score_high": {
            "finding_id": "no_score_high", "status": "pending_review",
            "priority": "high",
            "created_at": "2026-12-02T00:00:00+00:00",
        },
    })
    with patch("main.firestore.Client", return_value=db):
        res = auth_client.get("/api/learning-candidates")

    assert res.status_code == 200, res.text
    # Score dominates (95/high first, 50/medium second); at score 0 the
    # priority label breaks the tie (critical before high).
    assert [f["finding_id"] for f in res.json()["findings"]] == [
        "high_score_obs", "mid_score", "low_score_critical", "no_score_high",
    ]


def test_stats_potential_savings_counts_only_authoritative_completed(auth_client):
    """Phase 3 gate: formulas and advisory deltas never count as savings."""
    db = _DB(candidates={
        "auth_ok": {
            "status": "pending_review", "priority": "high",
            "backtest_status": "completed",
            "backtest_results": {
                "engine": "quick_backtest_eval", "advisory": False,
                "deltas": {"delta_pnl": 120.0},
            },
        },
        "auth_neg": {
            "status": "pending_review", "priority": "high",
            "backtest_status": "completed",
            "backtest_results": {
                "engine": "quick_backtest_eval", "advisory": False,
                "deltas": {"delta_pnl": -50.0},
            },
        },
        "auth_no_deltas": {
            "status": "pending_review", "priority": "high",
            "backtest_status": "completed",
            "backtest_results": {"engine": "quick_backtest_eval", "advisory": False},
        },
        "heuristic_advisory": {
            "status": "pending_review", "priority": "high",
            "backtest_status": "completed",
            "backtest_results": {
                "engine": "heuristic_estimate", "advisory": True,
                "deltas": {"delta_pnl": 999.0},
            },
        },
        "formula_savings": {
            "status": "pending_review", "priority": "high",
            "backtest_status": "not_applicable",
            "backtest_results": {"potential_savings": 5000.0},
        },
    })
    with patch("main.firestore.Client", return_value=db):
        res = auth_client.get("/api/learning-candidates/stats")

    assert res.status_code == 200, res.text
    assert res.json()["potential_savings"] == 120.0


def test_learning_endpoints_require_browser_session(monkeypatch):
    """Phase 4: no unauthenticated reads; machine key alone cannot decide."""
    monkeypatch.setattr(main, "BOT_CONTROL_API_KEY", "test-machine-key")
    client = TestClient(main.app)

    assert client.get("/api/learning-candidates").status_code == 401
    assert client.get("/api/learning-candidates/stats").status_code == 401
    # Machine-key-only reads are rejected by the handler session guard.
    assert client.get(
        "/api/learning-candidates",
        headers={"X-API-Key": "test-machine-key"},
    ).status_code == 401
    assert client.get(
        "/api/learning-candidates/stats",
        headers={"X-API-Key": "test-machine-key"},
    ).status_code == 401
    # Machine-key-only decisions are rejected even though middleware admits the key.
    res = client.post(
        "/api/learning-candidates/decision",
        json={"finding_id": "F1", "decision": "approved", "user_notes": "x"},
        headers={"X-API-Key": "test-machine-key"},
    )
    assert res.status_code == 401


def test_learning_list_tolerates_non_numeric_priority_score(auth_client):
    """A malformed priority_score sorts as 0 instead of failing the list."""
    db = _DB(candidates={
        "bad_score": {
            "finding_id": "bad_score", "status": "pending_review",
            "priority": "high", "priority_score": "not-a-number",
            "created_at": "2026-12-01T00:00:00+00:00",
        },
        "good_score": {
            "finding_id": "good_score", "status": "pending_review",
            "priority": "low", "priority_score": 10,
            "created_at": "2026-12-02T00:00:00+00:00",
        },
    })
    with patch("main.firestore.Client", return_value=db):
        res = auth_client.get("/api/learning-candidates")

    assert res.status_code == 200, res.text
    assert [f["finding_id"] for f in res.json()["findings"]] == [
        "good_score", "bad_score",
    ]


def test_learning_list_falls_back_when_audit_map_unavailable(auth_client):
    """audit_findings stream failure -> snapshot logic, list still served."""
    db = _DB(candidates={"audit_k1": {
        "finding_id": "audit_k1",
        "status": "pending_review",
        "priority": "high",
        "title": "[RESOLVED] stale snapshot",
        "evidence": {"source": "trade_log_auditor", "dedup_key": "k1", "status": "resolved"},
    }})

    def _boom():
        raise RuntimeError("audit_findings unavailable")

    db._collections["audit_findings"].stream = _boom
    with patch("main.firestore.Client", return_value=db):
        res = auth_client.get("/api/learning-candidates")

    assert res.status_code == 200, res.text
    # Snapshot fallback: evidence.status=resolved hides the row.
    assert res.json()["findings"] == []
    assert res.json()["suppressed_resolved_auditor_observations"] == 1

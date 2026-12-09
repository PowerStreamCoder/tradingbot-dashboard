"""tools#189 review: dashboard approval must emit applied_changes ledger records.

Phase 9 M5 wiring — approving a learning candidate through the dashboard UI
previously only flipped the candidate status (``# TODO: Implement strategy
update logic``), so the bot's governance refresh never saw the approval and
nothing was auto-applied. ``handle_learning_decision`` now mirrors bots
``LearningEngine._emit_approval_ledger_records``.
"""

import datetime
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import main
from tests.test_audit_learning_sync import _DB  # noqa: F401  (shared fake DB)


@pytest.fixture
def auth_client():
    session_id = "ledger189-session"
    main.authenticated_sessions[session_id] = (
        datetime.datetime.now() + datetime.timedelta(hours=2)
    )
    client = TestClient(main.app)
    client.cookies.set("dashboard_session", session_id)
    yield client
    main.authenticated_sessions.pop(session_id, None)


def _candidate(**overrides):
    data = {
        "finding_id": "F1",
        "status": "pending_review",
        "symbol": "NVDA",
        "title": "raise stop",
        "config_changes": {
            "trailing_stop_pct": 0.02,          # learning-owned field
            "stop_loss_threshold": 0.93,       # decoder-owned -> escalated by bot
        },
        "config_fingerprint": "fp123",
        "evidence": {"dedup_key": "AUD-1", "check_id": "regime_stop_cluster"},
    }
    data.update(overrides)
    return data


def _applied_docs(db):
    coll = db._collections.get("applied_changes")
    if coll is None:
        return {}
    return {k: ref._data for k, ref in coll._docs.items()}


def test_approved_decision_emits_learning_ledger_records(auth_client):
    db = _DB(candidates={"F1": _candidate()})
    with patch("main.firestore.Client", return_value=db):
        res = auth_client.post(
            "/api/learning-candidates/decision",
            json={"finding_id": "F1", "decision": "approved", "user_notes": "do it"},
        )

    assert res.status_code == 200, res.text
    assert res.json()["ledger_records_emitted"] == 2
    assert db.candidates()["F1"]["status"] == "approved"

    docs = _applied_docs(db)
    assert len(docs) == 2
    by_field = {d["field"]: d for d in docs.values()}
    rec = by_field["trailing_stop_pct"]
    assert rec["engine"] == "learning"
    assert rec["status"] == "approved"
    assert rec["symbol"] == "NVDA"
    assert rec["new_value"] == 0.02
    assert rec["old_value"] is None
    assert rec["owner"] == "learning"
    assert rec["config_fingerprint"] == "fp123"
    assert rec["evidence"]["origin_finding"] == "AUD-1"
    assert rec["evidence"]["dedup_key"] == "AUD-1"
    assert rec["evidence"]["origin_check"] == "regime_stop_cluster"
    assert rec["evidence"]["user_notes"] == "do it"
    # Decoder-owned field is tagged for escalation (bot re-derives at apply).
    assert by_field["stop_loss_threshold"]["owner"] == "decoder"
    assert by_field["stop_loss_threshold"]["evidence"]["owner"] == "decoder"


def test_non_approved_decision_emits_no_ledger_records(auth_client):
    db = _DB(candidates={"F1": _candidate()})
    with patch("main.firestore.Client", return_value=db):
        res = auth_client.post(
            "/api/learning-candidates/decision",
            json={"finding_id": "F1", "decision": "rejected", "user_notes": "no"},
        )

    assert res.status_code == 200, res.text
    assert res.json()["ledger_records_emitted"] == 0
    assert _applied_docs(db) == {}


def test_approved_without_config_changes_emits_none(auth_client):
    db = _DB(candidates={"F1": _candidate(config_changes={})})
    with patch("main.firestore.Client", return_value=db):
        res = auth_client.post(
            "/api/learning-candidates/decision",
            json={"finding_id": "F1", "decision": "approved", "user_notes": ""},
        )

    assert res.status_code == 200, res.text
    assert res.json()["ledger_records_emitted"] == 0
    assert _applied_docs(db) == {}


def test_field_owner_mirrors_bots_correction_policy():
    assert main._learning_field_owner("trailing_stop_pct") == "learning"
    assert main._learning_field_owner("adaptive_pnl.x") == "adaptive"
    assert main._learning_field_owner("stop_loss_threshold") == "decoder"
    assert main._learning_field_owner("threshold_coordination.max_hold_hours") == "decoder"
    assert main._learning_field_owner("max_hold_hours") == "decoder"
    assert main._learning_field_owner("stop_loss_atr_mult") == "archetype"
    assert main._learning_field_owner("") == "learning"


def test_emit_tolerates_non_dict_evidence_and_bad_db():
    # Non-dict evidence is normalized to {} (origin falls back to finding_id).
    db = _DB(candidates={"F1": _candidate(evidence="not-a-dict")})
    emitted = main._emit_learning_approval_ledger(
        db, "F1", _candidate(evidence="not-a-dict"), "notes"
    )
    assert emitted == 2
    rec = next(iter(_applied_docs(db).values()))
    assert rec["evidence"]["origin_finding"] == "F1"

    # Non-dict candidate / changes are a no-op.
    assert main._emit_learning_approval_ledger(db, "F1", MagicMock(), "") == 0
    assert main._emit_learning_approval_ledger(
        db, "F1", _candidate(config_changes="nope"), ""
    ) == 0

    # Best-effort contract: a broken ledger DB never raises into the decision.
    class _ExplodingDb:
        def collection(self, name):
            raise RuntimeError("firestore down")

    assert main._emit_learning_approval_ledger(_ExplodingDb(), "F1", _candidate(), "") == 0

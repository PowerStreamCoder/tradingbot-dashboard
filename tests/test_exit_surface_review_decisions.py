"""Structured exit-surface review decisions record an audit trail only.

These decisions must be accepted by the API without applying config or
rewriting telemetry. Every one writes a decision-only timestamp to the retained
learning candidate document.
"""

import os
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import main
from main import app, authenticated_sessions


@pytest.fixture
def auth_client():
    client = TestClient(app)
    session_id = "test-exit-surface-session"
    authenticated_sessions[session_id] = datetime.now(timezone.utc) + timedelta(hours=4)
    client.cookies.set("dashboard_session", session_id)
    yield client, session_id
    authenticated_sessions.pop(session_id, None)


@pytest.mark.parametrize(
    "decision", ["keep_as_is", "backtest_buffer", "fix_telemetry"]
)
def test_structured_exit_surface_decisions_are_recorded(auth_client, decision):
    client, _ = auth_client
    db = MagicMock()
    doc = MagicMock()
    snapshot = MagicMock()
    snapshot.exists = True
    doc.get.return_value = snapshot
    db.collection.return_value.document.return_value = doc

    with patch.object(main.firestore, "Client", return_value=db):
        response = client.post("/api/learning-candidates/decision", json={
            "finding_id": "NVDA_adaptive_exit_surface_30d",
            "decision": decision,
            "user_notes": "no threshold change until counterfactual backtest",
        })

    assert response.status_code == 200
    assert response.json()["status"] == "success"
    update = doc.update.call_args.args[0]
    assert update["status"] == decision
    assert update[f"{decision}_at"].endswith("+00:00")
    assert "config_changes" not in update
    assert "telemetry" not in update


def test_learning_stats_include_structured_decision_totals(auth_client):
    client, _ = auth_client
    db = MagicMock()
    docs = []
    for status in ("keep_as_is", "backtest_buffer", "fix_telemetry"):
        doc = MagicMock()
        doc.to_dict.return_value = {
            "status": status, "priority": "medium", "type": "new_rule",
            "backtest_results": {},
        }
        docs.append(doc)
    db.collection.return_value.stream.return_value = docs

    with patch.object(main.firestore, "Client", return_value=db):
        response = client.get("/api/learning-candidates/stats")

    assert response.status_code == 200
    stats = response.json()
    assert stats["total_keep_as_is"] == 1
    assert stats["total_backtest_buffer"] == 1
    assert stats["total_fix_telemetry"] == 1


def test_structured_decisions_leave_the_active_queue_but_remain_filterable(auth_client):
    client, _ = auth_client
    db = MagicMock()
    docs = []
    for i, status in enumerate((
        "pending_review", "keep_as_is", "backtest_buffer", "fix_telemetry"
    )):
        doc = MagicMock()
        doc.to_dict.return_value = {
            "finding_id": f"card-{i}", "status": status,
            "priority": "medium", "type": "new_rule", "backtest_results": {},
        }
        docs.append(doc)
    db.collection.return_value.stream.return_value = docs

    with patch.object(main.firestore, "Client", return_value=db):
        active = client.get("/api/learning-candidates")
        retained = client.get(
            "/api/learning-candidates", params={"status": "keep_as_is"}
        )

    assert active.status_code == 200
    active_ids = [f["finding_id"] for f in active.json()["findings"]]
    assert active_ids == ["card-0"]

    assert retained.status_code == 200
    assert [f["finding_id"] for f in retained.json()["findings"]] == ["card-1"]

"""Dashboard #228: strategy-switch surfacing + registry allowlist tests.

Covers: manual create_position refused (409, nothing queued) while the bot
is in bots-side manage-only mode; bot-status API passthrough of strategy
identity/mismatch/shadow fields; provisioning rejecting unregistered
strategy names; allowlist helper unit behaviour.
"""

import os
import sys
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from main import (  # noqa: E402
    _validate_registered_strategy,
    app,
    authenticated_sessions,
    dashboard_data,
)


@pytest.fixture
def auth_client():
    client = TestClient(app)
    session_id = "test-228-session"
    authenticated_sessions[session_id] = datetime.now() + timedelta(hours=4)
    client.cookies.set("dashboard_session", session_id)
    yield client, session_id
    authenticated_sessions.pop(session_id, None)


def _mock_db(status_payload):
    mock_db = MagicMock()
    mock_doc = MagicMock()
    mock_doc.exists = True
    mock_doc.to_dict.return_value = status_payload
    mock_db.collection().document().get.return_value = mock_doc
    return mock_db, mock_doc


def test_create_position_refused_when_strategy_mismatch(auth_client):
    client, _ = auth_client
    mock_db, _ = _mock_db({
        "strategy_mismatch_block": True,
        "strategy_mismatch_stamp": {"strategy_name": "sma_crossover", "strategy_version": 1},
        "strategy_name": "daily_swing",
        "strategy_version": 1,
    })
    with patch("main.is_market_hours", return_value=True):
        with patch("google.cloud.firestore.Client", return_value=mock_db):
            res = client.post("/api/create-position", json={"client_id": 4, "symbol": "NVDA"})
    assert res.status_code == 409
    detail = res.json()["detail"]
    assert "strategy switch pending" in detail
    assert "sma_crossover" in detail
    # Nothing queued: no pending_command write happened.
    set_calls = [c for c in mock_db.collection().document().set.call_args_list]
    assert all("pending_command" not in str(c) for c in set_calls)


def test_create_position_allowed_when_not_blocked(auth_client):
    client, _ = auth_client
    mock_db, mock_doc = _mock_db({})
    with patch("main.is_market_hours", return_value=True):
        with patch("google.cloud.firestore.Client", return_value=mock_db):
            res = client.post("/api/create-position", json={"client_id": 4, "symbol": "NVDA"})
    assert res.status_code == 200
    assert res.json()["success"] is True


def test_bot_status_exposes_strategy_fields(auth_client):
    client, _ = auth_client
    mock_coll = MagicMock()
    mock_doc = MagicMock()
    mock_doc.exists = True
    mock_doc.to_dict.return_value = {
        "symbol": "NVDA",
        "last_heartbeat": datetime.now(),
        "strategy_name": "daily_swing",
        "strategy_version": 1,
        "strategy_mismatch_block": True,
        "strategy_mismatch_stamp": {"strategy_name": "sma_crossover", "strategy_version": 1},
        "strategy_shadow_only": True,
    }
    mock_doc_ref = MagicMock()
    mock_doc_ref.get.return_value = mock_doc
    mock_coll.document.return_value = mock_doc_ref
    with patch.object(dashboard_data.db, "collection", return_value=mock_coll):
        res = client.get("/api/bot-status/NVDA")
    assert res.status_code == 200
    body = res.json()
    assert body["strategy_name"] == "daily_swing"
    assert body["strategy_mismatch_block"] is True
    assert body["strategy_shadow_only"] is True
    assert body["strategy_mismatch_stamp"]["strategy_name"] == "sma_crossover"


def test_validate_registered_strategy_names():
    assert _validate_registered_strategy(None) == "sma_crossover"
    assert _validate_registered_strategy(" Daily_Swing ") == "daily_swing"
    with pytest.raises(HTTPException) as exc:
        _validate_registered_strategy("not_registered")
    assert exc.value.status_code == 400
    assert "sma_crossover" in exc.value.detail


def test_provision_bot_rejects_unknown_strategy(auth_client):
    client, _ = auth_client
    res = client.post("/api/stock-picks/provision-bot", json={
        "symbol": "NVDA",
        "strategy": "made_up_strategy",
    })
    assert res.status_code == 400
    assert "Unknown strategy" in res.json()["detail"]

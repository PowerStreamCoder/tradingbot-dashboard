"""
Unit tests for Issue #112 / Phase 4:
Firestore Overview Unification & Flatness Gate in /switch-profile.
Verifies fail-closed behavior, doc ID unification on 'bot_overview/current',
and equity shares + covered-call option contract enforcement.
"""

from unittest.mock import MagicMock, patch
from datetime import datetime, timedelta
import pytest
from fastapi.testclient import TestClient

from main import app, authenticated_sessions


@pytest.fixture
def auth_client():
    client = TestClient(app)
    session_id = "test-session-flatness-gate"
    authenticated_sessions[session_id] = datetime.now() + timedelta(hours=2)
    client.cookies.set("dashboard_session", session_id)
    yield client
    authenticated_sessions.pop(session_id, None)


def test_switch_profile_blocks_when_bot_overview_missing(auth_client):
    """Fail-closed: missing bot_overview/current must block profile switch."""
    mock_db = MagicMock()
    mock_doc = MagicMock()
    mock_doc.exists = False
    mock_db.collection("bot_overview").document("current").get.return_value = (
        mock_doc
    )

    with patch("google.cloud.firestore.Client", return_value=mock_db):
        res = auth_client.post(
            "/api/bot-control/switch-profile", json={"profile": "live"}
        )
        assert res.status_code == 400
        data = res.json()
        assert "bot_overview/current document does not exist" in data["detail"]
        assert "fail-closed" in data["detail"].lower()


def test_switch_profile_blocks_when_firestore_raises_exception(auth_client):
    """Fail-closed: read exception on bot_overview/current must block switch."""
    mock_db = MagicMock()
    mock_db.collection("bot_overview").document("current").get.side_effect = (
        RuntimeError("Firestore timeout")
    )

    with patch("google.cloud.firestore.Client", return_value=mock_db):
        res = auth_client.post(
            "/api/bot-control/switch-profile", json={"profile": "live"}
        )
        assert res.status_code == 500
        data = res.json()
        assert "failed to query positions from firestore" in data["detail"].lower()
        assert "fail-closed" in data["detail"].lower()


def test_switch_profile_blocks_on_open_equity_shares_canonical(auth_client):
    """Blocks switch when canonical bot_overview/current has bucket shares."""
    mock_db = MagicMock()
    mock_doc = MagicMock()
    mock_doc.exists = True
    mock_doc.to_dict.return_value = {
        "data": {
            "bot4": {
                "symbol": "NVDA",
                "name": "NVDA Bot",
                "bucket1": {
                    "entryPrice": 140.50,
                    "quantity": 100,
                    "shares": 100,
                    "optionSold": False,
                }
            }
        }
    }
    mock_db.collection("bot_overview").document("current").get.return_value = (
        mock_doc
    )

    with patch("google.cloud.firestore.Client", return_value=mock_db):
        res = auth_client.post(
            "/api/bot-control/switch-profile", json={"profile": "live"}
        )
        assert res.status_code == 400
        data = res.json()
        assert "1 open position(s)" in data["detail"]
        assert "NVDA" in data["detail"]


def test_switch_profile_blocks_on_open_option_contract(auth_client):
    """Blocks switch when covered call is open even if shares count is 0."""
    mock_db = MagicMock()
    mock_doc = MagicMock()
    mock_doc.exists = True
    mock_doc.to_dict.return_value = {
        "data": {
            "bot5": {
                "symbol": "MSFT",
                "name": "MSFT Bot",
                "bucket1": {
                    "entryPrice": None,
                    "shares": 0,
                    "quantity": 0,
                    "optionSold": True,
                    "optionStrike": 450.0,
                    "optionState": "OPEN",
                }
            }
        }
    }
    mock_db.collection("bot_overview").document("current").get.return_value = (
        mock_doc
    )

    with patch("google.cloud.firestore.Client", return_value=mock_db):
        res = auth_client.post(
            "/api/bot-control/switch-profile", json={"profile": "live"}
        )
        assert res.status_code == 400
        data = res.json()
        assert "1 open position(s)" in data["detail"]
        assert "open option contract" in data["detail"]
        assert "MSFT" in data["detail"]


def test_switch_profile_passes_when_flat(auth_client):
    """Succeeds when bot_overview/current exists and has 0 shares and 0 options."""
    mock_db = MagicMock()
    mock_doc = MagicMock()
    mock_doc.exists = True
    mock_doc.to_dict.return_value = {
        "data": {
            "bot4": {
                "symbol": "NVDA",
                "bucket1": {
                    "entryPrice": None,
                    "quantity": 0,
                    "shares": 0,
                    "optionSold": False,
                }
            },
            "bot5": {
                "symbol": "MSFT",
                "bucket1": {
                    "entryPrice": None,
                    "quantity": 0,
                    "shares": 0,
                    "optionSold": False,
                }
            }
        }
    }
    mock_db.collection("bot_overview").document("current").get.return_value = (
        mock_doc
    )

    with patch("google.cloud.firestore.Client", return_value=mock_db), \
         patch("httpx.AsyncClient.post") as mock_post:
        mock_post.return_value = MagicMock(
            status_code=200,
            json=lambda: {
                "status": "success",
                "profile": "live",
                "profile_confirmed": True
            }
        )
        res = auth_client.post(
            "/api/bot-control/switch-profile", json={"profile": "live"}
        )
        assert res.status_code == 200
        assert res.json()["status"] == "success"


def test_switch_profile_blocks_on_negative_short_shares(auth_client):
    """Blocks switch when bucket has negative shares (short equity position)."""
    mock_db = MagicMock()
    mock_doc = MagicMock()
    mock_doc.exists = True
    mock_doc.to_dict.return_value = {
        "data": {
            "bot4": {
                "symbol": "NVDA",
                "name": "NVDA Bot",
                "bucket1": {
                    "entryPrice": 140.50,
                    "quantity": -50,
                    "shares": -50,
                    "optionSold": False,
                }
            }
        }
    }
    mock_db.collection("bot_overview").document("current").get.return_value = mock_doc

    with patch("google.cloud.firestore.Client", return_value=mock_db):
        res = auth_client.post(
            "/api/bot-control/switch-profile", json={"profile": "live"}
        )
        assert res.status_code == 400
        assert "1 open position(s)" in res.json()["detail"]


def test_switch_profile_blocks_on_reconcile_failed_option(auth_client):
    """Blocks switch when option state is RECONCILE_FAILED or UNRECOVERABLE."""
    mock_db = MagicMock()
    mock_doc = MagicMock()
    mock_doc.exists = True
    mock_doc.to_dict.return_value = {
        "data": {
            "bot5": {
                "symbol": "MSFT",
                "name": "MSFT Bot",
                "bucket1": {
                    "entryPrice": None,
                    "shares": 0,
                    "optionSold": False,
                    "optionState": "RECONCILE_FAILED",
                }
            }
        }
    }
    mock_db.collection("bot_overview").document("current").get.return_value = mock_doc

    with patch("google.cloud.firestore.Client", return_value=mock_db):
        res = auth_client.post(
            "/api/bot-control/switch-profile", json={"profile": "live"}
        )
        assert res.status_code == 400
        assert "1 open position(s)" in res.json()["detail"]
        assert "RECONCILE_FAILED" in res.json()["detail"]


def test_switch_profile_blocks_on_active_entry_price(auth_client):
    """Blocks switch when entryPrice is active even if shares is 0."""
    mock_db = MagicMock()
    mock_doc = MagicMock()
    mock_doc.exists = True
    mock_doc.to_dict.return_value = {
        "data": {
            "bot4": {
                "symbol": "NVDA",
                "name": "NVDA Bot",
                "bucket1": {
                    "entryPrice": 145.0,
                    "shares": 0,
                }
            }
        }
    }
    mock_db.collection("bot_overview").document("current").get.return_value = mock_doc

    with patch("google.cloud.firestore.Client", return_value=mock_db):
        res = auth_client.post(
            "/api/bot-control/switch-profile", json={"profile": "live"}
        )
        assert res.status_code == 400
        assert "1 open position(s)" in res.json()["detail"]


def test_bot_overview_handles_top_level_scalars_and_filters_cleared_buckets(auth_client):
    """Top-level scalar telemetry in bot_overview/current must not disable bucket filtering."""
    from main import dashboard_data

    raw_data = {
        "ml_arbitration_invocations": 0,
        "ml_exit_arbitration_enabled": True,
        "ml_critical_bypass_count": 0,
        "bot4": {
            "symbol": "NVDA",
            "regime": "NEUTRAL",
            "bucket1": {"entryPrice": 158.38, "quantity": 69},
            "bucket2": {
                "entryPrice": None,
                "quantity": 207,
                "unrealizedPnL": -249.52,
            },
        },
    }
    with patch.object(dashboard_data, "_load_bot_data", return_value=raw_data):
        res = auth_client.get("/api/bot-overview")
    assert res.status_code == 200
    body = res.json()
    assert body["ml_arbitration_invocations"] == 0
    assert body["ml_exit_arbitration_enabled"] is True
    assert "bucket1" in body["bot4"]
    assert "bucket2" not in body["bot4"]


def test_switch_profile_ignores_cleared_bucket_with_stale_quantity(auth_client):
    """Cleared buckets (entryPrice=None) with leftover merge=True quantity must not block switch."""
    mock_db = MagicMock()
    mock_doc = MagicMock()
    mock_doc.exists = True
    mock_doc.to_dict.return_value = {
        "data": {
            "bot4": {
                "symbol": "NVDA",
                "bucket2": {
                    "entryPrice": None,
                    "quantity": 207,
                    "optionSold": False,
                },
            }
        }
    }
    mock_db.collection("bot_overview").document("current").get.return_value = mock_doc

    with patch("google.cloud.firestore.Client", return_value=mock_db), \
         patch("httpx.AsyncClient.post") as mock_post:
        mock_post.return_value = MagicMock(
            status_code=200,
            json=lambda: {
                "status": "success",
                "profile": "live",
                "profile_confirmed": True,
            },
        )
        res = auth_client.post(
            "/api/bot-control/switch-profile", json={"profile": "live"}
        )
        assert res.status_code == 200
        assert res.json()["status"] == "success"



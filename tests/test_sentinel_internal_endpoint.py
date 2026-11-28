"""Tests for the VM-timer-only sentinel audit endpoint (bots#214).

The route is exempt from browser-session middleware, so the token check inside
the handler is the *only* thing standing between an anonymous caller and an
audit that writes Firestore telemetry. These tests pin that contract.
"""

from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import main
from main import app


URL = "/api/stock-picks/sentinel/audit/internal"
TOKEN = "vm-timer-shared-secret"


@pytest.fixture
def token_client(monkeypatch):
    monkeypatch.setattr(main, "SENTINEL_AUDIT_TOKEN", TOKEN)
    yield TestClient(app)


def test_internal_audit_requires_configured_token(monkeypatch):
    """Fail closed with 503 when the deployment did not configure a token."""
    monkeypatch.setattr(main, "SENTINEL_AUDIT_TOKEN", "")
    response = TestClient(app).post(URL, headers={"X-Sentinel-Token": TOKEN})
    assert response.status_code == 503
    assert "not configured" in response.json()["detail"]


def test_internal_audit_rejects_bad_token(token_client):
    assert token_client.post(URL, headers={"X-Sentinel-Token": "wrong"}).status_code == 401
    assert token_client.post(URL).status_code == 401


def test_internal_audit_runs_with_token_and_no_session(token_client):
    """The VM timer has no browser cookie; the token alone must be sufficient."""
    summary = {"status": "success", "positions_checked": 2}
    with patch("stockpicker.sentinel.audit_in_flight_positions", return_value=summary) as audit:
        response = token_client.post(URL, headers={"X-Sentinel-Token": TOKEN})

    assert response.status_code == 200
    assert response.json() == {"status": "success", "sentinel_audit": summary}
    audit.assert_called_once()

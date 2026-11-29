"""Regression tests for the dashboard security-roadmap hardening.

Covers CORS origin restriction, production-only API docs, auth brute-force
limiting, and validation of values that become Firestore document ids or
operator-visible text.
"""

import os
import sys
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import main
from main import app, authenticated_sessions
from security_hardening import (
    DEFAULT_ALLOWED_ORIGINS,
    api_docs_settings,
    clean_text,
    configured_origins,
    validate_document_id,
    validate_month,
    validate_ticker,
)


@pytest.fixture
def auth_client():
    client = TestClient(app)
    session_id = "test-security-session"
    authenticated_sessions[session_id] = datetime.now() + timedelta(hours=1)
    client.cookies.set("dashboard_session", session_id)
    yield client
    authenticated_sessions.pop(session_id, None)


class TestTransportHardening:
    def test_cors_uses_explicit_origins_not_credentialed_wildcard(self):
        middleware = next(
            m for m in app.user_middleware if m.cls.__name__ == "CORSMiddleware"
        )
        origins = middleware.kwargs["allow_origins"]
        assert origins and origins != ["*"]
        assert set(origins) <= set(DEFAULT_ALLOWED_ORIGINS)
        assert middleware.kwargs["allow_credentials"] is True

    def test_configured_origins_honours_override_and_rejects_wildcard(self):
        assert configured_origins({}) == list(DEFAULT_ALLOWED_ORIGINS)
        assert configured_origins(
            {"DASHBOARD_ALLOWED_ORIGINS": "https://a.example, https://b.example/"}
        ) == ["https://a.example", "https://b.example"]
        assert configured_origins({"DASHBOARD_ALLOWED_ORIGINS": "*"}) == list(
            DEFAULT_ALLOWED_ORIGINS
        )

    def test_api_docs_disabled_in_production_only(self):
        assert api_docs_settings({"K_SERVICE": "trading-dashboard"}) == {
            "docs_url": None,
            "redoc_url": None,
            "openapi_url": None,
        }
        assert api_docs_settings({"ENVIRONMENT": "dev"})["docs_url"] == "/docs"


class TestInputValidation:
    @pytest.mark.parametrize(
        "value",
        ["../etc/passwd", "a/b", "x" * 129, "bad id", 123, "a\x00b"],
    )
    def test_document_id_rejects_unsafe_values(self, value):
        with pytest.raises(HTTPException) as exc:
            validate_document_id(value, field="finding_id")
        assert exc.value.status_code == 400

    def test_document_id_accepts_firestore_safe_value(self):
        assert validate_document_id("FIND_2026-11-29_a", field="finding_id") == (
            "FIND_2026-11-29_a"
        )

    @pytest.mark.parametrize("value", ["../../etc/passwd", "<script>", "NVDA;DROP", ""])
    def test_ticker_rejects_injection(self, value):
        with pytest.raises(HTTPException) as exc:
            validate_ticker(value)
        assert exc.value.status_code == 400

    def test_ticker_normalises_case(self):
        assert validate_ticker(" nvda ") == "NVDA"

    @pytest.mark.parametrize("value", ["2026-13", "abcd-01", "2026/11", "2026-1", None])
    def test_month_rejects_malformed_values(self, value):
        with pytest.raises(HTTPException) as exc:
            validate_month(value)
        assert exc.value.status_code == 400

    def test_clean_text_strips_control_chars_and_bounds_length(self):
        assert clean_text("  hello\x1b[31m\nworld  ") == "hello[31m\nworld"
        with pytest.raises(HTTPException) as exc:
            clean_text("x" * 2001, field="notes")
        assert exc.value.status_code == 400

    def test_learning_decision_validates_finding_id(self, auth_client):
        res = auth_client.post(
            "/api/learning-candidates/decision",
            json={"finding_id": "../FIND", "decision": "archived", "user_notes": "ok"},
        )
        assert res.status_code == 400

    def test_audit_decision_validates_finding_key(self, auth_client):
        res = auth_client.post(
            "/api/audit/findings/..%2Fbad/status",
            json={"decision": "dismiss", "reason": "test"},
        )
        assert res.status_code in (400, 404)

    def test_historical_bars_rejects_script_payload(self, auth_client):
        res = auth_client.get("/api/historical-bars/%3Cscript%3E")
        assert res.status_code == 400

    def test_export_rejects_malformed_month(self, auth_client):
        res = auth_client.get("/api/trade-history/export?start_month=2026-99&end_month=2026-11")
        assert res.status_code == 400


class TestAuthenticationHardening:
    def test_invalid_code_is_401_without_leaking_exception(self):
        client = TestClient(app)
        main.limiter.reset()
        try:
            with patch.object(main, "code_matches", return_value=False):
                res = client.post("/authenticate", json={"access_code": "999999"})
        finally:
            main.limiter.reset()
        assert res.status_code == 401
        assert res.json()["detail"] == "Invalid access code"

    def test_authenticate_is_rate_limited(self):
        client = TestClient(app)
        main.limiter.reset()
        try:
            with patch.object(main, "code_matches", return_value=False):
                codes = [
                    client.post("/authenticate", json={"access_code": "123456"})
                    for _ in range(11)
                ]
        finally:
            main.limiter.reset()
        assert [r.status_code for r in codes[:10]] == [401] * 10
        assert codes[10].status_code == 429

    def test_only_one_health_route_is_registered(self):
        routes = [
            route for route in app.routes if getattr(route, "path", None) == "/api/health"
        ]
        assert len(routes) == 1

    def test_bot_focus_logs_are_inserted_as_text(self):
        source = open(
            os.path.join(os.path.dirname(__file__), "..", "static", "js", "bot_focus.js"),
            encoding="utf-8",
        ).read()
        marker = "logEntry.querySelector('.log-message').textContent = log.message || '';"
        assert marker in source
        assert '<span class="log-message">${log.message' not in source


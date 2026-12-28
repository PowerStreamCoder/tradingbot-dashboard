"""Firebase sign-in (issue #174): verification, allowlist, session exchange.

Pins the migration's security properties:

1. A valid Firebase token alone is **not** enough — the verified email
   must be on the authorised-operator allowlist (no allowlist, no
   session; non-allowlisted account, 403).
2. Sign-in fails closed on every misconfiguration (missing allowlist
   secret, SDK unavailable) with 503, never a session.
3. The legacy TOTP ``/authenticate`` route is deleted (404); Firebase
   sign-in is the only human login.
4. Logout deletes the server session and revokes Firebase refresh
   tokens for Firebase sessions.
5. Cookie-authenticated mutating requests with a cross-origin Origin
   are rejected (CSRF guard); same-origin/no-Origin requests pass.

Everything is hermetic: ``firebase_admin`` is faked, no network.
"""

import sys
import types
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import firebase_auth
import main
from main import app, authenticated_sessions

OPERATOR = "operator@example.com"
CLAIMS = {"uid": "uid-1", "email": "Operator@Example.com", "email_verified": True}


@pytest.fixture
def firebase_env(monkeypatch):
    monkeypatch.setenv("DASHBOARD_AUTHORIZED_EMAILS", OPERATOR)
    main.limiter.reset()
    yield
    main.limiter.reset()


def _patch_verify(monkeypatch, claims=CLAIMS):
    monkeypatch.setattr(
        firebase_auth, "verify_id_token", lambda token: dict(claims)
    )


# --------------------------------------------------------------------------- #
# firebase_auth module units
# --------------------------------------------------------------------------- #
class TestAllowlist:
    def test_parse_normalises_and_drops_junk(self):
        raw = " Operator@Example.com , other@example.com,,no-at-sign, OP2@x.io "
        assert firebase_auth.parse_authorized_emails(raw) == frozenset(
            {"operator@example.com", "other@example.com", "op2@x.io"}
        )

    def test_parse_empty_is_empty(self):
        assert firebase_auth.parse_authorized_emails("") == frozenset()
        assert firebase_auth.parse_authorized_emails(None) == frozenset()

    def test_from_env(self, monkeypatch):
        monkeypatch.setenv("DASHBOARD_AUTHORIZED_EMAILS", OPERATOR)
        assert firebase_auth.authorized_emails_from_env() == frozenset({OPERATOR})
        monkeypatch.delenv("DASHBOARD_AUTHORIZED_EMAILS", raising=False)
        assert firebase_auth.authorized_emails_from_env() == frozenset()

    def test_is_authorised_requires_verified_allowlisted_email(self):
        allowlist = frozenset({OPERATOR})
        assert firebase_auth.is_authorised(CLAIMS, allowlist) is True
        # unverified email
        assert firebase_auth.is_authorised(
            {**CLAIMS, "email_verified": False}, allowlist
        ) is False
        # not on the allowlist: any other Google account
        assert firebase_auth.is_authorised(
            {**CLAIMS, "email": "stranger@gmail.com"}, allowlist
        ) is False
        # no email claim at all
        assert firebase_auth.is_authorised({"email_verified": True}, allowlist) is False
        # empty allowlist authorises nobody (fail closed)
        assert firebase_auth.is_authorised(CLAIMS, frozenset()) is False


class TestWebConfig:
    FULL = {
        "FIREBASE_API_KEY": "k",
        "FIREBASE_AUTH_DOMAIN": "p.firebaseapp.com",
        "FIREBASE_PROJECT_ID": "p",
        "FIREBASE_APP_ID": "a",
    }

    def test_complete_config(self, monkeypatch):
        for key, value in self.FULL.items():
            monkeypatch.setenv(key, value)
        assert firebase_auth.firebase_web_config() == {
            "apiKey": "k",
            "authDomain": "p.firebaseapp.com",
            "projectId": "p",
            "appId": "a",
        }

    def test_incomplete_config_is_none(self, monkeypatch):
        for key in self.FULL:
            monkeypatch.delenv(key, raising=False)
        assert firebase_auth.firebase_web_config() is None
        monkeypatch.setenv("FIREBASE_API_KEY", "k")
        assert firebase_auth.firebase_web_config() is None


class TestSdkLoading:
    def _install_fake_sdk(self, monkeypatch, apps):
        calls = {"init": 0, "verify": [], "revoke": []}

        fake_auth = types.ModuleType("firebase_admin.auth")

        def verify_id_token(token, check_revoked=False):
            calls["verify"].append((token, check_revoked))
            return dict(CLAIMS)

        fake_auth.verify_id_token = verify_id_token
        fake_auth.revoke_refresh_tokens = lambda uid: calls["revoke"].append(uid)

        fake_admin = types.ModuleType("firebase_admin")
        fake_admin.apps = apps

        def get_app():
            if not fake_admin.apps:
                raise ValueError("No Firebase app initialized")
            return fake_admin.apps[0]

        fake_admin.get_app = get_app

        def initialize_app(options=None):
            calls["init"] += 1
            calls["init_options"] = options
            fake_admin.apps.append(object())

        fake_admin.initialize_app = initialize_app
        fake_admin.auth = fake_auth
        monkeypatch.setitem(sys.modules, "firebase_admin", fake_admin)
        monkeypatch.setitem(sys.modules, "firebase_admin.auth", fake_auth)
        monkeypatch.setattr(firebase_auth, "_auth_module", None)
        return calls

    def test_verify_initialises_app_once(self, monkeypatch):
        calls = self._install_fake_sdk(monkeypatch, apps=[])
        claims = firebase_auth.verify_id_token("tok")
        assert claims["uid"] == "uid-1"
        assert calls["init"] == 1
        assert calls["verify"] == [("tok", True)]
        # second load reuses the cached module
        firebase_auth.verify_id_token("tok2")
        assert calls["verify"][-1] == ("tok2", True)

    def test_verify_pins_project_id_when_configured(self, monkeypatch):
        calls = self._install_fake_sdk(monkeypatch, apps=[])
        monkeypatch.setenv("FIREBASE_PROJECT_ID", "pin-this-project")
        firebase_auth.verify_id_token("tok")
        assert calls["init_options"] == {"projectId": "pin-this-project"}

    def test_verify_skips_init_when_app_exists(self, monkeypatch):
        calls = self._install_fake_sdk(monkeypatch, apps=[object()])
        firebase_auth.verify_id_token("tok")
        assert calls["init"] == 0

    def test_revoke_delegates(self, monkeypatch):
        calls = self._install_fake_sdk(monkeypatch, apps=[object()])
        firebase_auth.revoke_refresh_tokens("uid-9")
        assert calls["revoke"] == ["uid-9"]


# --------------------------------------------------------------------------- #
# POST /api/auth/session
# --------------------------------------------------------------------------- #
class TestSessionExchange:
    def test_allowlisted_operator_gets_session(self, firebase_env, monkeypatch):
        _patch_verify(monkeypatch)
        client = TestClient(app)
        with patch.object(main.sessions_ref, "document") as mock_doc_fn:
            mock_doc_fn.return_value = MagicMock()
            res = client.post("/api/auth/session", json={"id_token": "good"})
            assert res.status_code == 200
            assert "dashboard_session" in res.cookies
            saved = mock_doc_fn.return_value.set.call_args.args[0]
            assert saved["auth_provider"] == "firebase"
            assert saved["uid"] == "uid-1"
            assert saved["email"] == OPERATOR

    def test_any_other_google_account_is_rejected(self, firebase_env, monkeypatch):
        _patch_verify(monkeypatch, {**CLAIMS, "email": "stranger@gmail.com"})
        res = TestClient(app).post("/api/auth/session", json={"id_token": "good"})
        assert res.status_code == 403
        assert "dashboard_session" not in res.cookies

    def test_unverified_email_is_rejected(self, firebase_env, monkeypatch):
        _patch_verify(monkeypatch, {**CLAIMS, "email_verified": False})
        res = TestClient(app).post("/api/auth/session", json={"id_token": "good"})
        assert res.status_code == 403

    def test_invalid_token_is_generic_401(self, firebase_env, monkeypatch):
        def boom(token):
            raise ValueError("expired token internals")

        monkeypatch.setattr(firebase_auth, "verify_id_token", boom)
        res = TestClient(app).post("/api/auth/session", json={"id_token": "bad"})
        assert res.status_code == 401
        assert res.json()["detail"] == "Invalid sign-in token"

    def test_missing_token_is_401(self, firebase_env, monkeypatch):
        _patch_verify(monkeypatch)
        res = TestClient(app).post("/api/auth/session", json={})
        assert res.status_code == 401

    def test_non_json_body_is_400(self, firebase_env, monkeypatch):
        _patch_verify(monkeypatch)
        res = TestClient(app).post(
            "/api/auth/session",
            content="not json",
            headers={"Content-Type": "application/json"},
        )
        assert res.status_code == 400

    def test_sdk_unavailable_is_503(self, firebase_env, monkeypatch):
        def unconfigured(token):
            raise firebase_auth.FirebaseNotConfigured("no sdk")

        monkeypatch.setattr(firebase_auth, "verify_id_token", unconfigured)
        res = TestClient(app).post("/api/auth/session", json={"id_token": "good"})
        assert res.status_code == 503
        assert "dashboard_session" not in res.cookies

    def test_missing_allowlist_fails_closed_503(self, firebase_env, monkeypatch):
        monkeypatch.delenv("DASHBOARD_AUTHORIZED_EMAILS", raising=False)
        _patch_verify(monkeypatch)
        res = TestClient(app).post("/api/auth/session", json={"id_token": "good"})
        assert res.status_code == 503
        assert "dashboard_session" not in res.cookies

    def test_session_save_failure_still_issues_cookie(self, firebase_env, monkeypatch):
        """Firestore session persistence is best-effort (memory cache still
        serves this instance), mirroring the deleted TOTP path's contract."""
        _patch_verify(monkeypatch)
        with patch.object(main.sessions_ref, "document") as mock_doc_fn:
            mock_doc_fn.return_value.set.side_effect = Exception("save fail")
            res = TestClient(app).post("/api/auth/session", json={"id_token": "good"})
            assert res.status_code == 200
            assert "dashboard_session" in res.cookies

    def test_oversized_body_rejected_413(self, firebase_env, monkeypatch):
        _patch_verify(monkeypatch)
        body = b'{"id_token":"' + b"x" * 20000 + b'"}'
        res = TestClient(app).post(
            "/api/auth/session", content=body,
            headers={"Content-Type": "application/json"},
        )
        assert res.status_code == 413

    def test_missing_uid_claims_rejected_401(self, firebase_env, monkeypatch):
        _patch_verify(monkeypatch, {"email": OPERATOR, "email_verified": True})
        res = TestClient(app).post("/api/auth/session", json={"id_token": "good"})
        assert res.status_code == 401
        assert "dashboard_session" not in res.cookies

    def test_malformed_allowlist_entries_do_not_block_valid_operator(
        self, firebase_env, monkeypatch
    ):
        monkeypatch.setenv(
            "DASHBOARD_AUTHORIZED_EMAILS", f"{OPERATOR},junk-no-at-sign,,"
        )
        _patch_verify(monkeypatch)
        with patch.object(main.sessions_ref, "document") as mock_doc_fn:
            mock_doc_fn.return_value = MagicMock()
            res = TestClient(app).post("/api/auth/session", json={"id_token": "good"})
            assert res.status_code == 200

    def test_session_endpoint_is_rate_limited(self, firebase_env, monkeypatch):
        def boom(token):
            raise ValueError("bad")

        monkeypatch.setattr(firebase_auth, "verify_id_token", boom)
        client = TestClient(app)
        codes = [
            client.post("/api/auth/session", json={"id_token": "bad"}).status_code
            for _ in range(11)
        ]
        assert codes[:10] == [401] * 10
        assert codes[10] == 429


class TestTotpGateDeleted:
    def test_authenticate_route_is_gone(self):
        res = TestClient(app).post("/authenticate", json={"access_code": "123456"})
        assert res.status_code == 404


class TestLoginPages:
    def test_firebase_login_page(self, firebase_env, monkeypatch):
        monkeypatch.setenv("FIREBASE_API_KEY", "k")
        monkeypatch.setenv("FIREBASE_AUTH_DOMAIN", "p.firebaseapp.com")
        monkeypatch.setenv("FIREBASE_PROJECT_ID", "p")
        monkeypatch.setenv("FIREBASE_APP_ID", "a")
        res = TestClient(app).get("/")
        assert res.status_code == 200
        assert "Sign in with Google" in res.text
        assert "firebasejs" in res.text
        assert "accessCode" not in res.text

    def test_firebase_login_page_without_config_says_so(self, firebase_env, monkeypatch):
        for key in ("FIREBASE_API_KEY", "FIREBASE_AUTH_DOMAIN",
                    "FIREBASE_PROJECT_ID", "FIREBASE_APP_ID"):
            monkeypatch.delenv(key, raising=False)
        res = TestClient(app).get("/")
        assert res.status_code == 200
        assert "not configured" in res.text



# --------------------------------------------------------------------------- #
# POST /logout
# --------------------------------------------------------------------------- #
class TestLogout:
    SESSION_ID = "logout-session-1"

    def _seed(self):
        authenticated_sessions[self.SESSION_ID] = datetime.now() + timedelta(hours=1)

    def test_logout_deletes_session_and_revokes_firebase_tokens(self, monkeypatch):
        self._seed()
        revoked = []
        monkeypatch.setattr(firebase_auth, "revoke_refresh_tokens", revoked.append)
        mock_ref = MagicMock()
        mock_ref.get.return_value.exists = True
        mock_ref.get.return_value.to_dict.return_value = {"uid": "uid-1"}
        with patch.object(main.sessions_ref, "document", return_value=mock_ref):
            res = TestClient(app).post(
                "/logout", cookies={"dashboard_session": self.SESSION_ID}
            )
        assert res.status_code == 200
        assert self.SESSION_ID not in authenticated_sessions
        mock_ref.delete.assert_called_once()
        assert revoked == ["uid-1"]
        assert "dashboard_session" in res.headers.get("set-cookie", "")

    def test_logout_purges_other_sessions_for_same_uid(self, monkeypatch):
        self._seed()
        other_id = "logout-session-2"
        authenticated_sessions[other_id] = datetime.now() + timedelta(hours=1)
        revoked = []
        monkeypatch.setattr(firebase_auth, "revoke_refresh_tokens", revoked.append)
        current_ref = MagicMock()
        current_ref.get.return_value.exists = True
        current_ref.get.return_value.to_dict.return_value = {"uid": "uid-1"}
        other_doc = types.SimpleNamespace(id=other_id)
        query = MagicMock()
        query.stream.return_value = [other_doc]
        deleted = []

        def doc_for(sid):
            ref = MagicMock()
            ref.get.return_value = current_ref.get.return_value
            ref.delete.side_effect = lambda sid=sid: deleted.append(sid)
            return ref

        with patch.object(main.sessions_ref, "document", side_effect=doc_for), \
                patch.object(main.sessions_ref, "where", return_value=query):
            res = TestClient(app).post(
                "/logout", cookies={"dashboard_session": self.SESSION_ID}
            )
        assert res.status_code == 200
        assert self.SESSION_ID not in authenticated_sessions
        assert other_id not in authenticated_sessions
        assert set(deleted) == {self.SESSION_ID, other_id}
        assert revoked == ["uid-1"]

    def test_logout_cross_origin_rejected(self):
        self._seed()
        try:
            res = TestClient(app).post(
                "/logout",
                cookies={"dashboard_session": self.SESSION_ID},
                headers={"Origin": "https://evil.example"},
            )
            assert res.status_code == 403
            assert self.SESSION_ID in authenticated_sessions
        finally:
            authenticated_sessions.pop(self.SESSION_ID, None)

    def test_logout_without_session_is_idempotent(self):
        res = TestClient(app).post("/logout")
        assert res.status_code == 200
        assert res.json() == {"status": "logged_out"}

    def test_logout_survives_firestore_errors(self, monkeypatch):
        self._seed()
        revoked = []
        monkeypatch.setattr(firebase_auth, "revoke_refresh_tokens", revoked.append)
        mock_ref = MagicMock()
        mock_ref.get.side_effect = RuntimeError("firestore down")
        with patch.object(main.sessions_ref, "document", return_value=mock_ref):
            res = TestClient(app).post(
                "/logout", cookies={"dashboard_session": self.SESSION_ID}
            )
        assert res.status_code == 200
        assert revoked == []
        assert self.SESSION_ID not in authenticated_sessions

    def test_logout_revoke_failure_still_logs_out(self, monkeypatch):
        self._seed()

        def boom(uid):
            raise RuntimeError("sdk down")

        monkeypatch.setattr(firebase_auth, "revoke_refresh_tokens", boom)
        mock_ref = MagicMock()
        mock_ref.get.return_value.exists = True
        mock_ref.get.return_value.to_dict.return_value = {"uid": "uid-1"}
        with patch.object(main.sessions_ref, "document", return_value=mock_ref):
            res = TestClient(app).post(
                "/logout", cookies={"dashboard_session": self.SESSION_ID}
            )
        assert res.status_code == 200


# --------------------------------------------------------------------------- #
# CSRF Origin guard on cookie-authenticated mutations
# --------------------------------------------------------------------------- #
class TestCookieCsrfGuard:
    SESSION_ID = "csrf-session-1"

    def _client(self):
        authenticated_sessions[self.SESSION_ID] = datetime.now() + timedelta(hours=1)
        return TestClient(app)

    def test_cross_origin_mutation_is_rejected(self):
        client = self._client()
        try:
            res = client.post(
                "/api/learning-candidates/decision",
                json={},
                cookies={"dashboard_session": self.SESSION_ID},
                headers={"Origin": "https://evil.example"},
            )
            assert res.status_code == 403
            assert res.json()["detail"] == "Cross-origin request rejected"
        finally:
            authenticated_sessions.pop(self.SESSION_ID, None)

    def test_first_party_origin_passes_to_handler(self):
        client = self._client()
        try:
            res = client.post(
                "/api/learning-candidates/decision",
                json={},
                cookies={"dashboard_session": self.SESSION_ID},
                headers={"Origin": "https://trading-dashboard-w2n5czslna-uc.a.run.app"},
            )
            # Reaches the handler, which rejects the malformed body — the
            # CSRF guard itself did not fire.
            assert res.status_code != 403
        finally:
            authenticated_sessions.pop(self.SESSION_ID, None)

    def test_helper_rules(self):
        class FakeRequest:
            def __init__(self, method, origin=None):
                self.method = method
                self.headers = {"origin": origin} if origin else {}

        assert main._cookie_csrf_rejected(FakeRequest("GET", "https://evil.example")) is False
        assert main._cookie_csrf_rejected(FakeRequest("POST")) is False
        assert main._cookie_csrf_rejected(FakeRequest("POST", "https://evil.example")) is True
        assert main._cookie_csrf_rejected(
            FakeRequest("POST", "http://localhost:8080")
        ) is False


# --------------------------------------------------------------------------- #
# Startup load purges expired session documents
# --------------------------------------------------------------------------- #
class TestLoadSessionsPurge:
    def test_expired_purged_valid_kept(self):
        valid_id = "load-valid-session"
        expired_id = "load-expired-session"
        authenticated_sessions.pop(valid_id, None)

        def fake_doc(doc_id, expiry):
            return types.SimpleNamespace(
                id=doc_id, to_dict=lambda: {"expiry": expiry}
            )

        docs = [
            fake_doc(valid_id, datetime.now() + timedelta(hours=1)),
            fake_doc(expired_id, datetime.now() - timedelta(hours=1)),
        ]
        deleted = []

        def doc_for(sid):
            return types.SimpleNamespace(
                delete=lambda sid=sid: deleted.append(sid)
            )

        try:
            with patch.object(main.sessions_ref, "stream", return_value=docs), \
                    patch.object(main.sessions_ref, "document", side_effect=doc_for):
                main.load_sessions_from_firestore()
            assert valid_id in authenticated_sessions
            assert deleted == [expired_id]
        finally:
            authenticated_sessions.pop(valid_id, None)

    def test_expired_purge_failure_is_best_effort(self):
        expired_id = "load-expired-undeletable"
        docs = [types.SimpleNamespace(
            id=expired_id,
            to_dict=lambda: {"expiry": datetime.now() - timedelta(hours=1)},
        )]

        def bad_doc_for(sid):
            ref = MagicMock()
            ref.delete.side_effect = RuntimeError("delete failed")
            return ref

        with patch.object(main.sessions_ref, "stream", return_value=docs), \
                patch.object(main.sessions_ref, "document", side_effect=bad_doc_for):
            main.load_sessions_from_firestore()  # must not raise

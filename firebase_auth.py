"""Firebase Authentication support for the dashboard login (issue #174).

The dashboard historically accepted a shared TOTP access code at
``POST /authenticate``. Firebase mode adds Google sign-in: the browser
obtains a Firebase ID token, posts it to ``POST /api/auth/session``, and
this module verifies it server-side. Crucially, a valid Firebase token
only proves the caller controls *some* Google account, so verification
is paired with an authorised-operator allowlist. The allowlist is a
comma-separated env var (``DASHBOARD_AUTHORIZED_EMAILS``) sourced from
Google Secret Manager in production — the running app's service account
can read it at startup but cannot modify it, unlike a Firestore doc it
could rewrite.

Mode selection is deliberate: ``DASHBOARD_AUTH_MODE=firebase`` enables
the Firebase path (and disables the TOTP endpoint); anything else keeps
the existing TOTP behaviour. The flag exists so the migration can be
verified live before the TOTP path is deleted.

``firebase_admin`` is imported lazily: the app must keep starting (and
the TOTP path keep working) in environments where the package or
Firebase credentials are absent, e.g. local dev and unit tests.
"""

import os
from typing import Dict, FrozenSet, Mapping, Optional

AUTH_MODE_ENV = "DASHBOARD_AUTH_MODE"
AUTHORIZED_EMAILS_ENV = "DASHBOARD_AUTHORIZED_EMAILS"

#: Public Firebase web-app config env vars (not secrets — they ship to the
#: browser in the login page).
FIREBASE_WEB_CONFIG_ENV = {
    "apiKey": "FIREBASE_API_KEY",
    "authDomain": "FIREBASE_AUTH_DOMAIN",
    "projectId": "FIREBASE_PROJECT_ID",
    "appId": "FIREBASE_APP_ID",
}


class FirebaseNotConfigured(RuntimeError):
    """Firebase Admin SDK unavailable or uninitialised in this environment."""


def auth_mode(env: Optional[Mapping[str, str]] = None) -> str:
    """Return ``"firebase"`` only when explicitly selected, else ``"totp"``."""
    environ = env if env is not None else os.environ
    return "firebase" if (environ.get(AUTH_MODE_ENV) or "").strip().lower() == "firebase" else "totp"


def firebase_mode(env: Optional[Mapping[str, str]] = None) -> bool:
    return auth_mode(env) == "firebase"


def parse_authorized_emails(raw: Optional[str]) -> FrozenSet[str]:
    """Parse the comma-separated operator allowlist.

    Entries are normalised (trimmed, lower-cased); blanks and malformed
    entries without ``@`` are dropped. An empty result is meaningful:
    callers must fail closed rather than admit verified accounts.
    """
    emails = set()
    for entry in (raw or "").split(","):
        email = entry.strip().lower()
        if email and "@" in email:
            emails.add(email)
    return frozenset(emails)


def authorized_emails_from_env(env: Optional[Mapping[str, str]] = None) -> FrozenSet[str]:
    environ = env if env is not None else os.environ
    return parse_authorized_emails(environ.get(AUTHORIZED_EMAILS_ENV, ""))


def claims_email(claims: Mapping) -> str:
    return str(claims.get("email") or "").strip().lower()


def is_authorised(claims: Mapping, allowlist: FrozenSet[str]) -> bool:
    """Whether verified claims belong to an allowlisted operator.

    Requires a present, Google-verified email that is on the allowlist.
    An empty allowlist authorises nobody (fail closed).
    """
    if not allowlist:
        return False
    if claims.get("email_verified") is not True:
        return False
    email = claims_email(claims)
    return bool(email) and email in allowlist


def firebase_web_config(env: Optional[Mapping[str, str]] = None) -> Optional[Dict[str, str]]:
    """Public Firebase web config for the login page, or None if incomplete."""
    environ = env if env is not None else os.environ
    config = {}
    for key, env_var in FIREBASE_WEB_CONFIG_ENV.items():
        value = (environ.get(env_var) or "").strip()
        if not value:
            return None
        config[key] = value
    return config


_auth_module = None


def _load_auth_module():
    """Import and initialise firebase_admin.auth once (ADC credentials)."""
    global _auth_module
    if _auth_module is not None:
        return _auth_module
    try:
        import firebase_admin
        from firebase_admin import auth as firebase_auth_module
    except ImportError as exc:  # pragma: no cover - exercised only without the package
        raise FirebaseNotConfigured("firebase-admin is not installed") from exc
    # NOTE: current firebase_admin has no ``apps`` attribute (removed);
    # get_app() raising ValueError is the supported "not initialised" test.
    try:
        firebase_admin.get_app()
    except ValueError:
        # Pin the project explicitly when configured: token audience checks
        # compare against it, and ADC project detection is one less thing
        # to go wrong on Cloud Run.
        project_id = (
            os.environ.get("FIREBASE_PROJECT_ID")
            or os.environ.get("GOOGLE_CLOUD_PROJECT")
            or ""
        ).strip()
        if project_id:
            firebase_admin.initialize_app(options={"projectId": project_id})
        else:
            firebase_admin.initialize_app()
    _auth_module = firebase_auth_module
    return _auth_module


def verify_id_token(token: str) -> dict:
    """Verify a Firebase ID token, including server-side revocation state.

    Raises FirebaseNotConfigured when the SDK/credentials are unavailable
    and whatever verification error firebase_admin raises for a bad,
    expired, or revoked token (callers answer generically).
    """
    return _load_auth_module().verify_id_token(token, check_revoked=True)


def revoke_refresh_tokens(uid: str) -> None:
    """Revoke all refresh tokens for a user (logout / operator off-boarding)."""
    _load_auth_module().revoke_refresh_tokens(uid)

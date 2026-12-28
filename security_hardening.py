"""Targeted input and transport hardening helpers for the dashboard API.

These helpers close the remaining P0/P2 items in the dashboard security
roadmap without changing the trading posture or the observable shape of
successful responses:

- CORS origins are explicit (never ``*`` together with credentials).
- OpenAPI/Swagger/ReDoc are available in development only.
- Document ids, ticker symbols, month parameters and free-text fields are
  validated before they reach Firestore or a renderer.

Firebase Authentication (the P1 roadmap item, #174) lives in
``firebase_auth.py``; this module keeps the transport/input helpers.
"""

from __future__ import annotations

import os
import re
from typing import Dict, List, Mapping, Optional

from fastapi import HTTPException

def is_production(env=None) -> bool:
    """True if running in production (Cloud Run ``K_SERVICE`` or explicit prod env)."""
    environ = env if env is not None else os.environ
    env_name = environ.get("ENVIRONMENT", "").lower()
    return bool(
        environ.get("K_SERVICE")
        or env_name in ("production", "prod")
        or environ.get("DASHBOARD_STRICT_AUTH", "").lower() in ("1", "true")
    )

DOCUMENT_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,128}$")
TICKER_RE = re.compile(r"^[A-Z0-9.\-]{1,10}$")
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

DEFAULT_ALLOWED_ORIGINS: tuple[str, ...] = (
    "https://trading-dashboard-w2n5czslna-uc.a.run.app",
    "http://localhost:8080",
    "http://127.0.0.1:8080",
)

ORIGINS_ENV = "DASHBOARD_ALLOWED_ORIGINS"


def configured_origins(env: Optional[Mapping[str, str]] = None) -> List[str]:
    """Return explicit CORS origins; never a wildcard when credentials are on.

    ``DASHBOARD_ALLOWED_ORIGINS`` is a comma-separated override for non-default
    deployments. A blank or malformed value falls back to the known first-party
    origins instead of silently opening the API to every site.
    """
    environ = env if env is not None else os.environ
    raw = environ.get(ORIGINS_ENV, "")
    configured = [origin.strip().rstrip("/") for origin in raw.split(",") if origin.strip()]
    if not configured:
        return list(DEFAULT_ALLOWED_ORIGINS)
    if "*" in configured:
        # Credentialed wildcard CORS is a misconfiguration, not a fallback.
        return list(DEFAULT_ALLOWED_ORIGINS)
    return configured


def api_docs_settings(env: Optional[Mapping[str, str]] = None) -> Dict[str, Optional[str]]:
    """Keep interactive API docs in development, disable them in production."""
    if is_production(env):
        return {"docs_url": None, "redoc_url": None, "openapi_url": None}
    return {"docs_url": "/docs", "redoc_url": "/redoc", "openapi_url": "/openapi.json"}


def validate_document_id(value: object, field: str = "id") -> str:
    """Validate a value before it is used as a Firestore document id."""
    if not isinstance(value, str) or not DOCUMENT_ID_RE.fullmatch(value):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid {field}: expected 1-128 letters, digits, '_' or '-'",
        )
    return value


def validate_ticker(value: object) -> str:
    """Normalise and validate a ticker symbol used as a Firestore document id."""
    if not isinstance(value, str):
        raise HTTPException(status_code=400, detail="Invalid ticker symbol")
    symbol = value.strip().upper()
    if not TICKER_RE.fullmatch(symbol):
        raise HTTPException(status_code=400, detail="Invalid ticker symbol")
    return symbol


def validate_month(value: object, field: str = "month") -> str:
    """Validate a ``YYYY-MM`` month parameter used in export filenames."""
    if not isinstance(value, str) or not MONTH_RE.fullmatch(value.strip()):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid {field}: expected YYYY-MM",
        )
    return value.strip()


def clean_text(value: object, *, field: str = "text", max_length: int = 2000) -> str:
    """Bound and sanitise operator free text before persisting or rendering it.

    Control characters (except tab/newline) are stripped so a stored note
    cannot forge log lines or terminal escapes. HTML is intentionally left
    intact: renderers must escape it, and notes are not trusted as markup.
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        raise HTTPException(status_code=400, detail=f"Invalid {field}: expected text")
    cleaned = "".join(
        char for char in value if char in ("\n", "\t") or ord(char) >= 32
    ).strip()
    if len(cleaned) > max_length:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid {field}: exceeds {max_length} characters",
        )
    return cleaned

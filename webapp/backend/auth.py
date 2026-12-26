"""Authentication & session helpers for the FastAPI dashboard backend.

Design guarantees:
- **Public portfolio routes never call auth.**
- **Private dashboard/resume/sync routes fail closed** (``401`` when unauthenticated,
  ``503`` if credentials are not configured on a cloud host such as Render).
- Zero hardcoded default passwords. Credentials resolve in order:
  1. ``DASHBOARD_ADMIN_USER`` + ``DASHBOARD_ADMIN_PASS`` (or ``DASHBOARD_ADMIN_PASS_HASH``
     in ``scrypt$salt_hex$hash_hex`` format) environment variables.
  2. Local ``state/dashboard_auth.json`` (only when present on disk; never committed).
- Signed session cookies use HMAC-SHA256 with constant-time verification,
  ``HttpOnly``, ``SameSite=Lax``, and ``Secure`` automatically over HTTPS.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request, status

SESSION_COOKIE_NAME = "jobtool_session"
SESSION_TTL_SECONDS = 60 * 60 * 24 * 7  # 7 days

APP_ROOT = Path(__file__).resolve().parents[2]
LOCAL_AUTH_FILE = APP_ROOT / "state" / "dashboard_auth.json"
LOCAL_SECRET_FILE = APP_ROOT / "state" / "dashboard_session.secret"


def hash_password_scrypt(password: str, *, salt_hex: str | None = None) -> str:
    """Hash a password with stdlib ``hashlib.scrypt`` (no native wheel pain)."""
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${dk.hex()}"


def verify_password(password: str, *, expected_plain: str = "", expected_hash: str = "") -> bool:
    if expected_hash and expected_hash.startswith("scrypt$"):
        parts = expected_hash.split("$")
        if len(parts) == 3:
            try:
                computed = hash_password_scrypt(password, salt_hex=parts[1])
                return hmac.compare_digest(computed, expected_hash)
            except Exception:
                return False
        return False
    if expected_plain:
        return hmac.compare_digest(password.encode("utf-8"), expected_plain.encode("utf-8"))
    return False


def get_session_secret() -> bytes:
    env_sec = (os.environ.get("DASHBOARD_SESSION_SECRET") or "").strip()
    if env_sec:
        return env_sec.encode("utf-8")
    if LOCAL_SECRET_FILE.is_file():
        raw = LOCAL_SECRET_FILE.read_text(encoding="utf-8").strip()
        if raw:
            return raw.encode("utf-8")
    # Local fallback: persist once under state/ (ignored by git).
    LOCAL_SECRET_FILE.parent.mkdir(parents=True, exist_ok=True)
    generated = secrets.token_hex(32)
    LOCAL_SECRET_FILE.write_text(generated, encoding="utf-8")
    return generated.encode("utf-8")


def load_admin_credentials() -> tuple[str, str, str] | None:
    """Return ``(username, plain_password, scrypt_hash)`` or ``None`` if unset."""
    env_user = (os.environ.get("DASHBOARD_ADMIN_USER") or os.environ.get("DASHBOARD_AUTH_USER") or "").strip()
    env_hash = (os.environ.get("DASHBOARD_ADMIN_PASS_HASH") or "").strip()
    env_pass = os.environ.get("DASHBOARD_ADMIN_PASS") or os.environ.get("DASHBOARD_AUTH_PASS") or ""
    if env_hash or env_pass:
        return (env_user or "chaitanya", env_pass, env_hash)
    if LOCAL_AUTH_FILE.is_file():
        try:
            raw = json.loads(LOCAL_AUTH_FILE.read_text(encoding="utf-8"))
            u = str(raw.get("username") or "").strip()
            p = str(raw.get("password") or "")
            if u and p:
                return (u, p, "")
        except Exception:
            return None
    return None


def is_auth_configured() -> bool:
    return load_admin_credentials() is not None


def verify_admin_login(username: str, password: str) -> str | None:
    creds = load_admin_credentials()
    if creds is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Dashboard authentication is not configured. Set DASHBOARD_ADMIN_USER and DASHBOARD_ADMIN_PASS.",
        )
    exp_user, exp_plain, exp_hash = creds
    user_ok = hmac.compare_digest((username or "").strip().encode("utf-8"), exp_user.encode("utf-8"))
    pass_ok = verify_password(password or "", expected_plain=exp_plain, expected_hash=exp_hash)
    if user_ok and pass_ok:
        return exp_user
    return None


def create_session_token(username: str, *, ttl_seconds: int = SESSION_TTL_SECONDS) -> str:
    payload = {"u": username, "exp": int(time.time()) + int(ttl_seconds)}
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(get_session_secret(), b64.encode("ascii"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"{b64}.{sig_b64}"


def parse_session_token(token: str) -> dict[str, Any] | None:
    if not token or "." not in token:
        return None
    b64, sig_b64 = token.split(".", 1)
    expected_sig = hmac.new(get_session_secret(), b64.encode("ascii"), hashlib.sha256).digest()
    expected_b64 = base64.urlsafe_b64encode(expected_sig).decode("ascii").rstrip("=")
    if not hmac.compare_digest(sig_b64, expected_b64):
        return None
    try:
        padded = b64 + "=" * (-len(b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        if not payload.get("u"):
            return None
        return payload
    except Exception:
        return None


def get_current_user(request: Request) -> str | None:
    token = request.cookies.get(SESSION_COOKIE_NAME) or ""
    parsed = parse_session_token(token)
    if not parsed:
        return None
    return str(parsed["u"])


def require_auth(request: Request) -> str:
    user = get_current_user(request)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
        )
    return user


def is_https_request(request: Request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return proto == "https" or request.url.scheme == "https"


def verify_sync_token(request: Request) -> bool:
    """Constant-time bearer token check for remote snapshot pushes (``POST /api/sync``)."""
    expected = (os.environ.get("DASHBOARD_SYNC_TOKEN") or "").strip()
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Remote sync is not configured (set DASHBOARD_SYNC_TOKEN).",
        )
    auth_hdr = request.headers.get("authorization") or ""
    if not auth_hdr.lower().startswith("bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing bearer token.")
    provided = auth_hdr[7:].strip()
    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid sync token.")
    return True

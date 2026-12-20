"""Signed session cookies, CSRF tokens, and FastAPI auth dependencies.

Uses HMAC-SHA256 timestamped tokens signed with ``settings.secret_key`` — no
external dependencies beyond the standard library and FastAPI.
"""

import base64
import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from herald.config import HeraldSettings
from herald.db.models import User, UserRole

SESSION_COOKIE_NAME = "herald_session"
SESSION_MAX_AGE_SECONDS = 60 * 60 * 12  # 12 hours
CSRF_TOKEN_BYTES = 32

_ROLE_ORDER = {UserRole.VIEWER: 0, UserRole.SENDER: 1, UserRole.ADMIN: 2}


def _sign(payload: bytes, secret_key: str, purpose: bytes) -> str:
    return hmac.new(secret_key.encode("utf-8"), purpose + payload, hashlib.sha256).hexdigest()


def encode_session(
    user_id: str,
    secret_key: str,
    now: int | None = None,
    auth_method: str | None = None,
) -> str:
    """Encode a signed, timestamped session token for a user id."""
    issued = int(time.time()) if now is None else now
    claims: dict[str, object] = {"sub": user_id, "iat": issued}
    if auth_method is not None:
        claims["amr"] = auth_method
    body = json.dumps(claims, separators=(",", ":")).encode()
    payload = base64.urlsafe_b64encode(body).decode().rstrip("=")
    signature = _sign(payload.encode(), secret_key, b"herald-session-v1")
    return f"{payload}.{signature}"


def _decode_session_payload(
    token: str,
    secret_key: str,
    max_age_seconds: int = SESSION_MAX_AGE_SECONDS,
    now: int | None = None,
) -> dict[str, object] | None:
    try:
        payload, signature = token.split(".", 1)
    except ValueError:
        return None
    expected = _sign(payload.encode(), secret_key, b"herald-session-v1")
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        padded = payload + "=" * (-len(payload) % 4)
        body = json.loads(base64.urlsafe_b64decode(padded))
        issued = int(body["iat"])
        str(body["sub"])
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None
    current = int(time.time()) if now is None else now
    if current - issued > max_age_seconds or issued > current + 60:
        return None
    if not isinstance(body, dict):
        return None
    return body


def decode_session(
    token: str,
    secret_key: str,
    max_age_seconds: int = SESSION_MAX_AGE_SECONDS,
    now: int | None = None,
) -> str | None:
    """Decode a session token, returning the user id or None if invalid/expired."""
    body = _decode_session_payload(token, secret_key, max_age_seconds, now)
    return str(body["sub"]) if body is not None else None


def decode_session_auth_method(token: str, secret_key: str) -> str | None:
    """Return the authentication method recorded when the session was issued."""
    body = _decode_session_payload(token, secret_key)
    method = body.get("amr") if body is not None else None
    return str(method) if isinstance(method, str) else None


def generate_csrf_token() -> str:
    return secrets.token_urlsafe(CSRF_TOKEN_BYTES)


def verify_csrf_token(provided: str | None, expected: str | None) -> bool:
    """Constant-time CSRF comparison; missing tokens always fail."""
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided, expected)


@dataclass(frozen=True)
class AuthContext:
    """Resolved authentication context for a request."""

    user: User
    settings: HeraldSettings


def _get_db_session(request: Request) -> Session | None:
    factory = getattr(request.app.state, "session_factory", None)
    if factory is None:
        return None
    session: Session = factory()
    return session


def get_current_user(request: Request) -> User:
    """FastAPI dependency resolving the signed session cookie to an active user."""
    settings: HeraldSettings = request.app.state.settings
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="not authenticated")
    user_id = decode_session(token, settings.secret_key)
    if user_id is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="invalid or expired session")
    session = _get_db_session(request)
    if session is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, detail="database session factory unavailable"
        )
    try:
        user = session.execute(select(User).where(User.id == user_id)).scalar_one_or_none()
    finally:
        session.close()
    if user is None or not user.is_active:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="user not found or inactive")
    return user


def require_role(minimum_role: UserRole) -> Callable[[User], User]:
    """Dependency factory enforcing a minimum role, fail-closed on unknown roles."""

    def dependency(user: Annotated[User, Depends(get_current_user)]) -> User:
        user_rank = _ROLE_ORDER.get(user.role)
        required_rank = _ROLE_ORDER.get(minimum_role)
        if user_rank is None or required_rank is None or user_rank < required_rank:
            raise HTTPException(status.HTTP_403_FORBIDDEN, detail="insufficient role")
        return user

    return dependency

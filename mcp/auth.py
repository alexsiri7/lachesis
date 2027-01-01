"""Bearer token auth for the Lachesis MCP server.

Single-user: token must be a valid HS256 JWT whose 'email' claim matches
ALLOWED_EMAIL. The resolved user_id is stored in a ContextVar populated
by the ASGI middleware in main.py.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from contextvars import ContextVar
from typing import Any

import jwt

from settings import email_allowed, settings

# Tokens carrying this audience belong to the browser web view; callers that do
# not request it (such as the MCP bearer middleware) refuse them automatically.
WEB_AUDIENCE = "lachesis-web"

current_user_id: ContextVar[str] = ContextVar("current_user_id")
# default=None because lachesis_uid is conditionally set — consumers must handle None
current_db_user_id: ContextVar[str | None] = ContextVar("current_db_user_id", default=None)
# True when this request authenticated with a factory token rather than a Google sign-in.
via_factory_token: ContextVar[bool] = ContextVar("via_factory_token", default=False)

_LOG_KEY = secrets.token_bytes(32)


def log_id(value: str) -> str:
    """Return a short process-local HMAC tag so emails and Google IDs never reach logs."""
    return hmac.new(_LOG_KEY, value.encode(), hashlib.sha256).hexdigest()[:12]


def _claims(
    token: str, *, verify_exp: bool = True, audience: str | None = None
) -> dict[str, Any] | None:
    if not settings.secret_key:
        return None
    # Allow minor clock skew on iat (matching python-jose), so valid tokens pass.
    options: Any = {"verify_exp": verify_exp, "verify_iat": False}
    try:
        try:
            return jwt.decode(
                token,
                settings.secret_key,
                algorithms=["HS256"],
                options=options,
                audience=audience,
            )
        except jwt.MissingRequiredClaimError as exc:
            if exc.claim != "aud":
                raise
            # A token with no audience is accepted even where one is requested,
            # so web sessions issued before audiences existed keep working.
            return jwt.decode(token, settings.secret_key, algorithms=["HS256"], options=options)
    except jwt.PyJWTError:
        return None


def _decode_jwt(
    token: str, verify_exp: bool = True, audience: str | None = None
) -> tuple[str, str, str | None] | None:
    payload = _claims(token, verify_exp=verify_exp, audience=audience)
    if payload is None:
        return None
    sub = payload.get("sub")
    if not sub:
        return None
    email = payload.get("email")
    if not email_allowed(email):
        return None
    lachesis_uid = payload.get("lachesis_uid")
    return str(sub), email, (str(lachesis_uid) if lachesis_uid else None)


def resolve_user_id_from_jwt(
    token: str, audience: str | None = None
) -> tuple[str, str, str | None] | None:
    """Decode HS256 JWT signed with settings.secret_key.

    Returns ``(google_sub, email, lachesis_uid | None)`` if valid AND email
    matches ALLOWED_EMAIL, else ``None``.
    """
    return _decode_jwt(token, audience=audience)


def decode_jwt_ignoring_expiry(
    token: str, audience: str | None = None
) -> tuple[str, str, str | None] | None:
    """Like resolve_user_id_from_jwt but skips expiry validation.

    Used to extract user identity from an expired access token so the middleware
    can attempt a proactive refresh using a stored Lachesis refresh token.
    Returns (google_sub, email, lachesis_uid) or None if otherwise invalid.
    """
    return _decode_jwt(token, verify_exp=False, audience=audience)


def session_id_of(token: str, audience: str | None = None) -> str | None:
    """The ``sid`` claim of a correctly signed token, expired or not; None without one."""
    payload = _claims(token, verify_exp=False, audience=audience)
    sid = payload.get("sid") if payload else None
    return str(sid) if sid else None

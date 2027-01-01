"""OAuth 2.1 endpoints for the Lachesis MCP server.

Implements the MCP Authorization spec
(https://modelcontextprotocol.io/specification/draft/basic/authorization):

  - GET  /.well-known/oauth-protected-resource     (RFC 9728)
  - GET  /.well-known/oauth-authorization-server   (RFC 8414)
  - POST /oauth/register                            (RFC 7591)
  - GET  /oauth/authorize  → 302 to the Lachesis consent page
  - GET  /oauth/consent     names the client and where the code will go
  - POST /oauth/authorize/approve → 302 to Google consent screen
  - GET  /oauth/callback   ← Google redirects back with auth code
  - POST /oauth/token      → issues HS256 JWT (and refresh token)

Routes are registered as ``@mcp.custom_route()`` on the FastMCP instance via
``register_routes(mcp_obj)`` — invoked from ``main.py`` after the FastMCP
instance is constructed (avoids circular imports).
"""

from __future__ import annotations

import base64
import hashlib
import html
import logging
import re
import secrets
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, NotRequired, TypedDict, cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
import jwt
from mcp.server.fastmcp import FastMCP
from starlette.exceptions import HTTPException
from starlette.middleware.body_limit import RequestBodyLimitMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import request_response
from starlette.types import ASGIApp

# db is imported at module level so a missing sqlalchemy/psycopg2 package
# fails at startup rather than silently at login time.
import db as _db
from auth import log_id
from oauth_state import (
    auth_codes,
    cleanup_and_pop,
    cleanup_and_store,
)
from settings import email_allowed, settings

logger = logging.getLogger(__name__)

AUTH_CODE_TTL_SECONDS = 60 * 10  # 10 minutes
SESSION_TTL_SECONDS = 60 * 10  # 10 minutes
JWT_EXPIRY_SECONDS = 60 * 60 * 24 * 7  # 7 days
REFRESH_TOKEN_TTL_SECONDS = 60 * 60 * 24 * 30  # 30 days
UNUSED_CLIENT_TTL_SECONDS = 60 * 60 * 24 * 7  # 7 days
REFRESH_REUSE_GRACE_SECONDS = 60
REFRESH_AUDIENCE = "lachesis-refresh"

MAX_REDIRECT_URIS = 5
MAX_REDIRECT_URI_CHARS = 2000
MAX_FLOW_CHARS = 8000
MAX_BODY_BYTES = 16 * 1024
# Process-local key so anonymous flow tokens cannot be used to test SECRET_KEY offline.
_FLOW_KEY = secrets.token_bytes(32)
# Ties a consent page, and the approval given on it, to the browser it was shown in.
CONSENT_COOKIE = "lachesis_oauth_flow"
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
_OAUTH_ERROR_RE = re.compile(r"[a-z_]{1,64}")


class _Flow(TypedDict):
    client_state: str
    redirect_uri: str
    code_challenge: str
    code_challenge_method: str
    client_id: str
    scope: str
    exp: int
    approved_by: NotRequired[str]


_CONSENT_PAGE = """<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Lachesis: allow access?</title>
<style>body{{font:1rem system-ui;max-width:32rem;margin:3rem auto;padding:0 1rem}}
strong{{font-size:1.5rem;overflow-wrap:anywhere}}button{{font:inherit;padding:.5rem 1.5rem}}</style>
<h1>Allow access to Lachesis?</h1>
<p>An application calling itself</p>
<p><strong>{client_name}</strong></p>
<p>asks for full access to your Lachesis account. Access will be sent to</p>
<p><strong>{host}</strong></p>
<p>Approve only if you have just started connecting this application yourself.</p>
<form method="post" action="/oauth/authorize/approve">
<input type="hidden" name="flow_key" value="{flow_key}">
<input type="hidden" name="csrf" value="{csrf}">
<button name="decision" value="approve">Approve</button>
<button name="decision" value="deny">Deny</button>
</form>
</html>
"""


def _is_web_uri(uri: object) -> bool:
    """Whether *uri* is a plain http(s) URL that every parser reads the same host from."""
    if not isinstance(uri, str) or len(uri) > MAX_REDIRECT_URI_CHARS:
        return False
    if not uri.isascii() or not uri.isprintable() or any(c in uri for c in " \\#"):
        return False
    try:
        parts = urlsplit(uri)
        _ = parts.port  # raises ValueError when the port is not a number
    except ValueError:
        return False
    return (
        parts.scheme in ("http", "https")
        and "@" not in parts.netloc
        and re.fullmatch(r"[a-z0-9._:-]+", parts.hostname or "") is not None
    )


def _may_receive_code(uri: str) -> bool:
    """Whether an authorization code may be sent to *uri*: https (to a listed host when
    OAUTH_ALLOWED_REDIRECT_HOSTS is set), or http on this machine.
    """
    if not _is_web_uri(uri):
        return False
    parts = urlsplit(uri)
    if parts.hostname in _LOOPBACK_HOSTS:
        return True
    listed = settings.oauth_allowed_redirect_hosts.split(",")
    allowed = {host.strip().lower() for host in listed if host.strip()}
    return parts.scheme == "https" and (not allowed or parts.hostname in allowed)


def _with_query(uri: str, params: dict[str, str]) -> str:
    """*uri* with *params* added to whatever query it already has."""
    parts = urlsplit(uri)
    query = parse_qsl(parts.query, keep_blank_values=True) + list(params.items())
    return urlunsplit(parts._replace(query=urlencode(query)))


def _same(given: str, expected: str | None) -> bool:
    return bool(expected) and secrets.compare_digest(given.encode(), str(expected).encode())


def _sign_flow(flow: _Flow) -> str:
    """Sign *flow* as a short-lived HS256 token scoped to OAuth flow state."""
    return str(jwt.encode(cast(dict[str, Any], flow), _FLOW_KEY, algorithm="HS256"))


def _pending_flow(flow_key: str) -> _Flow:
    """Decode and validate the signed authorization flow in *flow_key*."""
    try:
        flow = jwt.decode(
            flow_key,
            _FLOW_KEY,
            algorithms=["HS256"],
            options={"require": ["exp"]},
        )
    except jwt.PyJWTError:
        raise HTTPException(status_code=400, detail="Invalid or expired state") from None
    if not _may_receive_code(flow["redirect_uri"]):
        raise HTTPException(status_code=400, detail="redirect_uri is not allowed")
    return cast(_Flow, flow)


def _browser_hash(cookie: str) -> str:
    """SHA-256 hex digest of the consent cookie so the raw secret never enters a URL."""
    return hashlib.sha256(cookie.encode()).hexdigest()


def _limited(handler: Callable[[Request], Awaitable[Response]]) -> ASGIApp:
    """Enforce ``MAX_BODY_BYTES`` on *handler* before it reads the request body."""
    return RequestBodyLimitMiddleware(request_response(handler), MAX_BODY_BYTES)


def _base_url() -> str:
    """Public base URL of the MCP server (no trailing slash). Raises 501 if unset."""
    if not settings.mcp_base_url:
        raise HTTPException(status_code=501, detail="MCP_BASE_URL not configured")
    return settings.mcp_base_url.rstrip("/")


def create_jwt(
    user_id: str,
    email: str | None,
    lachesis_uid: str | None = None,
    *,
    sid: str | None = None,
    audience: str | None = None,
) -> str:
    """Mint an HS256 JWT signed with ``settings.secret_key``.

    If *lachesis_uid* is provided it is embedded as the ``lachesis_uid`` claim.
    *sid* ties the token to the refresh token or web session issued with it; only
    a token carrying one without *audience* is refreshed automatically once expired.
    If *audience* is provided it is embedded as the ``aud`` claim, restricting the
    token to callers that expect that audience.
    """
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "sub": user_id,
        "iat": int(now.timestamp()),
        "exp": int(now.timestamp()) + JWT_EXPIRY_SECONDS,
    }
    if email:
        payload["email"] = email
    if lachesis_uid:
        payload["lachesis_uid"] = lachesis_uid
    if sid:
        payload["sid"] = sid
    if audience:
        payload["aud"] = audience
    return str(jwt.encode(payload, settings.secret_key, algorithm="HS256"))


def google_authorize_url(redirect_uri: str, state: str, *, offline: bool) -> str:
    """URL to Google's OAuth consent screen.

    *offline* requests a refresh-capable grant (``access_type=offline,
    prompt=consent``), needed by the MCP authorization-code flow; the
    cookie-session web login only needs ``prompt=select_account``.
    """
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid email",
        "state": state,
    }
    if offline:
        params["access_type"] = "offline"
        params["prompt"] = "consent"
    else:
        params["prompt"] = "select_account"
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params)


def _pkce_s256(verifier: str) -> str:
    """Compute ``BASE64URL(SHA256(verifier))`` with no padding (RFC 7636 §4.6)."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _issue_token_response(
    user_id: str,
    email: str | None,
    client_id: str,
    scope: str,
    lachesis_uid: str | None = None,
    *,
    grant: str | None = None,
    prev_sid: str | None = None,
    replaces: str | None = None,
) -> JSONResponse:
    """RFC 6749 token response with a fresh access_token + rotated refresh_token.

    *lachesis_uid* is forwarded into the JWT if present. When *replaces* is given,
    that refresh token is rotated atomically instead of inserting a standalone row.
    """
    if not settings.secret_key:
        raise HTTPException(status_code=501, detail="SECRET_KEY not configured")

    grant = grant or secrets.token_urlsafe(16)
    new_sid = secrets.token_urlsafe(16)
    access_token = create_jwt(user_id, email, lachesis_uid, sid=new_sid)
    expires_at = datetime.now(UTC) + timedelta(seconds=REFRESH_TOKEN_TTL_SECONDS)
    refresh_token = str(
        jwt.encode(
            {
                "sub": user_id,
                "grant": grant,
                "sid": new_sid,
                "jti": secrets.token_urlsafe(32),
                "aud": REFRESH_AUDIENCE,
                "exp": int(expires_at.timestamp()),
            },
            settings.secret_key,
            algorithm="HS256",
        )
    )
    data: dict[str, Any] = {
        "user_id": user_id,
        "email": email,
        "lachesis_uid": lachesis_uid,
        "client_id": client_id,
        "scope": scope,
        "grant": grant,
        "sid": new_sid,
    }
    if prev_sid:
        data["prev_sid"] = prev_sid
    if replaces is None:
        _db.upsert_refresh_token(refresh_token, data, expires_at)
    elif not _db.rotate_refresh_token(replaces, refresh_token, data, expires_at):
        raise HTTPException(status_code=400, detail="Invalid or expired refresh_token")
    return JSONResponse(
        {
            "access_token": access_token,
            "token_type": "bearer",
            "expires_in": JWT_EXPIRY_SECONDS,
            "refresh_token": refresh_token,
            "scope": scope,
        }
    )


def _revoke_if_reused(refresh_token: str) -> None:
    """Revoke the active grant if *refresh_token* is a valid signed spent token.

    An immediate predecessor presented within ``REFRESH_REUSE_GRACE_SECONDS`` of
    the latest rotation is tolerated so ordinary client retries do not revoke
    the session.
    """
    try:
        claims = jwt.decode(
            refresh_token,
            settings.secret_key,
            algorithms=["HS256"],
            audience=REFRESH_AUDIENCE,
            options={"require": ["exp", "sub", "grant", "sid"]},
        )
    except jwt.PyJWTError:
        return
    if _db.revoke_refresh_grant(
        claims["sub"], claims["grant"], claims["sid"], REFRESH_REUSE_GRACE_SECONDS
    ):
        logger.warning("MCP OAuth: spent refresh token presented; session revoked")


async def exchange_google_code(code: str, redirect_uri: str) -> dict[str, Any] | None:
    """Exchange a Google auth code for tokens. Returns {id, email} or None."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as http:
            resp = await http.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "code": code,
                    "client_id": settings.google_client_id,
                    "client_secret": settings.google_client_secret,
                    "redirect_uri": redirect_uri,
                    "grant_type": "authorization_code",
                },
            )
        if resp.status_code != 200:
            try:
                err_body = resp.json()
                logger.warning(
                    "MCP OAuth: Google token exchange returned %s: %s — %s",
                    resp.status_code,
                    err_body.get("error", "unknown"),
                    err_body.get("error_description", ""),
                )
            except ValueError:
                logger.warning(
                    "MCP OAuth: Google token exchange returned %s (non-JSON body)", resp.status_code
                )
            return None
        payload = resp.json()
    except httpx.HTTPError as exc:
        logger.warning("MCP OAuth: Google token exchange failed: %s", exc)
        return None
    except ValueError as exc:
        logger.warning("MCP OAuth: Google token exchange returned non-JSON: %s", exc)
        return None
    # Decode id_token to get email without another round-trip
    id_token_raw = payload.get("id_token", "")
    if not id_token_raw:
        logger.warning("MCP OAuth: no id_token in Google response")
        return None
    try:
        # Decode without verification — we just exchanged the code server-side
        claims = jwt.decode(id_token_raw, options={"verify_signature": False})
    except jwt.PyJWTError as exc:
        logger.warning("MCP OAuth: failed to decode id_token: %s", exc)
        return None
    email = claims.get("email")
    user_id = claims.get("sub")
    email_verified = claims.get("email_verified")
    if not email or not user_id:
        logger.warning("MCP OAuth: missing email or sub in id_token claims")
        return None
    if not email_verified:
        logger.warning("MCP OAuth: email not verified by Google for account=%s", log_id(email))
        return None
    if not email_allowed(email):
        logger.warning("MCP OAuth: rejected sign-in (not in allowlist) account=%s", log_id(email))
        return None
    return {"id": user_id, "email": email}


def register_routes(mcp_obj: FastMCP) -> None:
    """Register all OAuth + discovery routes on the given FastMCP instance.

    Called from ``main.py`` after ``mcp = FastMCP(...)`` is constructed. Using
    a function (rather than module-level decorators) avoids the ``main → oauth
    → main`` circular import that would otherwise occur.
    """

    # -----------------------------------------------------------------------
    # RFC 9728: Protected Resource Metadata
    # -----------------------------------------------------------------------
    @mcp_obj.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])  # type: ignore[untyped-decorator]
    async def protected_resource_metadata(_request: Request) -> Response:
        base = _base_url()
        return JSONResponse(
            {
                "resource": f"{base}/mcp",
                "authorization_servers": [base],
                "scopes_supported": ["mcp"],
                "bearer_methods_supported": ["header"],
            }
        )

    # -----------------------------------------------------------------------
    # RFC 8414: Authorization Server Metadata
    # -----------------------------------------------------------------------
    @mcp_obj.custom_route("/.well-known/oauth-authorization-server", methods=["GET"])  # type: ignore[untyped-decorator]
    async def authorization_server_metadata(_request: Request) -> Response:
        base = _base_url()
        return JSONResponse(
            {
                "issuer": base,
                "authorization_endpoint": f"{base}/oauth/authorize",
                "token_endpoint": f"{base}/oauth/token",
                "registration_endpoint": f"{base}/oauth/register",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none"],
                "scopes_supported": ["mcp"],
            }
        )

    # -----------------------------------------------------------------------
    # RFC 7591: Dynamic Client Registration
    # -----------------------------------------------------------------------
    async def oauth_register(request: Request) -> Response:
        try:
            body = await request.json()
        except (ValueError, RecursionError):
            body = {}
        if not isinstance(body, dict):
            body = {}

        redirect_uris = body.get("redirect_uris")
        if (
            not isinstance(redirect_uris, list)
            or not 1 <= len(redirect_uris) <= MAX_REDIRECT_URIS
            or not all(_is_web_uri(uri) for uri in redirect_uris)
        ):
            return JSONResponse({"error": "invalid_redirect_uri"}, status_code=400)

        client_id = uuid.uuid4().hex
        client_secret = secrets.token_urlsafe(32)
        client = {
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uris": redirect_uris,
            "client_name": str(body.get("client_name", ""))[:100],
            "grant_types": body.get("grant_types", ["authorization_code"]),
            "response_types": body.get("response_types", ["code"]),
            "token_endpoint_auth_method": body.get(
                "token_endpoint_auth_method", "client_secret_post"
            ),
            "scope": body.get("scope", "mcp"),
        }
        _db.upsert_oauth_client(client_id, client)
        logger.info(
            "MCP OAuth: registered client %s (%s)",
            client_id,
            client["client_name"],
        )
        return JSONResponse(client, status_code=201)

    # -----------------------------------------------------------------------
    # Authorization endpoint — redirects to the Lachesis consent page
    # -----------------------------------------------------------------------
    @mcp_obj.custom_route("/oauth/authorize", methods=["GET"])  # type: ignore[untyped-decorator]
    async def oauth_authorize(request: Request) -> Response:
        if not settings.secret_key:
            raise HTTPException(status_code=501, detail="SECRET_KEY not configured")
        if not settings.google_client_id:
            raise HTTPException(status_code=501, detail="GOOGLE_CLIENT_ID not configured")
        if not settings.google_client_secret:
            raise HTTPException(status_code=501, detail="GOOGLE_CLIENT_SECRET not configured")

        qp = request.query_params
        client_id = qp.get("client_id", "")
        redirect_uri = qp.get("redirect_uri", "")
        client_state = qp.get("state", "")
        code_challenge = qp.get("code_challenge", "")
        code_challenge_method = qp.get("code_challenge_method", "S256")
        scope = qp.get("scope", "mcp")
        response_type = qp.get("response_type", "code")

        if response_type != "code":
            raise HTTPException(status_code=400, detail="Only response_type=code is supported")
        if code_challenge_method != "S256":
            raise HTTPException(
                status_code=400,
                detail="Only code_challenge_method=S256 is supported",
            )
        if not redirect_uri:
            raise HTTPException(status_code=400, detail="redirect_uri is required")
        if not code_challenge:
            raise HTTPException(
                status_code=400, detail="code_challenge is required (PKCE required)"
            )
        registered = _db.get_oauth_client(client_id)
        if not registered:
            raise HTTPException(
                status_code=400,
                detail="Unknown client_id — register first via POST /oauth/register",
            )
        if redirect_uri not in registered.get("redirect_uris", []):
            raise HTTPException(
                status_code=400, detail="redirect_uri not registered for this client"
            )

        flow_key = _sign_flow(
            {
                "client_state": client_state,
                "redirect_uri": redirect_uri,
                "code_challenge": code_challenge,
                "code_challenge_method": code_challenge_method,
                "client_id": client_id,
                "scope": scope,
                "exp": int(datetime.now(UTC).timestamp()) + SESSION_TTL_SECONDS,
            }
        )
        if len(flow_key) > MAX_FLOW_CHARS:
            raise HTTPException(status_code=400, detail="Authorization request is too long")
        logger.info(
            "MCP OAuth: authorize → consent page for client %s",
            client_id,
        )
        consent_url = f"{_base_url()}/oauth/consent?{urlencode({'flow_key': flow_key})}"
        return RedirectResponse(url=consent_url, status_code=302)

    # -----------------------------------------------------------------------
    # Consent — Google's screen names only Lachesis, so this one names the client
    # -----------------------------------------------------------------------
    @mcp_obj.custom_route("/oauth/consent", methods=["GET"])  # type: ignore[untyped-decorator]
    async def oauth_consent(request: Request) -> Response:
        flow_key = request.query_params.get("flow_key", "")
        session = _pending_flow(flow_key)
        client = _db.get_oauth_client(session["client_id"]) or {}
        csrf = secrets.token_urlsafe(32)
        page = _CONSENT_PAGE.format(
            client_name=html.escape(str(client.get("client_name") or "(unnamed)")),
            host=html.escape(urlsplit(session["redirect_uri"]).hostname or ""),
            flow_key=html.escape(flow_key),
            csrf=csrf,
        )
        response = HTMLResponse(
            page,
            headers={
                # No form-action: browsers apply it to the redirect to Google too.
                "Content-Security-Policy": (
                    "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"
                ),
                "X-Frame-Options": "DENY",
                "Cache-Control": "no-store",
            },
        )
        response.set_cookie(
            CONSENT_COOKIE,
            csrf,
            max_age=SESSION_TTL_SECONDS,
            path="/oauth/",
            httponly=True,
            samesite="lax",
            secure=settings.mcp_base_url.startswith("https"),
        )
        return response

    async def oauth_approve(request: Request) -> Response:
        form = await request.form()
        flow_key = str(form.get("flow_key", ""))
        csrf = str(form.get("csrf", ""))
        session = _pending_flow(flow_key)
        cookie = request.cookies.get(CONSENT_COOKIE, "")
        if not _same(csrf, cookie):
            raise HTTPException(status_code=400, detail="Consent could not be verified")

        if form.get("decision") != "approve":
            denied = {"error": "access_denied", "state": session["client_state"]}
            return RedirectResponse(_with_query(session["redirect_uri"], denied), status_code=302)

        session["approved_by"] = _browser_hash(cookie)
        state = _sign_flow(session)
        google_url = google_authorize_url(f"{_base_url()}/oauth/callback", state, offline=True)
        return RedirectResponse(url=google_url, status_code=302)

    # -----------------------------------------------------------------------
    # OAuth callback — Google redirects here after user consent
    # -----------------------------------------------------------------------
    @mcp_obj.custom_route("/oauth/callback", methods=["GET"])  # type: ignore[untyped-decorator]
    async def oauth_callback(request: Request) -> Response:
        qp = request.query_params
        code = qp.get("code", "")
        state = qp.get("state", "")
        error = qp.get("error", "")

        if error:
            logger.warning("MCP OAuth: Google returned error=%r", error[:100])
            detail = (
                f"Google OAuth error: {error}"
                if _OAUTH_ERROR_RE.fullmatch(error)
                else "Google OAuth error"
            )
            raise HTTPException(status_code=400, detail=detail)
        if not code or not state:
            raise HTTPException(status_code=400, detail="code and state required")

        # Anyone can start a flow and build the Google URL for it, so the browser Google
        # sends back must be the one that approved it on the consent page.
        session = _pending_flow(state)
        browser = _browser_hash(request.cookies.get(CONSENT_COOKIE, ""))
        if not _same(browser, session.get("approved_by")):
            raise HTTPException(status_code=400, detail="Consent could not be verified")

        callback_uri = f"{_base_url()}/oauth/callback"
        user_data = await exchange_google_code(code, callback_uri)
        if user_data is None:
            raise HTTPException(
                status_code=403,
                detail="Google token exchange or email verification failed",
            )

        user_id = user_data["id"]
        email = user_data["email"]

        # Upsert user into Supabase, capture DB UUID for JWT
        lachesis_uid: str | None = None
        try:
            db_user = _db.upsert_user(user_id, email)
            lachesis_uid = str(db_user["id"])
            logger.info("MCP OAuth: upserted lachesis_user id=%s", lachesis_uid)
        except Exception as exc:
            logger.warning(
                "MCP OAuth: upsert_user failed for account=%s: %s",
                log_id(user_id),
                exc,
                exc_info=True,  # full traceback for post-hoc diagnosis
            )
            # Non-fatal: proceed without lachesis_uid; JWT will lack the claim

        lachesis_auth_code = secrets.token_urlsafe(32)
        cleanup_and_store(
            auth_codes,
            lachesis_auth_code,
            {
                "user_id": str(user_id),
                "email": email,
                "lachesis_uid": lachesis_uid,
                "code_challenge": session["code_challenge"],
                "code_challenge_method": session["code_challenge_method"],
                "redirect_uri": session["redirect_uri"],
                "scope": session.get("scope", "mcp"),
                "client_id": session["client_id"],
                "expires_at": datetime.now(UTC) + timedelta(seconds=AUTH_CODE_TTL_SECONDS),
            },
        )

        params = {"code": lachesis_auth_code, "state": session["client_state"]}
        redirect_url = _with_query(session["redirect_uri"], params)
        logger.info(
            "MCP OAuth: callback complete for client %s → %s",
            session["client_id"],
            session["redirect_uri"],
        )
        return RedirectResponse(url=redirect_url, status_code=302)

    # -----------------------------------------------------------------------
    # Token endpoint
    # -----------------------------------------------------------------------
    async def oauth_token(request: Request) -> Response:
        if not settings.secret_key:
            raise HTTPException(status_code=501, detail="SECRET_KEY not configured")

        form = await request.form()
        grant_type = str(form.get("grant_type", ""))

        if grant_type == "refresh_token":
            refresh_token = str(form.get("refresh_token", ""))
            if not refresh_token:
                raise HTTPException(status_code=400, detail="refresh_token is required")
            session = _db.get_refresh_token(refresh_token)
            if not session:
                _revoke_if_reused(refresh_token)
                raise HTTPException(status_code=400, detail="Invalid or expired refresh_token")
            if not email_allowed(session.get("email")):
                raise HTTPException(status_code=400, detail="Email is not in allowlist")
            client_id = str(form.get("client_id", ""))
            if client_id and client_id != session["client_id"]:
                raise HTTPException(status_code=400, detail="client_id mismatch")
            return _issue_token_response(
                session["user_id"],
                session.get("email"),
                session["client_id"],
                session.get("scope", "mcp"),
                lachesis_uid=session.get("lachesis_uid"),
                grant=session.get("grant"),
                prev_sid=session.get("sid"),
                replaces=refresh_token,
            )

        if grant_type != "authorization_code":
            raise HTTPException(status_code=400, detail="Unsupported grant_type")

        code = str(form.get("code", ""))
        redirect_uri = str(form.get("redirect_uri", ""))
        client_id = str(form.get("client_id", ""))
        code_verifier = str(form.get("code_verifier", ""))

        session = cleanup_and_pop(auth_codes, code)
        if not session:
            raise HTTPException(status_code=400, detail="Invalid or expired authorization code")
        if redirect_uri != session["redirect_uri"]:
            raise HTTPException(status_code=400, detail="redirect_uri mismatch")

        if session.get("code_challenge_method") == "S256":
            if not code_verifier:
                raise HTTPException(status_code=400, detail="code_verifier is required")
            if (
                not code_verifier.isascii()
                or _pkce_s256(code_verifier) != session["code_challenge"]
            ):
                raise HTTPException(status_code=400, detail="PKCE verification failed")

        session_client_id = session.get("client_id", "")
        if not client_id or client_id != session_client_id:
            raise HTTPException(status_code=400, detail="client_id mismatch")

        return _issue_token_response(
            session["user_id"],
            session.get("email"),
            session_client_id,
            session.get("scope", "mcp"),
            lachesis_uid=session.get("lachesis_uid"),
        )

    mcp_obj.custom_route("/oauth/register", methods=["POST"], name="oauth_register")(
        _limited(oauth_register)
    )
    mcp_obj.custom_route("/oauth/authorize/approve", methods=["POST"], name="oauth_approve")(
        _limited(oauth_approve)
    )
    mcp_obj.custom_route("/oauth/token", methods=["POST"], name="oauth_token")(
        _limited(oauth_token)
    )

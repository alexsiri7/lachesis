"""Tests for mcp/oauth.py — exchange_google_code helper and OAuth routes."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import logging
import re
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import httpx
import jwt
import pytest
import respx
from httpx import ASGITransport

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_id_token(
    email: str,
    sub: str = "uid123",
    email_verified: bool = True,
) -> str:
    """Build a minimal unsigned id_token for testing.

    ``jwt.decode(..., options={"verify_signature": False})`` skips signature checks.
    """
    payload = {"email": email, "sub": sub, "email_verified": email_verified}
    return str(jwt.encode(payload, "test-secret", algorithm="HS256"))


# ---------------------------------------------------------------------------
# exchange_google_code unit tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def testexchange_google_code_happy_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("oauth.settings.google_client_id", "cid")
    monkeypatch.setattr("oauth.settings.google_client_secret", "csecret")
    monkeypatch.setattr("oauth.settings.allowed_email", "allowed@example.com")

    from oauth import exchange_google_code

    with respx.mock:
        respx.post("https://oauth2.googleapis.com/token").mock(
            return_value=httpx.Response(
                200, json={"id_token": _make_id_token("allowed@example.com")}
            )
        )
        result = await exchange_google_code("authcode", "https://server/oauth/callback")

    assert result == {"id": "uid123", "email": "allowed@example.com"}


@pytest.mark.asyncio
async def testexchange_google_code_rejects_wrong_email(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("oauth.settings.google_client_id", "cid")
    monkeypatch.setattr("oauth.settings.google_client_secret", "csecret")
    monkeypatch.setattr("oauth.settings.allowed_email", "allowed@example.com")

    from oauth import exchange_google_code

    with respx.mock:
        respx.post("https://oauth2.googleapis.com/token").mock(
            return_value=httpx.Response(200, json={"id_token": _make_id_token("attacker@evil.com")})
        )
        result = await exchange_google_code("authcode", "https://server/oauth/callback")

    assert result is None


@pytest.mark.asyncio
async def testexchange_google_code_rejects_when_allowed_email_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("oauth.settings.google_client_id", "cid")
    monkeypatch.setattr("oauth.settings.google_client_secret", "csecret")
    monkeypatch.setattr("oauth.settings.allowed_email", "")

    from oauth import exchange_google_code

    with respx.mock:
        respx.post("https://oauth2.googleapis.com/token").mock(
            return_value=httpx.Response(200, json={"id_token": _make_id_token("anyone@evil.com")})
        )
        result = await exchange_google_code("authcode", "https://server/oauth/callback")

    assert result is None


@pytest.mark.asyncio
async def testexchange_google_code_accepts_mixed_case_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("oauth.settings.google_client_id", "cid")
    monkeypatch.setattr("oauth.settings.google_client_secret", "csecret")
    monkeypatch.setattr("oauth.settings.allowed_email", "Allowed@Example.COM")

    from oauth import exchange_google_code

    with respx.mock:
        respx.post("https://oauth2.googleapis.com/token").mock(
            return_value=httpx.Response(
                200, json={"id_token": _make_id_token("allowed@example.com")}
            )
        )
        result = await exchange_google_code("authcode", "https://server/oauth/callback")

    assert result == {"id": "uid123", "email": "allowed@example.com"}


@pytest.mark.asyncio
async def testexchange_google_code_rejects_unverified_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("oauth.settings.google_client_id", "cid")
    monkeypatch.setattr("oauth.settings.google_client_secret", "csecret")
    monkeypatch.setattr("oauth.settings.allowed_email", "allowed@example.com")

    from oauth import exchange_google_code

    with respx.mock:
        respx.post("https://oauth2.googleapis.com/token").mock(
            return_value=httpx.Response(
                200,
                json={"id_token": _make_id_token("allowed@example.com", email_verified=False)},
            )
        )
        result = await exchange_google_code("authcode", "https://server/oauth/callback")

    assert result is None


@pytest.mark.asyncio
async def testexchange_google_code_non200_returns_none() -> None:
    from oauth import exchange_google_code

    with respx.mock:
        respx.post("https://oauth2.googleapis.com/token").mock(
            return_value=httpx.Response(400, json={"error": "invalid_grant"})
        )
        result = await exchange_google_code("badcode", "https://server/oauth/callback")

    assert result is None


@pytest.mark.asyncio
async def testexchange_google_code_missing_id_token_returns_none() -> None:
    from oauth import exchange_google_code

    with respx.mock:
        respx.post("https://oauth2.googleapis.com/token").mock(
            return_value=httpx.Response(200, json={"access_token": "tok"})
        )
        result = await exchange_google_code("code", "https://server/oauth/callback")

    assert result is None


@pytest.mark.asyncio
async def testexchange_google_code_network_error_returns_none() -> None:
    from oauth import exchange_google_code

    with respx.mock:
        respx.post("https://oauth2.googleapis.com/token").mock(
            side_effect=httpx.ConnectError("unreachable")
        )
        result = await exchange_google_code("code", "https://server/oauth/callback")

    assert result is None


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(502, html="<h1>Bad gateway</h1>"),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"id_token": "not-a-jwt"}),
        httpx.Response(
            200,
            json={
                "id_token": jwt.encode(
                    {"sub": "uid123", "email_verified": True}, "test-secret", algorithm="HS256"
                )
            },
        ),
        httpx.Response(
            200,
            json={
                "id_token": jwt.encode(
                    {"email": "allowed@example.com", "email_verified": True},
                    "test-secret",
                    algorithm="HS256",
                )
            },
        ),
    ],
    ids=["502_html", "200_not_json", "id_token_not_a_jwt", "no_email", "no_sub"],
)
async def test_exchange_google_code_refuses_malformed_responses(
    monkeypatch: pytest.MonkeyPatch, response: httpx.Response
) -> None:
    monkeypatch.setattr("oauth.settings.allowed_email", "allowed@example.com")

    from oauth import exchange_google_code

    with respx.mock:
        respx.post("https://oauth2.googleapis.com/token").mock(return_value=response)
        result = await exchange_google_code("code", "https://server/oauth/callback")

    assert result is None


# ---------------------------------------------------------------------------
# oauth_callback route integration tests
# ---------------------------------------------------------------------------


@pytest.fixture()
def app() -> object:
    from main import app as _app

    return _app


_BROWSER = "approving-browser"
_COOKIES = {"lachesis_oauth_flow": _BROWSER}


@pytest.fixture()
def seeded_session() -> str:
    """Return a signed OAuth flow state approved by ``_BROWSER``."""
    from oauth import SESSION_TTL_SECONDS, _browser_hash, _sign_flow

    return _sign_flow(
        {
            "client_id": "test-client",
            "redirect_uri": "https://claude.ai/callback",
            "client_state": "clientstate123",
            "code_challenge": "challenge",
            "code_challenge_method": "S256",
            "scope": "mcp",
            "exp": int(datetime.now(UTC).timestamp()) + SESSION_TTL_SECONDS,
            "approved_by": _browser_hash(_BROWSER),
        }
    )


@pytest.mark.asyncio
async def test_callback_missing_code_returns_400(app: object) -> None:
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",  # type: ignore[arg-type]
    ) as client:
        resp = await client.get("/oauth/callback?state=somestate")
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_callback_google_error_returns_400(app: object) -> None:
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",  # type: ignore[arg-type]
    ) as client:
        resp = await client.get("/oauth/callback?error=access_denied&state=somestate")
    assert resp.status_code == 400
    assert "access_denied" in resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_error", "forbidden"),
    [
        ("Sign in at https://evil.example", "evil.example"),
        ("access_denied\r\nWARNING: forged", "forged"),
        ("a" * 150, "a" * 65),
        ("Access_Denied", "Access_Denied"),
    ],
    ids=["phishing_text", "crlf_forging", "too_long", "uppercase"],
)
async def test_callback_untrusted_google_error_is_not_reflected_or_logged_raw(
    app: object,
    caplog: pytest.LogCaptureFixture,
    raw_error: str,
    forbidden: str,
) -> None:
    with caplog.at_level(logging.WARNING, logger="oauth"):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            resp = await client.get(
                "/oauth/callback", params={"error": raw_error, "state": "somestate"}
            )

    assert resp.status_code == 400
    assert forbidden not in resp.text
    assert caplog.records
    for record in caplog.records:
        message = record.getMessage()
        assert "\n" not in message
        assert "\r" not in message
        assert "a" * 101 not in message


@pytest.mark.asyncio
async def test_callback_invalid_state_returns_400(app: object) -> None:
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",  # type: ignore[arg-type]
    ) as client:
        resp = await client.get("/oauth/callback?code=gc&state=nonexistent_state_xyz")
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_callback_failed_exchange_returns_403(
    app: object, seeded_session: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oauth.settings.mcp_base_url", "https://lachesis.example.com")
    with patch("oauth.exchange_google_code", new=AsyncMock(return_value=None)):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
            cookies=_COOKIES,
            follow_redirects=False,
        ) as client:
            resp = await client.get(f"/oauth/callback?code=badcode&state={seeded_session}")
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_callback_happy_path_redirects(
    app: object, seeded_session: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oauth.settings.mcp_base_url", "https://lachesis.example.com")
    with patch(
        "oauth.exchange_google_code",
        new=AsyncMock(return_value={"id": "uid123", "email": "allowed@example.com"}),
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
            cookies=_COOKIES,
            follow_redirects=False,
        ) as client:
            resp = await client.get(f"/oauth/callback?code=gc&state={seeded_session}")
    assert resp.status_code == 302
    loc = resp.headers["location"]
    assert "https://claude.ai/callback" in loc
    assert "code=" in loc
    assert "state=clientstate123" in loc


# ---------------------------------------------------------------------------
# oauth_authorize route tests
# ---------------------------------------------------------------------------

_AUTHORIZE_PARAMS = {
    "response_type": "code",
    "code_challenge": "abc123challenge",
    "code_challenge_method": "S256",
    "redirect_uri": "https://claude.ai/callback",
    "client_id": "",  # overridden per test
}


@pytest.mark.asyncio
async def test_authorize_missing_google_client_id_returns_501(
    app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oauth.settings.google_client_id", "")
    monkeypatch.setattr("oauth.settings.secret_key", "s3cr3t")
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",  # type: ignore[arg-type]
    ) as client:
        resp = await client.get("/oauth/authorize", params=_AUTHORIZE_PARAMS)
    assert resp.status_code == 501


@pytest.mark.asyncio
async def test_authorize_missing_google_client_secret_returns_501(
    app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oauth.settings.google_client_id", "gcid")
    monkeypatch.setattr("oauth.settings.google_client_secret", "")
    monkeypatch.setattr("oauth.settings.secret_key", "s3cr3t")
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",  # type: ignore[arg-type]
    ) as client:
        resp = await client.get("/oauth/authorize", params=_AUTHORIZE_PARAMS)
    assert resp.status_code == 501


# ---------------------------------------------------------------------------
# create_jwt unit tests — lachesis_uid claim embedding
# ---------------------------------------------------------------------------


def testcreate_jwt_includes_lachesis_uid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("oauth.settings.secret_key", "test-secret")
    from oauth import create_jwt

    token = create_jwt("sub123", "user@example.com", lachesis_uid="db-uuid")
    claims = jwt.decode(token, options={"verify_signature": False})
    assert claims["lachesis_uid"] == "db-uuid"


def testcreate_jwt_omits_lachesis_uid_when_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("oauth.settings.secret_key", "test-secret")
    from oauth import create_jwt

    token = create_jwt("sub123", "user@example.com", lachesis_uid=None)
    claims = jwt.decode(token, options={"verify_signature": False})
    assert "lachesis_uid" not in claims
    assert "aud" not in claims


def testcreate_jwt_includes_audience_when_given(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("oauth.settings.secret_key", "test-secret")
    from oauth import create_jwt

    token = create_jwt("sub123", "user@example.com", audience="lachesis-web")
    claims = jwt.decode(token, options={"verify_signature": False})
    assert claims["aud"] == "lachesis-web"


# ---------------------------------------------------------------------------
# oauth_callback lachesis_uid integration tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_callback_happy_path_stores_lachesis_uid(
    app: object, seeded_session: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When Supabase succeeds, lachesis_uid is stored in auth_codes."""
    from oauth_state import auth_codes

    # Clear auth_codes so we can inspect the one entry created by this test
    auth_codes.clear()

    monkeypatch.setattr("oauth.settings.mcp_base_url", "https://lachesis.example.com")
    with (
        patch("oauth._db.upsert_user", return_value={"id": "db-uuid-456"}),
        patch(
            "oauth.exchange_google_code",
            new=AsyncMock(return_value={"id": "uid123", "email": "allowed@example.com"}),
        ),
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
            cookies=_COOKIES,
            follow_redirects=False,
        ) as client:
            resp = await client.get(f"/oauth/callback?code=gc&state={seeded_session}")

    assert resp.status_code == 302
    # Verify the auth code entry has the lachesis_uid from Supabase
    assert len(auth_codes) == 1
    stored_entry = next(iter(auth_codes.values()))
    assert stored_entry.get("lachesis_uid") == "db-uuid-456"


@pytest.mark.asyncio
async def test_callback_upsert_failure_is_nonfatal(
    app: object, seeded_session: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Non-fatal: callback still redirects (302) when Supabase upsert raises."""
    monkeypatch.setattr("oauth.settings.mcp_base_url", "https://lachesis.example.com")
    with (
        patch("oauth._db.upsert_user", side_effect=RuntimeError("Supabase down")),
        patch(
            "oauth.exchange_google_code",
            new=AsyncMock(return_value={"id": "uid123", "email": "allowed@example.com"}),
        ),
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
            cookies=_COOKIES,
            follow_redirects=False,
        ) as client:
            resp = await client.get(f"/oauth/callback?code=gc&state={seeded_session}")

    # Must still redirect even when Supabase is down
    assert resp.status_code == 302


# ---------------------------------------------------------------------------
# /oauth/token endpoint — authorization_code grant (Finding #3: upsert_refresh_token)
# ---------------------------------------------------------------------------


def _pkce_pair() -> tuple[str, str]:
    """Return a (verifier, challenge) PKCE pair for testing."""
    verifier = "test-code-verifier-abc123"
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


@pytest.fixture()
def seeded_auth_code() -> str:
    """Pre-seed an auth code in auth_codes and return the code string."""
    from oauth_state import auth_codes, cleanup_and_store

    _, challenge = _pkce_pair()
    code = "test-auth-code-xyz987"
    cleanup_and_store(
        auth_codes,
        code,
        {
            "user_id": "uid123",
            "email": "allowed@example.com",
            "lachesis_uid": "db-uuid-456",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "redirect_uri": "https://claude.ai/callback",
            "scope": "mcp",
            "client_id": "test-client",
        },
    )
    return code


@pytest.mark.asyncio
async def test_token_endpoint_authorization_code_calls_upsert_refresh_token(
    app: object, seeded_auth_code: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_db.upsert_refresh_token is called with user_id when issuing tokens via authorization_code."""  # noqa: E501
    monkeypatch.setattr("oauth.settings.secret_key", "test-secret")
    verifier, _ = _pkce_pair()
    with patch("oauth._db.upsert_refresh_token") as mock_upsert:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            resp = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": seeded_auth_code,
                    "redirect_uri": "https://claude.ai/callback",
                    "client_id": "test-client",
                    "code_verifier": verifier,
                },
            )
    assert resp.status_code == 200
    mock_upsert.assert_called_once()
    rt, rt_data, _expires = mock_upsert.call_args[0]
    assert rt_data["user_id"] == "uid123"
    assert rt_data["email"] == "allowed@example.com"
    assert rt_data["grant"]
    assert rt_data["sid"]
    assert "prev_sid" not in rt_data
    claims = jwt.decode(resp.json()["access_token"], options={"verify_signature": False})
    assert rt_data["sid"] == claims["sid"]
    assert rt == resp.json()["refresh_token"]
    rt_claims = jwt.decode(rt, "test-secret", algorithms=["HS256"], audience="lachesis-refresh")
    assert rt_claims["sub"] == "uid123"
    assert rt_claims["grant"] == rt_data["grant"]
    assert rt_claims["sid"] == rt_data["sid"]
    assert "jti" in rt_claims


@pytest.mark.asyncio
async def test_token_endpoint_authorization_code_returns_access_and_refresh_tokens(
    app: object, seeded_auth_code: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Token response includes access_token, refresh_token, token_type, and scope."""
    monkeypatch.setattr("oauth.settings.secret_key", "test-secret")
    verifier, _ = _pkce_pair()
    with patch("oauth._db.upsert_refresh_token"):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            resp = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": seeded_auth_code,
                    "redirect_uri": "https://claude.ai/callback",
                    "client_id": "test-client",
                    "code_verifier": verifier,
                },
            )
    assert resp.status_code == 200
    body = resp.json()
    assert "access_token" in body
    assert "refresh_token" in body
    assert body["token_type"] == "bearer"
    assert body["scope"] == "mcp"


def _code_exchange_form(code: str) -> dict[str, str]:
    """A valid authorization_code request for the ``seeded_auth_code`` entry."""
    verifier, _ = _pkce_pair()
    return {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "https://claude.ai/callback",
        "client_id": "test-client",
        "code_verifier": verifier,
    }


@pytest.mark.parametrize(
    ("override", "refusal"),
    [
        ({"code_verifier": "wrong"}, "PKCE verification failed"),
        ({"code_verifier": "non-ascii-é"}, "PKCE verification failed"),
        ({"code_verifier": ""}, "code_verifier is required"),
        ({"redirect_uri": "https://evil.example/callback"}, "redirect_uri mismatch"),
        ({"client_id": "other-client"}, "client_id mismatch"),
        ({"grant_type": "password"}, "Unsupported grant_type"),
    ],
    ids=[
        "wrong_verifier",
        "non_ascii_verifier",
        "no_verifier",
        "other_redirect_uri",
        "other_client",
        "other_grant",
    ],
)
async def test_token_endpoint_refuses_a_bad_code_exchange(
    app: object,
    seeded_auth_code: str,
    monkeypatch: pytest.MonkeyPatch,
    override: dict[str, str],
    refusal: str,
) -> None:
    monkeypatch.setattr("oauth.settings.secret_key", "test-secret")
    form = {**_code_exchange_form(seeded_auth_code), **override}

    with patch("oauth._db.upsert_refresh_token") as mock_upsert:
        async with _browser(app) as client:
            resp = await client.post("/oauth/token", data=form)

    assert resp.status_code == 400
    assert refusal in resp.text
    mock_upsert.assert_not_called()


async def test_an_authorization_code_works_only_once(
    app: object, seeded_auth_code: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oauth.settings.secret_key", "test-secret")
    form = _code_exchange_form(seeded_auth_code)

    with patch("oauth._db.upsert_refresh_token") as mock_upsert:
        async with _browser(app) as client:
            first = await client.post("/oauth/token", data=form)
            second = await client.post("/oauth/token", data=form)

    assert first.status_code == 200
    assert second.status_code == 400
    mock_upsert.assert_called_once()


@pytest.mark.parametrize(
    ("seconds_left", "status", "stored"),
    [(-1, 400, 0), (60, 200, 1)],
    ids=["expired", "still_valid"],
)
async def test_an_authorization_code_expires(
    app: object,
    seeded_auth_code: str,
    monkeypatch: pytest.MonkeyPatch,
    seconds_left: int,
    status: int,
    stored: int,
) -> None:
    from oauth_state import auth_codes

    monkeypatch.setattr("oauth.settings.secret_key", "test-secret")
    auth_codes[seeded_auth_code]["expires_at"] = datetime.now(UTC) + timedelta(seconds=seconds_left)

    with patch("oauth._db.upsert_refresh_token") as mock_upsert:
        async with _browser(app) as client:
            resp = await client.post("/oauth/token", data=_code_exchange_form(seeded_auth_code))

    assert resp.status_code == status
    assert mock_upsert.call_count == stored


# ---------------------------------------------------------------------------
# /oauth/token endpoint — refresh_token grant (Finding #4: rotation path)
# ---------------------------------------------------------------------------

_STORED_REFRESH_DATA = {
    "user_id": "uid123",
    "email": "allowed@example.com",
    "lachesis_uid": "db-uuid-456",
    "client_id": "test-client",
    "scope": "mcp",
    "grant": "grant-1",
    "sid": "rand-1",
}


@pytest.mark.asyncio
async def test_token_endpoint_refresh_token_grant_returns_new_tokens(
    app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """grant_type=refresh_token with a valid token returns new access_token and refresh_token."""
    monkeypatch.setattr("oauth.settings.secret_key", "test-secret")
    monkeypatch.setattr("oauth.settings.allowed_email", "allowed@example.com")
    with (
        patch("oauth._db.get_refresh_token", return_value=_STORED_REFRESH_DATA),
        patch("oauth._db.rotate_refresh_token", return_value=True),
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            resp = await client.post(
                "/oauth/token",
                data={"grant_type": "refresh_token", "refresh_token": "old-rt-abc"},
            )
    assert resp.status_code == 200
    body = resp.json()
    assert "access_token" in body
    assert "refresh_token" in body
    assert body["token_type"] == "bearer"


@pytest.mark.asyncio
async def test_token_endpoint_refresh_token_grant_rotates_old_token(
    app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Old refresh token is rotated atomically, preserving grant prefix and changing suffix."""
    monkeypatch.setattr("oauth.settings.secret_key", "test-secret")
    monkeypatch.setattr("oauth.settings.allowed_email", "allowed@example.com")
    with (
        patch("oauth._db.get_refresh_token", return_value=_STORED_REFRESH_DATA),
        patch("oauth._db.rotate_refresh_token", return_value=True) as mock_rotate,
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            resp = await client.post(
                "/oauth/token",
                data={"grant_type": "refresh_token", "refresh_token": "old-rt-abc"},
            )
    assert resp.status_code == 200
    mock_rotate.assert_called_once()
    old_rt, new_rt, rt_data, _expires = mock_rotate.call_args[0]
    assert old_rt == "old-rt-abc"
    assert new_rt == resp.json()["refresh_token"]
    assert new_rt != "old-rt-abc"
    assert rt_data["grant"] == "grant-1"
    assert rt_data["sid"] != "rand-1"
    assert rt_data["prev_sid"] == "rand-1"
    access_claims = jwt.decode(resp.json()["access_token"], options={"verify_signature": False})
    assert access_claims["sid"] == rt_data["sid"]


@pytest.mark.asyncio
async def test_token_endpoint_refresh_token_grant_handles_row_without_sid_or_grant(
    app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Legacy stored rows lacking sid/grant refresh cleanly and start a tracked grant."""
    monkeypatch.setattr("oauth.settings.secret_key", "test-secret")
    monkeypatch.setattr("oauth.settings.allowed_email", "allowed@example.com")
    legacy_row = {
        "user_id": "uid123",
        "email": "allowed@example.com",
        "lachesis_uid": "db-uuid-456",
        "client_id": "test-client",
        "scope": "mcp",
    }
    with (
        patch("oauth._db.get_refresh_token", return_value=legacy_row),
        patch("oauth._db.rotate_refresh_token", return_value=True) as mock_rotate,
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            resp = await client.post(
                "/oauth/token",
                data={"grant_type": "refresh_token", "refresh_token": "legacy-rt"},
            )
    assert resp.status_code == 200
    old_rt, _new_rt, rt_data, _expires = mock_rotate.call_args[0]
    assert old_rt == "legacy-rt"
    assert rt_data["grant"]
    assert rt_data["sid"]
    assert "prev_sid" not in rt_data
    access_claims = jwt.decode(resp.json()["access_token"], options={"verify_signature": False})
    assert access_claims["sid"] == rt_data["sid"]


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", ["", "other@example.com"])
async def test_token_endpoint_refresh_token_grant_rejects_disallowed_email(
    app: object, monkeypatch: pytest.MonkeyPatch, allowed: str
) -> None:
    """Refresh grant fails with 400 and does not rotate when email is not allowed."""
    monkeypatch.setattr("oauth.settings.secret_key", "test-secret")
    monkeypatch.setattr("oauth.settings.allowed_email", allowed)
    with (
        patch("oauth._db.get_refresh_token", return_value=_STORED_REFRESH_DATA),
        patch("oauth._db.rotate_refresh_token") as mock_rotate,
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            resp = await client.post(
                "/oauth/token",
                data={"grant_type": "refresh_token", "refresh_token": "old-rt-abc"},
            )
    assert resp.status_code == 400
    mock_rotate.assert_not_called()


@pytest.mark.asyncio
async def test_token_endpoint_refresh_token_grant_rejects_mismatched_client_id(
    app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mismatched client_id returns 400 and leaves the stored refresh token untouched."""
    monkeypatch.setattr("oauth.settings.secret_key", "test-secret")
    monkeypatch.setattr("oauth.settings.allowed_email", "allowed@example.com")
    with (
        patch("oauth._db.get_refresh_token", return_value=_STORED_REFRESH_DATA),
        patch("oauth._db.rotate_refresh_token") as mock_rotate,
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            resp = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": "old-rt-abc",
                    "client_id": "other-client",
                },
            )
    assert resp.status_code == 400
    assert resp.text == "client_id mismatch"
    mock_rotate.assert_not_called()


@pytest.mark.asyncio
async def test_token_endpoint_refresh_token_grant_accepts_matching_client_id(
    app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Matching client_id succeeds and rotates the refresh token."""
    monkeypatch.setattr("oauth.settings.secret_key", "test-secret")
    monkeypatch.setattr("oauth.settings.allowed_email", "allowed@example.com")
    with (
        patch("oauth._db.get_refresh_token", return_value=_STORED_REFRESH_DATA),
        patch("oauth._db.rotate_refresh_token", return_value=True) as mock_rotate,
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            resp = await client.post(
                "/oauth/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": "old-rt-abc",
                    "client_id": "test-client",
                },
            )
    assert resp.status_code == 200
    mock_rotate.assert_called_once()


@pytest.mark.asyncio
async def test_token_endpoint_refresh_token_grant_lost_race_returns_400_without_tokens(
    app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When rotate_refresh_token returns False, return 400 with no tokens and do not revoke."""
    monkeypatch.setattr("oauth.settings.secret_key", "test-secret")
    monkeypatch.setattr("oauth.settings.allowed_email", "allowed@example.com")
    with (
        patch("oauth._db.get_refresh_token", return_value=_STORED_REFRESH_DATA),
        patch("oauth._db.rotate_refresh_token", return_value=False),
        patch("oauth._db.revoke_refresh_grant") as mock_revoke,
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            resp = await client.post(
                "/oauth/token",
                data={"grant_type": "refresh_token", "refresh_token": "old-rt-abc"},
            )
    assert resp.status_code == 400
    assert resp.text == "Invalid or expired refresh_token"
    mock_revoke.assert_not_called()


@pytest.mark.asyncio
async def test_token_endpoint_refresh_token_grant_invalid_token_returns_400(
    app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Invalid or expired unsigned refresh_token returns 400 without revoking any grant."""
    monkeypatch.setattr("oauth.settings.secret_key", "test-secret")
    with (
        patch("oauth._db.get_refresh_token", return_value=None),
        patch("oauth._db.revoke_refresh_grant") as mock_revoke,
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            resp = await client.post(
                "/oauth/token",
                data={"grant_type": "refresh_token", "refresh_token": "bad-token"},
            )
    assert resp.status_code == 400
    mock_revoke.assert_not_called()


@pytest.mark.asyncio
async def test_token_endpoint_refresh_token_grant_reused_signed_token_revokes_grant(
    app: object, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A spent signed refresh token checks revocation with its user, grant, sid, and grace."""
    from oauth import REFRESH_AUDIENCE, REFRESH_REUSE_GRACE_SECONDS

    monkeypatch.setattr("oauth.settings.secret_key", "test-secret")
    reused = jwt.encode(
        {
            "sub": "uid123",
            "grant": "grant-9",
            "sid": "spent-sid",
            "jti": "jti-1",
            "aud": REFRESH_AUDIENCE,
            "exp": int((datetime.now(UTC) + timedelta(days=1)).timestamp()),
        },
        "test-secret",
        algorithm="HS256",
    )
    with (
        patch("oauth._db.get_refresh_token", return_value=None),
        patch("oauth._db.revoke_refresh_grant", return_value=True) as mock_revoke,
        caplog.at_level(logging.WARNING),
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            resp = await client.post(
                "/oauth/token",
                data={"grant_type": "refresh_token", "refresh_token": reused},
            )
    assert resp.status_code == 400
    mock_revoke.assert_called_once_with(
        "uid123", "grant-9", "spent-sid", REFRESH_REUSE_GRACE_SECONDS
    )
    assert "session revoked" in caplog.text
    assert reused not in caplog.text


@pytest.mark.asyncio
async def test_token_endpoint_refresh_token_grant_ignores_access_token_on_miss(
    app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An access token (lacking refresh audience) does not trigger grant revocation."""
    from oauth import create_jwt

    monkeypatch.setattr("oauth.settings.secret_key", "test-secret")
    access = create_jwt("uid123", "allowed@example.com", sid="grant-9.live")
    with (
        patch("oauth._db.get_refresh_token", return_value=None),
        patch("oauth._db.revoke_refresh_grant") as mock_revoke,
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            resp = await client.post(
                "/oauth/token",
                data={"grant_type": "refresh_token", "refresh_token": access},
            )
    assert resp.status_code == 400
    mock_revoke.assert_not_called()


def test_refresh_token_is_rejected_as_bearer_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """A signed refresh token cannot be used to authenticate API requests."""
    from auth import decode_jwt_ignoring_expiry, resolve_user_id_from_jwt
    from oauth import REFRESH_AUDIENCE

    monkeypatch.setattr("auth.settings.secret_key", "test-secret")
    monkeypatch.setattr("auth.settings.allowed_email", "allowed@example.com")
    refresh_jwt = jwt.encode(
        {
            "sub": "uid123",
            "email": "allowed@example.com",
            "sid": "grant-1.rand-1",
            "jti": "j1",
            "aud": REFRESH_AUDIENCE,
            "exp": int((datetime.now(UTC) + timedelta(days=1)).timestamp()),
        },
        "test-secret",
        algorithm="HS256",
    )
    assert resolve_user_id_from_jwt(refresh_jwt) is None
    assert decode_jwt_ignoring_expiry(refresh_jwt) is None


@pytest.mark.asyncio
async def test_token_endpoint_refresh_token_grant_missing_token_returns_400(
    app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing refresh_token field with grant_type=refresh_token returns 400."""
    monkeypatch.setattr("oauth.settings.secret_key", "test-secret")
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app),  # type: ignore[arg-type]
        base_url="http://test",
    ) as client:
        resp = await client.post(
            "/oauth/token",
            data={"grant_type": "refresh_token"},
        )
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Redirect URIs and the consent page
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "uris",
    [
        [],
        "https://h/cb",
        ["https://h/cb"] * 6,
        ["javascript:alert(1)"],
        ["https://user:pass@h/cb"],
        ["https://h/cb#fragment"],
        ["https://evil.example\\.claude.ai/cb"],
        ["https:///cb"],
    ],
)
async def test_register_refuses_unsafe_redirect_uris(app: object, uris: object) -> None:
    with patch("oauth._db.upsert_oauth_client") as stored:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            resp = await client.post("/oauth/register", json={"redirect_uris": uris})
    assert resp.status_code == 400
    assert resp.json() == {"error": "invalid_redirect_uri"}
    stored.assert_not_called()


@pytest.mark.parametrize(
    "uri, listed, allowed",
    [
        ("https://claude.ai/api/mcp/auth_callback", "", True),
        ("http://127.0.0.1:33418/cb", "claude.ai", True),
        ("http://evil.example/cb", "", False),
        ("https://claude.ai/cb", "claude.ai", True),
        ("https://evil.example/cb", "claude.ai", False),
    ],
)
def test_which_redirect_uris_may_receive_a_code(
    monkeypatch: pytest.MonkeyPatch, uri: str, listed: str, allowed: bool
) -> None:
    monkeypatch.setattr("oauth.settings.oauth_allowed_redirect_hosts", listed)
    from oauth import _may_receive_code

    assert _may_receive_code(uri) is allowed


@pytest.fixture()
def configured(monkeypatch: pytest.MonkeyPatch):
    """OAuth configured, with one registered client whose name tries to inject markup."""
    monkeypatch.setattr("oauth.settings.secret_key", "s3cr3t")
    monkeypatch.setattr("oauth.settings.google_client_id", "gcid")
    monkeypatch.setattr("oauth.settings.google_client_secret", "gsecret")
    monkeypatch.setattr("oauth.settings.mcp_base_url", "http://test")
    client = {"client_name": "<b>x</b>", "redirect_uris": ["https://client.example/cb?x=1"]}
    with patch("oauth._db.get_oauth_client", return_value=client):
        yield


def _browser(app: object) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=ASGITransport(app=app),  # type: ignore[arg-type]
        base_url="http://test",
    )


def _google_state(approved: httpx.Response) -> str:
    return httpx.URL(approved.headers["location"]).params["state"]


async def _consent_form(browser: httpx.AsyncClient) -> tuple[httpx.Response, dict[str, str]]:
    """Start a flow and open its consent page, returning the page and its form fields."""
    started = await browser.get(
        "/oauth/authorize",
        params={
            **_AUTHORIZE_PARAMS,
            "redirect_uri": "https://client.example/cb?x=1",
            "state": "st",
        },
    )
    assert started.status_code == 302
    page = await browser.get(started.headers["location"])
    fields = dict(re.findall(r'name="(flow_key|csrf)" value="([^"]+)"', page.text))
    return page, {**fields, "decision": "approve"}


async def test_consent_page_names_the_client_and_destination(app: object, configured) -> None:
    async with _browser(app) as browser:
        page, _ = await _consent_form(browser)
    assert page.status_code == 200
    assert "&lt;b&gt;x&lt;/b&gt;" in page.text
    assert "client.example" in page.text
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert "HttpOnly" in page.headers["set-cookie"]


async def test_approval_goes_to_google_and_returns_a_code(app: object, configured) -> None:
    user = {"id": "uid123", "email": "allowed@example.com"}
    async with _browser(app) as browser:
        _, form = await _consent_form(browser)
        approved = await browser.post("/oauth/authorize/approve", data=form)
        with (
            patch("oauth.exchange_google_code", new=AsyncMock(return_value=user)),
            patch("oauth._db.upsert_user", return_value={"id": "db-uuid"}),
        ):
            returned = await browser.get(f"/oauth/callback?code=gc&state={_google_state(approved)}")
    assert approved.headers["location"].startswith("https://accounts.google.com/")
    assert returned.headers["location"].startswith("https://client.example/cb?x=1&code=")
    assert returned.headers["location"].endswith("&state=st")


async def test_denial_tells_the_client(app: object, configured) -> None:
    async with _browser(app) as browser:
        _, form = await _consent_form(browser)
        denied = await browser.post("/oauth/authorize/approve", data={**form, "decision": "deny"})
    assert denied.headers["location"] == (
        "https://client.example/cb?x=1&error=access_denied&state=st"
    )


async def test_approval_needs_the_page_it_was_shown_on(app: object, configured) -> None:
    async with _browser(app) as browser:
        _, form = await _consent_form(browser)
        wrong = await browser.post("/oauth/authorize/approve", data={**form, "csrf": "guess"})
        browser.cookies.clear()
        other = await browser.post("/oauth/authorize/approve", data=form)
        neither = await browser.post(
            "/oauth/authorize/approve",
            data={"flow_key": form["flow_key"], "decision": "approve"},
        )
    assert wrong.status_code == 400
    assert other.status_code == 400
    assert neither.status_code == 400


@pytest.mark.parametrize("approved", [False, True])
async def test_another_browser_cannot_finish_the_flow_at_google(
    app: object, configured, approved: bool
) -> None:
    """Whoever starts a flow can send its Google URL to the author, skipping consent."""
    async with _browser(app) as attacker:
        _, form = await _consent_form(attacker)
        state = form["flow_key"]
        if approved:
            state = _google_state(await attacker.post("/oauth/authorize/approve", data=form))
    with patch("oauth.exchange_google_code", new=AsyncMock()) as exchange:
        async with _browser(app) as victim:
            resp = await victim.get(f"/oauth/callback?code=gc&state={state}")
    assert resp.status_code == 400
    exchange.assert_not_called()


async def test_token_endpoint_requires_client_id(
    app: object, seeded_auth_code: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oauth.settings.secret_key", "test-secret")
    verifier, _ = _pkce_pair()
    async with _browser(app) as client:
        resp = await client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": seeded_auth_code,
                "redirect_uri": "https://claude.ai/callback",
                "code_verifier": verifier,
            },
        )
    assert resp.status_code == 400


async def test_other_peoples_flows_do_not_stop_a_sign_in(
    app: object, configured, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oauth_state.MAX_ENTRIES_PER_DICT", 1)
    from oauth_state import auth_codes

    auth_codes.clear()
    user = {"id": "uid123", "email": "allowed@example.com"}
    async with _browser(app) as author, _browser(app) as stranger:
        _, form = await _consent_form(author)
        for _ in range(3):
            _, other = await _consent_form(stranger)
            await stranger.post("/oauth/authorize/approve", data=other)
        approved = await author.post("/oauth/authorize/approve", data=form)
        with (
            patch("oauth.exchange_google_code", new=AsyncMock(return_value=user)),
            patch("oauth._db.upsert_user", return_value={"id": "db-uuid"}),
        ):
            returned = await author.get(f"/oauth/callback?code=gc&state={_google_state(approved)}")
    assert returned.headers["location"].startswith("https://client.example/cb?x=1&code=")


async def test_authorize_refuses_an_oversized_request(app: object, configured) -> None:
    async with _browser(app) as client:
        resp = await client.get(
            "/oauth/authorize",
            params={
                **_AUTHORIZE_PARAMS,
                "redirect_uri": "https://client.example/cb?x=1",
                "state": "s" * 8000,
            },
        )
    assert resp.status_code == 400


@pytest.mark.parametrize("path", ["/oauth/register", "/oauth/authorize/approve", "/oauth/token"])
@pytest.mark.parametrize("chunked", [False, True])
async def test_oversized_bodies_are_refused(
    app: object, configured, path: str, chunked: bool
) -> None:
    data = b"a=" + b"x" * (16 * 1024)

    async def parts():
        yield data[:9000]
        yield data[9000:]

    async with _browser(app) as client:
        resp = await client.post(
            path,
            content=parts() if chunked else data,
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
    assert resp.status_code == 413


async def test_deep_json_returns_400(app: object, configured) -> None:
    async with _browser(app) as client:
        resp = await client.post("/oauth/register", content=b"[" * 16000)
    assert resp.status_code == 400


def test_flow_token_and_access_token_are_not_interchangeable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("oauth.settings.secret_key", "s3cr3t")
    monkeypatch.setattr("oauth.settings.allowed_email", "a@b.c")
    from starlette.exceptions import HTTPException

    from auth import resolve_user_id_from_jwt
    from oauth import SESSION_TTL_SECONDS, _pending_flow, _sign_flow, create_jwt

    flow_token = _sign_flow(
        {
            "sub": "x",
            "email": "a@b.c",
            "redirect_uri": "https://h/cb",
            "exp": int(datetime.now(UTC).timestamp()) + SESSION_TTL_SECONDS,
        }
    )
    assert resolve_user_id_from_jwt(flow_token) is None
    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(flow_token, "s3cr3t", algorithms=["HS256"])
    with pytest.raises(HTTPException):
        _pending_flow(create_jwt("x", "a@b.c"))


async def test_forged_or_exp_less_flow_token_is_refused(app: object, configured) -> None:
    from oauth import _FLOW_KEY, SESSION_TTL_SECONDS, _browser_hash

    base_claims = {
        "client_id": "test-client",
        "redirect_uri": "https://client.example/cb?x=1",
        "client_state": "st",
        "code_challenge": "challenge",
        "code_challenge_method": "S256",
        "scope": "mcp",
        "approved_by": _browser_hash(_BROWSER),
    }
    with_exp = {
        **base_claims,
        "exp": int(datetime.now(UTC).timestamp()) + SESSION_TTL_SECONDS,
    }
    tokens = (
        jwt.encode(with_exp, "wrong-key", algorithm="HS256"),
        jwt.encode(with_exp, "s3cr3t", algorithm="HS256"),
        jwt.encode(base_claims, _FLOW_KEY, algorithm="HS256"),
    )
    with patch("oauth.exchange_google_code", new=AsyncMock()) as exchange:
        async with _browser(app) as browser:
            browser.cookies.set("lachesis_oauth_flow", _BROWSER)
            for token in tokens:
                consent = await browser.get("/oauth/consent", params={"flow_key": token})
                approve = await browser.post(
                    "/oauth/authorize/approve",
                    data={"flow_key": token, "csrf": _BROWSER, "decision": "approve"},
                )
                callback = await browser.get(f"/oauth/callback?code=gc&state={token}")
                assert consent.status_code == 400
                assert approve.status_code == 400
                assert callback.status_code == 400
    exchange.assert_not_called()


async def test_expired_flow_is_refused_and_approval_does_not_extend_it(
    app: object, configured
) -> None:
    from oauth import SESSION_TTL_SECONDS, _browser_hash, _sign_flow

    now = int(datetime.now(UTC).timestamp())
    with patch("oauth.exchange_google_code", new=AsyncMock()) as exchange:
        async with _browser(app) as browser:
            _, form = await _consent_form(browser)
            flow = jwt.decode(form["flow_key"], options={"verify_signature": False})
            assert now < flow["exp"] <= now + SESSION_TTL_SECONDS + 5

            approved = await browser.post(
                "/oauth/authorize/approve",
                data={**form, "flow_key": _sign_flow({**flow, "exp": now + 30})},
            )
            assert approved.status_code == 302
            assert (
                jwt.decode(_google_state(approved), options={"verify_signature": False})["exp"]
                == now + 30
            )

            expired = _sign_flow(
                {**flow, "exp": now - 1, "approved_by": _browser_hash(form["csrf"])}
            )
            assert (
                await browser.get("/oauth/consent", params={"flow_key": expired})
            ).status_code == 400
            assert (
                await browser.post("/oauth/authorize/approve", data={**form, "flow_key": expired})
            ).status_code == 400
            assert (
                await browser.get(f"/oauth/callback?code=gc&state={expired}")
            ).status_code == 400
    exchange.assert_not_called()


async def test_pending_flow_refuses_disallowed_redirect_host(
    app: object, configured, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _browser(app) as browser:
        _, form = await _consent_form(browser)
        monkeypatch.setattr("oauth.settings.oauth_allowed_redirect_hosts", "other.example")
        resp = await browser.post("/oauth/authorize/approve", data=form)
    assert resp.status_code == 400


@pytest.mark.parametrize(
    ("override", "refusal"),
    [
        ({"redirect_uri": "https://evil.example/cb"}, "not registered"),
        ({"redirect_uri": ""}, "redirect_uri is required"),
        ({"response_type": "token"}, "response_type=code"),
        ({"code_challenge_method": "plain"}, "S256"),
        ({"code_challenge": ""}, "code_challenge is required"),
        ({}, "Unknown client_id"),
    ],
    ids=[
        "unregistered_redirect_uri",
        "no_redirect_uri",
        "implicit_response_type",
        "plain_challenge",
        "no_challenge",
        "unknown_client",
    ],
)
async def test_authorize_refuses_an_invalid_request(
    app: object, configured, override: dict[str, str], refusal: str
) -> None:
    params = {**_AUTHORIZE_PARAMS, "redirect_uri": "https://client.example/cb?x=1", **override}
    # The one case that overrides nothing is the client that never registered.
    registered = (
        patch("oauth._db.get_oauth_client", return_value=None)
        if not override
        else contextlib.nullcontext()
    )

    with registered:
        async with _browser(app) as client:
            resp = await client.get("/oauth/authorize", params=params)

    assert resp.status_code == 400
    assert refusal in resp.text
    assert "location" not in resp.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("email_verified", [False, True])
async def test_exchange_google_code_never_logs_email_or_google_id(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, email_verified: bool
) -> None:
    monkeypatch.setattr("oauth.settings.google_client_id", "cid")
    monkeypatch.setattr("oauth.settings.google_client_secret", "csecret")
    monkeypatch.setattr("oauth.settings.allowed_email", "allowed@example.com")
    stranger_email = "stranger@evil.example"
    google_sub = "google-sub-987654321"

    from oauth import exchange_google_code

    with respx.mock, caplog.at_level(logging.WARNING, logger="oauth"):
        respx.post("https://oauth2.googleapis.com/token").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id_token": _make_id_token(
                        stranger_email, sub=google_sub, email_verified=email_verified
                    )
                },
            )
        )
        result = await exchange_google_code("authcode", "https://server/oauth/callback")

    assert result is None
    assert caplog.records
    assert stranger_email not in caplog.text
    assert google_sub not in caplog.text


async def test_oauth_callback_never_logs_google_id_or_email_on_upsert_failure(
    app: object, configured, caplog: pytest.LogCaptureFixture
) -> None:
    google_sub = "google-sub-987654321"
    email = "allowed@example.com"
    user = {"id": google_sub, "email": email}

    async with _browser(app) as browser:
        _, form = await _consent_form(browser)
        approved = await browser.post("/oauth/authorize/approve", data=form)
        with (
            patch("oauth.exchange_google_code", new=AsyncMock(return_value=user)),
            patch("oauth._db.upsert_user", side_effect=RuntimeError("db down")),
            caplog.at_level(logging.INFO, logger="oauth"),
        ):
            returned = await browser.get(f"/oauth/callback?code=gc&state={_google_state(approved)}")

    assert returned.status_code == 302
    assert any("upsert_user failed" in r.message for r in caplog.records)
    assert google_sub not in caplog.text
    assert email not in caplog.text

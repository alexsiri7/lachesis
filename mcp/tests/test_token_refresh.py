"""Integration tests for proactive token refresh in the auth middleware."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
import jwt
import pytest
from httpx import ASGITransport
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

SECRET = "test-secret"


def _make_expired_jwt(
    sub: str = "google-sub",
    email: str = "user@example.com",
    lachesis_uid: str | None = None,
    sid: str | None = None,
    audience: str | None = None,
) -> str:
    payload: dict[str, object] = {"sub": sub, "email": email, "exp": int(time.time()) - 1}
    if sid is not None:
        payload["sid"] = sid
    if lachesis_uid is not None:
        payload["lachesis_uid"] = lachesis_uid
    if audience is not None:
        payload["aud"] = audience
    return str(jwt.encode(payload, SECRET, algorithm="HS256"))


def _make_valid_jwt(
    sub: str = "google-sub",
    email: str = "user@example.com",
    lachesis_uid: str | None = "db-uuid-123",
    audience: str | None = None,
) -> str:
    payload: dict[str, object] = {
        "sub": sub,
        "email": email,
        "exp": int(time.time()) + 3600,
    }
    if lachesis_uid is not None:
        payload["lachesis_uid"] = lachesis_uid
    if audience is not None:
        payload["aud"] = audience
    return str(jwt.encode(payload, SECRET, algorithm="HS256"))


async def _echo_handler(request: Request) -> JSONResponse:
    return JSONResponse({"ok": True})


def _make_test_app():
    """Create a simple Starlette app wrapped with the auth middleware for testing."""
    from main import with_user_context

    inner = Starlette(routes=[Route("/mcp", _echo_handler)])
    return with_user_context(inner)


@pytest.fixture(autouse=True)
def _patch_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("auth.settings.secret_key", SECRET)
    monkeypatch.setattr("auth.settings.allowed_email", "user@example.com")
    monkeypatch.setattr("main.settings.mcp_base_url", "https://lachesis.example.com")
    monkeypatch.setattr("main.settings.secret_key", SECRET)
    monkeypatch.setattr("main.settings.allowed_email", "user@example.com")
    # Reset startup check flag between tests
    monkeypatch.setattr("main._startup_check_done", True)


@pytest.fixture()
def app():
    return _make_test_app()


@pytest.mark.asyncio
async def test_expired_token_with_valid_refresh_token_returns_200(app: object) -> None:
    token = _make_expired_jwt(lachesis_uid="db-uuid-123", sid="session-1")
    rt_data = {"user_id": "google-sub", "lachesis_uid": "db-uuid-123", "sid": "session-1"}
    with patch("main._db.get_refresh_token_by_sid", return_value=rt_data) as lookup:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            resp = await client.get(
                "/mcp",
                headers={"Authorization": f"Bearer {token}"},
            )
    assert resp.status_code == 200
    assert "x-lachesis-access-token" in resp.headers
    # Verify the new token is a valid JWT
    new_token = resp.headers["x-lachesis-access-token"]
    payload = jwt.decode(new_token, SECRET, algorithms=["HS256"])
    assert payload["sub"] == "google-sub"
    assert payload["sid"] == "session-1"
    lookup.assert_called_once_with("google-sub", "session-1")


@pytest.mark.asyncio
async def test_expired_token_without_a_session_is_not_refreshed(app: object) -> None:
    token = _make_expired_jwt()
    with patch("main._db.get_refresh_token_by_sid") as lookup:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            resp = await client.get("/mcp", headers={"Authorization": f"Bearer {token}"})
    lookup.assert_not_called()
    assert resp.status_code == 401
    assert resp.json()["error"] == "token_expired"


@pytest.mark.asyncio
async def test_expired_token_with_no_refresh_token_returns_401_with_actionable_message(
    app: object,
) -> None:
    token = _make_expired_jwt(sid="rotated-away")
    with patch("main._db.get_refresh_token_by_sid", return_value=None):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            resp = await client.get(
                "/mcp",
                headers={"Authorization": f"Bearer {token}"},
            )
    assert resp.status_code == 401
    body = resp.json()
    assert body["error"] == "token_expired"
    assert "re-authenticate" in body["description"].lower()


@pytest.mark.asyncio
async def test_expired_token_rejected_when_allowed_email_empty(
    app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("auth.settings.allowed_email", "")
    token = _make_expired_jwt(sid="session-1")
    with patch("main._db.get_refresh_token_by_sid") as lookup:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            resp = await client.get("/mcp", headers={"Authorization": f"Bearer {token}"})
    lookup.assert_not_called()
    assert resp.status_code == 401
    assert resp.json()["error"] == "unauthorized"


@pytest.mark.asyncio
async def test_factory_token_accepted_when_email_allowed(app: object) -> None:
    factory_row = {
        "google_id": "google-sub",
        "email": "user@example.com",
        "lachesis_uid": "db-uuid-123",
    }
    with patch("main._db.resolve_factory_token", return_value=factory_row):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            resp = await client.get("/mcp", headers={"Authorization": "Bearer lft_valid"})
    assert resp.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", ["", "other@example.com"])
async def test_factory_token_rejected_when_email_not_allowed(
    app: object, monkeypatch: pytest.MonkeyPatch, allowed: str
) -> None:
    monkeypatch.setattr("main.settings.allowed_email", allowed)
    factory_row = {
        "google_id": "google-sub",
        "email": "user@example.com",
        "lachesis_uid": "db-uuid-123",
    }
    with patch("main._db.resolve_factory_token", return_value=factory_row):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            resp = await client.get("/mcp", headers={"Authorization": "Bearer lft_valid"})
    assert resp.status_code == 401
    assert resp.json()["error"] == "unauthorized"


@pytest.mark.asyncio
async def test_invalid_token_returns_generic_401(app: object) -> None:
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app),  # type: ignore[arg-type]
        base_url="http://test",
    ) as client:
        resp = await client.get(
            "/mcp",
            headers={"Authorization": "Bearer not.a.valid.jwt"},
        )
    assert resp.status_code == 401
    body = resp.json()
    assert body["error"] == "unauthorized"


@pytest.mark.asyncio
async def test_valid_token_bypasses_refresh_logic(app: object) -> None:
    token = _make_valid_jwt()
    with patch("main._db.get_refresh_token_by_sid") as mock_rt:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            resp = await client.get(
                "/mcp",
                headers={"Authorization": f"Bearer {token}"},
            )
    # Refresh token lookup should never be called for valid tokens
    mock_rt.assert_not_called()
    assert resp.status_code == 200
    assert "x-lachesis-access-token" not in resp.headers


@pytest.mark.asyncio
async def test_web_token_as_bearer_returns_401_whether_live_or_expired(app: object) -> None:
    from auth import WEB_AUDIENCE

    live = _make_valid_jwt(audience=WEB_AUDIENCE)
    expired = _make_expired_jwt(sid="web-session-1", audience=WEB_AUDIENCE)
    rt_data = {"user_id": "google-sub", "lachesis_uid": "db-uuid-123", "sid": "web-session-1"}

    with patch("main._db.get_refresh_token_by_sid", return_value=rt_data) as lookup:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            live_resp = await client.get("/mcp", headers={"Authorization": f"Bearer {live}"})
            expired_resp = await client.get("/mcp", headers={"Authorization": f"Bearer {expired}"})

    lookup.assert_not_called()
    assert live_resp.status_code == 401
    assert expired_resp.status_code == 401
    assert expired_resp.json()["error"] == "unauthorized"


# ---------------------------------------------------------------------------
# Startup health check tests
# ---------------------------------------------------------------------------


def test_startup_check_logs_warning_when_no_tokens(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with patch("main._db.list_active_refresh_tokens", return_value=[]):
        from main import _check_refresh_token_health

        with caplog.at_level(logging.WARNING):
            _check_refresh_token_health()
    assert "no active refresh tokens found" in caplog.text


def test_startup_check_logs_warning_when_expiring_soon(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    expiring_token = {
        "token": "rt-soon",
        "data": {"user_id": "uid"},
        "expires_at": datetime.now(UTC) + timedelta(days=2),
    }
    with patch("main._db.list_active_refresh_tokens", return_value=[expiring_token]):
        from main import _check_refresh_token_health

        with caplog.at_level(logging.WARNING):
            _check_refresh_token_health()
    assert "expiring within" in caplog.text


def test_startup_check_logs_info_when_healthy(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    healthy_token = {
        "token": "rt-healthy",
        "data": {"user_id": "uid"},
        "expires_at": datetime.now(UTC) + timedelta(days=20),
    }
    with patch("main._db.list_active_refresh_tokens", return_value=[healthy_token]):
        from main import _check_refresh_token_health

        with caplog.at_level(logging.INFO):
            _check_refresh_token_health()
    assert "all healthy" in caplog.text


@pytest.mark.asyncio
async def test_middleware_never_logs_sub_or_email(
    app: object, caplog: pytest.LogCaptureFixture
) -> None:
    sub = "google-sub-987654321"
    email = "user@example.com"
    valid_no_uid = _make_valid_jwt(sub=sub, email=email, lachesis_uid=None)
    expired_with_sid = _make_expired_jwt(
        sub=sub, email=email, lachesis_uid="db-uuid-123", sid="session-1"
    )
    rt_data = {"user_id": sub, "lachesis_uid": "db-uuid-123", "sid": "session-1"}

    with caplog.at_level(logging.INFO, logger="main"):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            with patch("main._db.upsert_user", side_effect=RuntimeError("db down")):
                await client.get("/mcp", headers={"Authorization": f"Bearer {valid_no_uid}"})
            with patch("main._db.get_refresh_token_by_sid", return_value=rt_data):
                await client.get("/mcp", headers={"Authorization": f"Bearer {expired_with_sid}"})
            with patch("main._db.get_refresh_token_by_sid", side_effect=RuntimeError("db down")):
                await client.get("/mcp", headers={"Authorization": f"Bearer {expired_with_sid}"})
            with patch("main._db.get_refresh_token_by_sid", return_value=None):
                await client.get("/mcp", headers={"Authorization": f"Bearer {expired_with_sid}"})

    assert len(caplog.records) >= 4
    assert sub not in caplog.text
    assert email not in caplog.text


@pytest.mark.asyncio
async def test_purge_oauth_records_daily_survives_failure() -> None:
    import main
    import oauth

    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)
        if len(sleep_calls) >= 2:
            raise asyncio.CancelledError

    with (
        patch(
            "main._db.purge_oauth_records",
            side_effect=[RuntimeError("db down"), (1, 2)],
        ) as purge_mock,
        patch("main.asyncio.sleep", side_effect=fake_sleep),
        pytest.raises(asyncio.CancelledError),
    ):
        await main._purge_oauth_records_daily()

    assert purge_mock.call_count == 2
    assert purge_mock.call_args_list == [
        ((oauth.UNUSED_CLIENT_TTL_SECONDS, oauth.REFRESH_TOKEN_TTL_SECONDS), {}),
        ((oauth.UNUSED_CLIENT_TTL_SECONDS, oauth.REFRESH_TOKEN_TTL_SECONDS), {}),
    ]
    assert sleep_calls == [main._PURGE_INTERVAL_SECONDS, main._PURGE_INTERVAL_SECONDS]


@pytest.mark.asyncio
async def test_first_request_starts_daily_oauth_purge(
    app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    import main

    monkeypatch.setattr("main._startup_check_done", False)
    started = asyncio.Event()

    async def fake_purge() -> None:
        started.set()

    async def fake_prepare() -> None:
        return None

    with (
        patch("main._check_refresh_token_health"),
        patch("main._prepare_registered_repos", side_effect=fake_prepare),
        patch("main._purge_oauth_records_daily", side_effect=fake_purge),
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
        ) as client:
            resp = await client.get("/ping")
        await asyncio.wait_for(started.wait(), timeout=1.0)
        await asyncio.gather(*list(main._startup_tasks))

    assert resp.status_code == 404

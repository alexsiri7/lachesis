"""What reaches Sentry: errors do, the tokens and emails around them do not."""

from __future__ import annotations

import json
import secrets
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest
import sentry_sdk
from mcp.server.fastmcp import FastMCP
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport
from starlette.testclient import TestClient

import db
import main
import oauth
import web


class _Capture(Transport):
    def __init__(self) -> None:
        super().__init__()
        self.items: list[tuple[str, str]] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        for item in envelope:
            self.items.append((str(item.type), item.payload.get_bytes().decode()))

    def errors(self) -> list[dict[str, Any]]:
        return [json.loads(p)["exception"]["values"][-1] for t, p in self.items if t == "event"]


@pytest.fixture
def sentry() -> Iterator[_Capture]:
    """Sentry as the app starts it, but tracing every request and sending nothing out."""
    capture = _Capture()
    init = sentry_sdk.init

    def capturing_init(**options: Any) -> None:
        init(**{**options, "traces_sample_rate": 1.0, "transport": capture})

    with (
        patch.object(main.settings, "sentry_dsn", "https://public@example.ingest.sentry.io/1"),
        patch("main.sentry_sdk.init", capturing_init),
    ):
        main.start_sentry()
    yield capture
    sentry_sdk.init()


@pytest.fixture
def client(sentry: _Capture) -> TestClient:
    """The sign-in routes, registered after Sentry starts so that it instruments them."""
    server = FastMCP("test")
    oauth.register_routes(server)
    server.custom_route("/web/callback", methods=["GET"])(web.web_callback)
    return TestClient(server.streamable_http_app(), raise_server_exceptions=False)


def _assert_clean(sentry: _Capture, private: dict[str, str]) -> None:
    sentry_sdk.flush()
    assert {"event", "span"} <= {kind for kind, _ in sentry.items}
    sent = "\n".join(payload for _, payload in sentry.items)
    assert [name for name, value in private.items() if value in sent] == []


def test_a_failed_token_refresh_is_reported_without_credentials(
    sentry: _Capture, client: TestClient
) -> None:
    names = ("refresh_token", "code", "code_verifier", "bearer", "cookie", "referer_code", "ip")
    private = {name: secrets.token_hex(16) for name in names}
    db._engine.cache_clear()
    create_engine = db.create_engine

    def sqlite(_url: str, *, hide_parameters: bool = False, **_: Any) -> Any:
        return create_engine("sqlite://", hide_parameters=hide_parameters)

    with (
        patch.object(db.settings, "secret_key", "s" * 40),
        patch.object(db.settings, "database_url", "postgresql://u:p@localhost/db"),
        patch("db.create_engine", sqlite),
    ):
        response = client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                **{k: private[k] for k in ("refresh_token", "code", "code_verifier")},
            },
            headers={
                "Authorization": f"Bearer {private['bearer']}",
                "Cookie": f"other={private['cookie']}",
                "Referer": f"http://localhost/oauth/callback?code={private['referer_code']}",
                "X-Forwarded-For": private["ip"],
            },
        )
    db._engine.cache_clear()
    assert response.status_code == 500
    _assert_clean(sentry, private)
    (error,) = sentry.errors()
    assert error["type"] == "OperationalError"
    assert "no such table: lachesis_refresh_tokens" in error["value"]
    assert error["stacktrace"]["frames"]


def test_a_crashed_sign_in_is_reported_without_its_code_or_email(
    sentry: _Capture, client: TestClient
) -> None:
    private = {name: secrets.token_hex(16) for name in ("code", "state", "access_token")}
    private["email"] = f"{secrets.token_hex(8)}@example.com"

    async def exchange(code: str, redirect_uri: str) -> dict[str, Any]:
        return {"id": "g", "email": private["email"]}

    def crash(user_id: str, email: str, lachesis_uid: str | None, **claims: str) -> str:
        new_access_token = private["access_token"]
        raise RuntimeError(f"cannot sign {len(new_access_token)}")

    with (
        patch("web.exchange_google_code", exchange),
        patch("web.db.upsert_user", return_value={"id": "u"}),
        patch("web.db.upsert_refresh_token"),
        patch("web.create_jwt", crash),
    ):
        response = client.get(
            "/web/callback",
            params={"code": private["code"], "state": private["state"]},
            headers={"Cookie": f"{web._OAUTH_STATE_COOKIE}={private['state']}"},
        )
    assert response.status_code == 500
    _assert_clean(sentry, private)
    (error,) = sentry.errors()
    assert (error["type"], error["value"]) == ("RuntimeError", "cannot sign 32")

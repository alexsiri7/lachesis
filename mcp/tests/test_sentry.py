"""Tests for Sentry error monitoring configuration and PII/secret scrubbing."""

from __future__ import annotations

import importlib
import json
import logging
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest
import sentry_sdk
import sqlalchemy
from sentry_sdk.transport import Transport
from starlette.testclient import TestClient

import db
import main
from oauth import create_jwt


class _CaptureTransport(Transport):
    """In-memory Sentry transport that records serialized envelope items."""

    def __init__(self) -> None:
        super().__init__()
        self.items: list[tuple[str, dict[str, Any], str]] = []

    def capture_envelope(self, envelope: Any) -> None:
        for item in envelope:
            raw = item.payload.get_bytes().decode("utf-8", errors="replace")
            item_type = str(item.headers.get("type", ""))
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = {}
            self.items.append((item_type, parsed, raw))


@pytest.fixture()
def sentry_capture() -> Iterator[_CaptureTransport]:
    """Initialize Sentry before reloading main so middleware and routes instrument as in prod."""
    transport = _CaptureTransport()
    opts = main._sentry_options("https://public@example.ingest.sentry.io/1")
    opts["traces_sample_rate"] = 1.0
    sentry_sdk.init(**opts, transport=transport)
    importlib.reload(main)
    try:
        yield transport
    finally:
        sentry_sdk.init()
        importlib.reload(main)


def test_sentry_init_invoked_when_dsn_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    """Configuring SENTRY_DSN initializes Sentry before FastMCP builds routes."""
    with patch("sentry_sdk.init") as mock_init:
        main._init_sentry("")
        mock_init.assert_not_called()

    events: list[str] = []
    init_kwargs: dict[str, Any] = {}
    orig_fastmcp = main.FastMCP

    def record_init(**kwargs: Any) -> None:
        events.append("init")
        init_kwargs.update(kwargs)

    def record_fastmcp(*args: Any, **kwargs: Any) -> Any:
        events.append("fastmcp")
        return orig_fastmcp(*args, **kwargs)

    monkeypatch.setattr(main.settings, "sentry_dsn", "https://public@example.ingest.sentry.io/42")
    monkeypatch.setattr(sentry_sdk, "init", record_init)
    monkeypatch.setattr("mcp.server.fastmcp.FastMCP", record_fastmcp)
    try:
        importlib.reload(main)
        assert events[:2] == ["init", "fastmcp"]
        assert init_kwargs["dsn"] == "https://public@example.ingest.sentry.io/42"
        assert init_kwargs["send_default_pii"] is False
        assert init_kwargs["include_local_variables"] is False
        assert init_kwargs["before_send"] is main._scrub_sentry_event
        assert init_kwargs["before_send_transaction"] is main._scrub_sentry_event
    finally:
        monkeypatch.undo()
        importlib.reload(main)


def test_error_reporting_works_when_configured(sentry_capture: _CaptureTransport) -> None:
    """Exceptions still reach Sentry with environment, type, message, and frames intact."""
    client = TestClient(main.app, raise_server_exceptions=False)
    with patch("main._db.ping", side_effect=RuntimeError("database unreachable")):
        resp = client.get("/healthz?probe=ready")
    assert resp.status_code == 503

    try:
        raise RuntimeError("expected diagnostic failure")
    except RuntimeError as exc:
        sentry_sdk.capture_exception(exc)

    error_events = [parsed for typ, parsed, _ in sentry_capture.items if typ == "event"]
    assert len(error_events) == 1
    event = error_events[0]
    assert event["environment"] == "production"
    exc_val = event["exception"]["values"][0]
    assert exc_val["type"] == "RuntimeError"
    assert exc_val["value"] == "expected diagnostic failure"
    assert exc_val["stacktrace"]["frames"]


def test_frame_locals_not_captured_on_oauth_or_token_error(
    sentry_capture: _CaptureTransport,
) -> None:
    """Refresh tokens, access tokens, Google responses, and emails never appear in frame vars."""
    refresh_token = "rt-secret-frame-value"  # noqa: S105
    access_token = "at-secret-frame-value"  # noqa: S105
    new_access_token = "nat-secret-frame-value"  # noqa: S105
    email = "author-secret@example.com"
    google_token_response = {
        "access_token": "google-at-secret",
        "refresh_token": "google-rt-secret",
        "id_token": "google-id-secret",
    }

    def _boom() -> None:
        # Keep secrets referenced in local scope when the exception is raised.
        _ = (refresh_token, access_token, new_access_token, email, google_token_response)
        raise RuntimeError("unexpected token processing error")

    try:
        _boom()
    except RuntimeError as exc:
        sentry_sdk.capture_exception(exc)

    events = [item for item in sentry_capture.items if item[0] == "event"]
    assert len(events) == 1
    _, parsed, raw = events[0]
    for secret in (
        "rt-secret-frame-value",
        "at-secret-frame-value",
        "nat-secret-frame-value",
        "author-secret@example.com",
        "google-at-secret",
        "google-rt-secret",
        "google-id-secret",
    ):
        assert secret not in raw
    for frame in parsed["exception"]["values"][0]["stacktrace"]["frames"]:
        assert "vars" not in frame


def test_oauth_callback_query_strings_stripped_from_events_and_transactions(
    sentry_capture: _CaptureTransport,
) -> None:
    """OAuth callback query parameters never leave in error or transaction events."""
    client = TestClient(
        main.app,
        raise_server_exceptions=False,
        cookies={"lachesis_oauth_flow": "cook"},
    )
    with (
        patch(
            "oauth._pending_flow",
            return_value={"redirect_uri": "https://claude.ai/cb", "approved_by": "cook"},
        ),
        patch("oauth.cleanup_and_pop", side_effect=RuntimeError("callback failure")),
    ):
        resp = client.get("/oauth/callback?code=oauth-secret-code&state=oauth-secret-state")
    assert resp.status_code == 500

    types = {typ for typ, _, _ in sentry_capture.items}
    assert {"event", "transaction"} <= types
    for _typ, parsed, raw in sentry_capture.items:
        assert "oauth-secret-code" not in raw
        assert "oauth-secret-state" not in raw
        if "request" in parsed:
            assert not parsed["request"].get("query_string")
            assert "cookies" not in parsed["request"]


def test_web_callback_query_strings_stripped(sentry_capture: _CaptureTransport) -> None:
    """Web OAuth callback query parameters and session cookies are excluded."""
    client = TestClient(
        main.app,
        raise_server_exceptions=False,
        cookies={"lachesis_oauth_state": "web-secret-state"},
    )
    with patch("web.exchange_google_code", side_effect=RuntimeError("web callback failure")):
        resp = client.get("/web/callback?code=web-secret-code&state=web-secret-state")
    assert resp.status_code == 500

    types = {typ for typ, _, _ in sentry_capture.items}
    assert {"event", "transaction"} <= types
    for _typ, parsed, raw in sentry_capture.items:
        assert "web-secret-code" not in raw
        assert "web-secret-state" not in raw
        if "request" in parsed:
            assert not parsed["request"].get("query_string")
            assert "cookies" not in parsed["request"]


def test_uvicorn_access_log_does_not_leak_oauth_query_strings(
    sentry_capture: _CaptureTransport,
) -> None:
    """Uvicorn access logs must not send OAuth callback code or state as Sentry breadcrumbs."""
    logging.getLogger("uvicorn.access").warning(
        "GET /oauth/callback?code=uvicorn-oauth-code&state=uvicorn-oauth-state"
    )
    sentry_sdk.capture_message("probe")

    events = [item for item in sentry_capture.items if item[0] == "event"]
    assert len(events) == 1
    for _typ, parsed, raw in sentry_capture.items:
        assert "uvicorn-oauth-code" not in raw
        assert "uvicorn-oauth-state" not in raw
        crumbs = parsed.get("breadcrumbs", {}).get("values", [])
        assert all(crumb.get("category") != "uvicorn.access" for crumb in crumbs)


def test_token_endpoint_and_consent_bodies_scrubbed(
    sentry_capture: _CaptureTransport,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OAuth request bodies and referers reach Sentry with secrets scrubbed, never omitted."""
    monkeypatch.setattr(main.settings, "secret_key", "test-secret")
    client = TestClient(main.app, raise_server_exceptions=False)
    with patch("oauth._db.get_refresh_token", side_effect=RuntimeError("db failure")):
        resp = client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": "rt-form-secret",
                "code": "code-form-secret",
                "code_verifier": "verifier-form-secret",
                "client_secret": "cs-form-secret",
            },
            headers={
                "Authorization": "Bearer bearer-header-secret",
                "Referer": "https://lachesis.example/oauth/consent?flow_key=ref-flow-secret",
            },
        )
    assert resp.status_code == 500

    token_items = list(sentry_capture.items)
    types = {typ for typ, _, _ in token_items}
    assert {"event", "transaction"} <= types
    for _typ, parsed, raw in token_items:
        data = parsed["request"]["data"]
        assert data["grant_type"] == "refresh_token"
        for field in ("refresh_token", "code", "code_verifier", "client_secret"):
            assert data[field] == "[Filtered]"
        assert parsed["request"]["headers"]["referer"] == "https://lachesis.example/oauth/consent"
        for secret in (
            "rt-form-secret",
            "code-form-secret",
            "verifier-form-secret",
            "cs-form-secret",
            "bearer-header-secret",
            "ref-flow-secret",
        ):
            assert secret not in raw

    sentry_capture.items.clear()
    with patch("oauth._pending_flow", side_effect=RuntimeError("consent failure")):
        approve_resp = client.post(
            "/oauth/authorize/approve",
            data={
                "flow_key": "approve-flow-secret",
                "csrf": "approve-csrf-secret",
                "decision": "approve",
            },
        )
    assert approve_resp.status_code == 500
    approve_items = list(sentry_capture.items)
    assert {"event", "transaction"} <= {typ for typ, _, _ in approve_items}
    for _typ, parsed, raw in approve_items:
        data = parsed["request"]["data"]
        assert data["flow_key"] == "[Filtered]"
        assert data["csrf"] == "[Filtered]"
        assert "approve-flow-secret" not in raw
        assert "approve-csrf-secret" not in raw


def test_db_error_hides_refresh_token_and_email_parameters(
    sentry_capture: _CaptureTransport,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failing token statements still send error events without parameter values."""
    monkeypatch.setattr(main.settings, "secret_key", "test-secret")
    monkeypatch.setattr(db.settings, "database_url", "postgresql://u:p@localhost:5432/db")

    real_create_engine = sqlalchemy.create_engine

    def _sqlite_with_prod_options(_url: str, **kwargs: Any) -> sqlalchemy.Engine:
        kwargs.pop("pool_size", None)
        kwargs.pop("max_overflow", None)
        return real_create_engine("sqlite:///:memory:", **kwargs)

    db._engine.cache_clear()
    try:
        with patch("db.create_engine", side_effect=_sqlite_with_prod_options):
            engine = db._engine()
        client = TestClient(main.app, raise_server_exceptions=False)
        with patch("db._engine", return_value=engine):
            r_refresh = client.post(
                "/oauth/token",
                data={"grant_type": "refresh_token", "refresh_token": "rt-db-secret"},
            )
            assert r_refresh.status_code == 500

            with patch(
                "oauth.cleanup_and_pop",
                return_value={
                    "user_id": "uid-1",
                    "email": "author-db-secret@example.com",
                    "lachesis_uid": "luid-1",
                    "redirect_uri": "https://claude.ai/cb",
                    "code_challenge_method": "plain",
                    "client_id": "client-1",
                    "scope": "mcp",
                },
            ):
                r_code = client.post(
                    "/oauth/token",
                    data={
                        "grant_type": "authorization_code",
                        "code": "auth-code-1",
                        "redirect_uri": "https://claude.ai/cb",
                        "client_id": "client-1",
                    },
                )
            assert r_code.status_code == 500
    finally:
        db._engine.cache_clear()

    error_events = [parsed for typ, parsed, _ in sentry_capture.items if typ == "event"]
    assert len(error_events) == 2
    for _typ, _parsed, raw in sentry_capture.items:
        assert "rt-db-secret" not in raw
        assert "author-db-secret@example.com" not in raw


def test_malformed_host_and_referer_do_not_drop_events(
    sentry_capture: _CaptureTransport,
) -> None:
    """Unparsable Host or Referer headers neither drop events nor leak OAuth queries."""
    client = TestClient(main.app, raise_server_exceptions=False)

    with patch("oauth._pending_flow", side_effect=RuntimeError("oauth boom")):
        oauth_resp = client.get(
            "/oauth/callback?code=malformed-host-code&state=malformed-host-state",
            headers={
                "Host": "[",
                "Referer": "http://[/oauth/consent?flow_key=malformed-flow-secret",
            },
        )
    assert oauth_resp.status_code == 500
    oauth_items = list(sentry_capture.items)
    assert {"event", "transaction"} <= {typ for typ, _, _ in oauth_items}
    for _typ, parsed, raw in oauth_items:
        assert not parsed["request"].get("query_string")
        assert parsed["request"]["headers"]["referer"] == "http://[/oauth/consent"
        assert "malformed-host-code" not in raw
        assert "malformed-host-state" not in raw
        assert "malformed-flow-secret" not in raw

    sentry_capture.items.clear()
    with patch("web._render", side_effect=RuntimeError("web render boom")):
        web_resp = client.get(
            "/web/login?reason=expired",
            headers={"Host": "[", "Referer": "http://[bad"},
        )
    assert web_resp.status_code == 500
    web_items = list(sentry_capture.items)
    assert {"event", "transaction"} <= {typ for typ, _, _ in web_items}
    for _typ, parsed, _raw in web_items:
        assert parsed["request"]["query_string"] == "reason=expired"


def test_mcp_tool_call_span_scrubs_ntfy_token(
    sentry_capture: _CaptureTransport,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sampled MCP tool-call spans filter the ntfy token argument."""
    monkeypatch.setattr(main.settings, "secret_key", "test-secret")
    monkeypatch.setattr(main.settings, "allowed_email", "author@example.com")
    token = create_jwt("google-sub-1", "author@example.com", "db-uid-1")

    with TestClient(main.app, raise_server_exceptions=False) as client:
        with patch(
            "tools.notifications.db.set_ntfy_config",
            return_value={
                "server": "https://ntfy.sh",
                "topic": "lachesis-alerts",
                "token": "ntfy-secret-token",
            },
        ) as mock_set_ntfy:
            resp = client.post(
                "/mcp",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "set_ntfy_config",
                        "arguments": {
                            "topic": "lachesis-alerts",
                            "server": "https://ntfy.sh",
                            "token": "ntfy-secret-token",
                        },
                    },
                },
            )
    assert resp.status_code == 200
    mock_set_ntfy.assert_called_once_with(
        "db-uid-1", "https://ntfy.sh", "lachesis-alerts", "ntfy-secret-token"
    )

    mcp_spans = [
        span
        for typ, parsed, _ in sentry_capture.items
        if typ == "transaction"
        for span in parsed.get("spans", [])
        if span.get("op") == "mcp.server"
    ]
    assert len(mcp_spans) == 1
    assert mcp_spans[0]["data"]["mcp.request.argument.token"] == "[Filtered]"
    for _typ, _parsed, raw in sentry_capture.items:
        assert "ntfy-secret-token" not in raw


@pytest.mark.parametrize(
    ("arguments", "secret"),
    [
        ({"token": "ntfy-missing-topic-secret"}, "ntfy-missing-topic-secret"),
        ({"topic": "alerts", "token": ["ntfy-list-secret"]}, "ntfy-list-secret"),
        ({"topic": "alerts", "token": {"key": "ntfy-obj-secret"}}, "ntfy-obj-secret"),
        ({"topic": "alerts", "token": 987654321}, "987654321"),
        (
            {"token": "ntfy-bracket-secret], input_type=str]"},
            "ntfy-bracket-secret",
        ),
    ],
)
def test_mcp_tool_validation_error_scrubs_ntfy_token(
    sentry_capture: _CaptureTransport,
    monkeypatch: pytest.MonkeyPatch,
    arguments: dict[str, Any],
    secret: str,
) -> None:
    """Failed set_ntfy_config argument validation sends the error without echoing input values."""
    monkeypatch.setattr(main.settings, "secret_key", "test-secret")
    monkeypatch.setattr(main.settings, "allowed_email", "author@example.com")
    token = create_jwt("google-sub-1", "author@example.com", "db-uid-1")

    with TestClient(main.app, raise_server_exceptions=False) as client:
        resp = client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "set_ntfy_config", "arguments": arguments},
            },
        )
    assert resp.status_code == 200

    error_events = [parsed for typ, parsed, _ in sentry_capture.items if typ == "event"]
    assert len(error_events) == 1
    assert any(val["type"] == "ValidationError" for val in error_events[0]["exception"]["values"])
    for _typ, _parsed, raw in sentry_capture.items:
        assert secret not in raw
        assert "input_value=" not in raw


def test_non_oauth_query_string_preserved_in_before_send() -> None:
    """Non-OAuth request query strings are not stripped by _scrub_sentry_event."""
    event: dict[str, Any] = {
        "request": {
            "url": "https://lachesis.example/web/login",
            "query_string": "reason=expired",
        }
    }
    scrubbed = main._scrub_sentry_event(event, {})  # type: ignore[arg-type]
    assert scrubbed["request"]["query_string"] == "reason=expired"

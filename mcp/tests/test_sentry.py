"""Tests for Sentry error monitoring configuration and PII/secret scrubbing."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest
import sentry_sdk
from sentry_sdk.transport import Transport
from starlette.testclient import TestClient

import main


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
    transport = _CaptureTransport()
    opts = main._sentry_options("https://public@example.ingest.sentry.io/1")
    opts["traces_sample_rate"] = 1.0
    sentry_sdk.init(**opts, transport=transport)
    try:
        yield transport
    finally:
        sentry_sdk.init()


def test_sentry_options_explicit_privacy_defaults() -> None:
    """Sentry options disable local variables and default PII and install scrubbers."""
    opts = main._sentry_options("https://public@example.ingest.sentry.io/1")
    assert opts["send_default_pii"] is False
    assert opts["include_local_variables"] is False
    assert opts["before_send"] is main._scrub_sentry_event
    assert opts["before_send_transaction"] is main._scrub_sentry_event
    assert opts["event_scrubber"] is not None


def test_sentry_init_invoked_when_dsn_configured() -> None:
    """Configuring SENTRY_DSN initializes Sentry with the hardened options."""
    with patch("sentry_sdk.init") as mock_init:
        main._init_sentry("")
        mock_init.assert_not_called()

        main._init_sentry("https://public@example.ingest.sentry.io/42")
        mock_init.assert_called_once()
        kwargs = mock_init.call_args.kwargs
        assert kwargs["dsn"] == "https://public@example.ingest.sentry.io/42"
        assert kwargs["send_default_pii"] is False
        assert kwargs["include_local_variables"] is False
        assert kwargs["before_send"] is main._scrub_sentry_event
        assert kwargs["before_send_transaction"] is main._scrub_sentry_event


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


def test_token_endpoint_body_and_extended_denylist_scrubbed(
    sentry_capture: _CaptureTransport,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Extended denylist and OAuth scrubbers filter token names, emails, and headers."""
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
                "X-Lachesis-Access-Token": "x-lachesis-secret",
                "Referer": "https://lachesis.example/oauth/consent?flow_key=ref-flow-secret",
            },
        )
    assert resp.status_code == 500

    types = {typ for typ, _, _ in sentry_capture.items}
    assert {"event", "transaction"} <= types
    for secret in (
        "rt-form-secret",
        "code-form-secret",
        "verifier-form-secret",
        "cs-form-secret",
        "bearer-header-secret",
        "x-lachesis-secret",
        "ref-flow-secret",
    ):
        for _typ, _parsed, raw in sentry_capture.items:
            assert secret not in raw


def test_extended_scrubber_filters_extra_user_and_breadcrumbs(
    sentry_capture: _CaptureTransport,
) -> None:
    """Extra context, user email, and breadcrumbs with token-named keys are scrubbed."""
    with sentry_sdk.new_scope() as scope:
        scope.set_user({"id": "u1", "email": "private@example.com", "ip_address": "1.2.3.4"})
        scope.set_extra("refresh_token", "rt-extra-secret")
        scope.set_extra("access_token", "at-extra-secret")
        scope.set_extra("new_access_token", "nat-extra-secret")
        scope.set_extra("nested", {"id_token": "id-extra-secret"})
        scope.add_breadcrumb(
            category="http",
            data={
                "url": "https://lachesis.example/oauth/authorize?client_id=c&state=crumb-state",
                "http.query": "client_id=c&state=crumb-state",
                "access_token": "crumb-at-secret",
            },
        )
        sentry_sdk.capture_message("diagnostic check")

    events = [item for item in sentry_capture.items if item[0] == "event"]
    assert len(events) == 1
    _, parsed, raw = events[0]
    for secret in (
        "private@example.com",
        "1.2.3.4",
        "rt-extra-secret",
        "at-extra-secret",
        "nat-extra-secret",
        "id-extra-secret",
        "crumb-state",
        "crumb-at-secret",
    ):
        assert secret not in raw
    assert parsed["extra"]["refresh_token"] == "[Filtered]"
    assert parsed["extra"]["access_token"] == "[Filtered]"
    assert parsed["extra"]["new_access_token"] == "[Filtered]"
    assert parsed["extra"]["nested"]["id_token"] == "[Filtered]"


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

"""Operations: error reporting strips secrets, and health probes guard deploys."""

from __future__ import annotations

import gzip
import http.server
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx

from harness import Lachesis, scenario, second_app


@contextmanager
def _sentry_sink() -> Iterator[tuple[str, list[str]]]:
    """Local HTTP collector capturing raw Sentry envelopes."""
    envelopes: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(length) if length else b""
            if self.headers.get("content-encoding") == "gzip":
                raw = gzip.decompress(raw)
            envelopes.append(raw.decode("utf-8", errors="replace"))
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://public@127.0.0.1:{server.server_port}/1", envelopes
    finally:
        server.shutdown()
        server.server_close()


@scenario("operations", "A sign-in request crashes")
def test_a_sign_in_request_crashes(lachesis: Lachesis, tmp_path: Path) -> None:
    query_code = "secret-query-code-value"
    body_refresh = "secret-refresh-token-value"
    body_code = "secret-body-code-value"
    cookie_secret = "secret-cookie-value"

    with _sentry_sink() as (dsn, envelopes):
        with second_app(tmp_path, {"SENTRY_DSN": dsn}) as base_url:
            response = httpx.post(
                f"{base_url}/oauth/token",
                params={"code": query_code},
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": body_refresh,
                    "code": body_code,
                },
                headers={
                    "Authorization": f"Bearer {lachesis.token}",
                    "Cookie": f"session={cookie_secret}",
                },
            )
            assert response.status_code == 500
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not any('"exception"' in e for e in envelopes):
                time.sleep(0.05)

    captured = "\n".join(envelopes)
    assert '"exception"' in captured
    for secret in (
        query_code,
        body_refresh,
        body_code,
        cookie_secret,
        lachesis.token,
        "acceptance@example.com",
    ):
        assert secret not in captured


@scenario("operations", "Deployed without an author account")
def test_deployed_without_an_author_account(tmp_path: Path) -> None:
    with second_app(tmp_path, {"ALLOWED_EMAIL": ""}) as base_url:
        ping = httpx.get(f"{base_url}/ping")

    assert ping.status_code == 503
    assert "ALLOWED_EMAIL" in ping.json()["error"]


@scenario("operations", "Decision rules cannot run")
def test_decision_rules_cannot_run(tmp_path: Path) -> None:
    with second_app(tmp_path, {}, rules=False) as base_url:
        ping = httpx.get(f"{base_url}/ping")

    assert ping.status_code == 503
    assert "rules" in ping.json()["error"].lower()


@scenario("operations", "Database unreachable")
def test_database_unreachable(tmp_path: Path) -> None:
    with second_app(tmp_path, {}) as base_url:
        ping = httpx.get(f"{base_url}/ping")
        healthz = httpx.get(f"{base_url}/healthz")

    assert ping.status_code == 200
    assert healthz.status_code == 503
    assert healthz.json() == {"ok": False, "db": "unavailable"}

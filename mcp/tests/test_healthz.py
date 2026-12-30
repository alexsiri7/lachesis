"""Tests for the /healthz endpoint in mcp/main.py."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

import main  # FastMCP ASGI app


@pytest.fixture()
def client():
    return TestClient(main.app)


def test_healthz_ok(client: TestClient) -> None:
    """Returns 200 and db=ok when ping succeeds."""
    with patch("main._db.ping"):  # ping returns None (success)
        resp = client.get("/healthz")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["db"] == "ok"


def test_healthz_db_failure(client: TestClient) -> None:
    """Returns 503 and fixed db='unavailable' without exposing exception text."""
    with patch("main._db.ping", side_effect=Exception("connection refused")):
        resp = client.get("/healthz")
    assert resp.status_code == 503
    body = resp.json()
    assert body == {"ok": False, "db": "unavailable"}
    assert "connection refused" not in resp.text


def test_ping(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Returns 200 without touching the DB."""
    monkeypatch.setattr("main.settings.allowed_email", "user@example.com")
    resp = client.get("/ping")
    assert resp.status_code == 200
    assert resp.json()["ok"] is True


def test_ping_fails_where_the_proved_rules_cannot_run(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deployment that cannot answer them must not replace the one that can."""
    monkeypatch.setattr("main.settings.allowed_email", "user@example.com")
    with patch("main.proved.works", return_value=False):
        resp = client.get("/ping")
    assert resp.status_code == 503
    assert resp.json()["ok"] is False


@pytest.mark.parametrize("allowed", ["", "   "])
def test_ping_fails_when_allowed_email_empty(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, allowed: str
) -> None:
    """A deployment without ALLOWED_EMAIL must fail the health check."""
    monkeypatch.setattr("main.settings.allowed_email", allowed)
    resp = client.get("/ping")
    assert resp.status_code == 503
    assert resp.json()["ok"] is False


def test_ping_no_auth_required(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Liveness probe must succeed even with an invalid/missing bearer token."""
    monkeypatch.setattr("main.settings.allowed_email", "user@example.com")
    resp = client.get("/ping", headers={"Authorization": "Bearer invalid-token"})
    assert resp.status_code == 200
    assert resp.json()["ok"] is True

"""Tests for default DNS-rebinding / Host-header protection on /mcp."""

from __future__ import annotations

import logging

import pytest
from mcp.server.fastmcp import FastMCP
from starlette.testclient import TestClient

import main

_INIT_PAYLOAD = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "test-client", "version": "1.0"},
    },
}
_MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


@pytest.mark.parametrize(
    ("base_url", "expected_host"),
    [
        ("https://lachesis.interstellarai.net", "lachesis.interstellarai.net"),
        ("https://lachesis.interstellarai.net/some/path", "lachesis.interstellarai.net"),
        ("https://Lachesis.Example.com", "lachesis.example.com"),
        ("http://127.0.0.1:54321", "127.0.0.1:54321"),
        ("http://localhost:8000", "localhost:8000"),
        ("http://[::1]:8000", "[::1]:8000"),
        ("  https://user:pass@lachesis.example.com:8443/  ", "lachesis.example.com:8443"),
    ],
)
def test_unset_allowed_hosts_defaults_to_base_url_host(base_url: str, expected_host: str) -> None:
    ts = main._build_transport_security("", base_url)
    assert ts.enable_dns_rebinding_protection is True
    assert ts.allowed_hosts == [expected_host]
    assert ts.allowed_origins == []


def test_whitespace_only_allowed_hosts_falls_back_to_base_url() -> None:
    ts = main._build_transport_security(" ,  , ", "https://lachesis.example.com")
    assert ts.enable_dns_rebinding_protection is True
    assert ts.allowed_hosts == ["lachesis.example.com"]


def test_explicit_allowed_hosts_remains_authoritative() -> None:
    ts = main._build_transport_security(
        "custom.example.com, internal.local:8443",
        "https://lachesis.example.com",
    )
    assert ts.enable_dns_rebinding_protection is True
    assert ts.allowed_hosts == ["custom.example.com", "internal.local:8443"]


@pytest.mark.parametrize("base_url", ["", "   ", "not-a-url", "http://[::1", "http://x:bad"])
def test_empty_or_invalid_base_url_fails_closed(
    base_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="main"):
        ts = main._build_transport_security("", base_url)
    assert ts.enable_dns_rebinding_protection is True
    assert ts.allowed_hosts == []
    assert ts.allowed_origins == []
    assert "no allowed hosts" in caplog.text


def test_module_instance_enables_dns_rebinding_protection() -> None:
    ts = main.mcp.settings.transport_security
    assert ts is not None
    assert ts.enable_dns_rebinding_protection is True


def test_mcp_endpoint_enforces_default_base_url_host_and_rejects_origin() -> None:
    ts = main._build_transport_security("", "https://lachesis.example.com")
    server = FastMCP("test", stateless_http=True, json_response=True, transport_security=ts)
    with TestClient(
        server.streamable_http_app(), base_url="https://lachesis.example.com"
    ) as client:
        ok = client.post("/mcp", json=_INIT_PAYLOAD, headers=_MCP_HEADERS)
        bad_host = client.post(
            "/mcp",
            json=_INIT_PAYLOAD,
            headers={**_MCP_HEADERS, "Host": "evil.example"},
        )
        with_origin = client.post(
            "/mcp",
            json=_INIT_PAYLOAD,
            headers={**_MCP_HEADERS, "Origin": "https://evil.example"},
        )

    assert ok.status_code == 200
    assert bad_host.status_code == 421
    assert with_origin.status_code == 403


def test_mcp_endpoint_enforces_base_url_with_port() -> None:
    ts = main._build_transport_security("", "http://127.0.0.1:54321")
    server = FastMCP("test", stateless_http=True, json_response=True, transport_security=ts)
    with TestClient(server.streamable_http_app(), base_url="http://127.0.0.1:54321") as client:
        ok = client.post("/mcp", json=_INIT_PAYLOAD, headers=_MCP_HEADERS)
        wrong_port = client.post(
            "/mcp",
            json=_INIT_PAYLOAD,
            headers={**_MCP_HEADERS, "Host": "127.0.0.1:9999"},
        )

    assert ok.status_code == 200
    assert wrong_port.status_code == 421


def test_mcp_endpoint_refuses_all_hosts_when_both_settings_empty() -> None:
    ts = main._build_transport_security("", "")
    server = FastMCP("test", stateless_http=True, json_response=True, transport_security=ts)
    with TestClient(server.streamable_http_app(), base_url="http://localhost:8000") as client:
        resp = client.post("/mcp", json=_INIT_PAYLOAD, headers=_MCP_HEADERS)

    assert resp.status_code == 421


def test_mcp_endpoint_respects_explicit_allowed_hosts_override() -> None:
    ts = main._build_transport_security("override.example.com", "https://lachesis.example.com")
    server = FastMCP("test", stateless_http=True, json_response=True, transport_security=ts)
    with TestClient(
        server.streamable_http_app(), base_url="https://override.example.com"
    ) as client:
        allowed = client.post("/mcp", json=_INIT_PAYLOAD, headers=_MCP_HEADERS)
        base_rejected = client.post(
            "/mcp",
            json=_INIT_PAYLOAD,
            headers={**_MCP_HEADERS, "Host": "lachesis.example.com"},
        )

    assert allowed.status_code == 200
    assert base_rejected.status_code == 421


def test_ping_route_unaffected_by_host_header(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("main.settings.allowed_email", "user@example.com")
    with TestClient(main.app) as client:
        resp = client.get("/ping", headers={"Host": "healthcheck.railway.app"})

    assert resp.status_code == 200
    assert resp.json() == {"ok": True}

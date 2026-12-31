"""Tests for mcp/notify.py — best-effort ntfy delivery and per-requirement dedupe."""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from unittest.mock import AsyncMock, patch

import httpcore
import httpx
import pytest
from pytest_httpx import HTTPXMock

import notify

_CONFIG = {"server": "https://ntfy.example", "topic": "lachesis", "token": ""}


@pytest.fixture()
def configured():
    """Report a configured topic for every get_ntfy_config call."""
    with patch("notify.db.get_ntfy_config", return_value=dict(_CONFIG)) as mock:
        yield mock


# ---------------------------------------------------------------------------
# send
# ---------------------------------------------------------------------------


async def test_send_posts_to_server_and_topic(configured: object, httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response()
    delivered = await notify.send("uid", title="Landed", body="Go and try it")

    assert delivered is True
    request = httpx_mock.get_requests()[0]
    assert str(request.url) == "https://ntfy.example/lachesis"
    assert request.headers["Title"] == "Landed"
    assert request.content == b"Go and try it"


async def test_send_carries_click_and_tags(configured: object, httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response()
    await notify.send(
        "uid",
        title="Landed",
        body="body",
        click="https://github.com/owner/repo/blob/main/requirements/026-x.md",
        tags=["rocket", "tada"],
    )

    request = httpx_mock.get_requests()[0]
    assert request.headers["Click"].endswith("requirements/026-x.md")
    assert request.headers["Tags"] == "rocket,tada"


async def test_send_omits_priority_by_default(configured: object, httpx_mock: HTTPXMock) -> None:
    """An ordinary notification must arrive at ntfy's own default priority."""
    httpx_mock.add_response()
    await notify.send("uid", title="Landed", body="body")

    assert "Priority" not in httpx_mock.get_requests()[0].headers


async def test_send_carries_priority(configured: object, httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response()
    await notify.send("uid", title="Failed to deploy", body="body", priority="high")

    assert httpx_mock.get_requests()[0].headers["Priority"] == "high"


async def test_send_authenticates_when_token_configured(httpx_mock: HTTPXMock) -> None:
    config = dict(_CONFIG, token="tk_secret")
    httpx_mock.add_response()
    with patch("notify.db.get_ntfy_config", return_value=config):
        await notify.send("uid", title="Landed", body="body")

    assert httpx_mock.get_requests()[0].headers["Authorization"] == "Bearer tk_secret"


async def test_send_encodes_non_ascii_title(configured: object, httpx_mock: HTTPXMock) -> None:
    """An em dash in a requirement title must not break the request in httpx."""
    httpx_mock.add_response()
    delivered = await notify.send("uid", title="Push notification — landed", body="body")

    assert delivered is True
    assert httpx_mock.get_requests()[0].headers["Title"] == (
        "=?utf-8?q?Push_notification_=E2=80=94_landed?="
    )


async def test_send_does_not_fold_a_long_non_ascii_title(
    configured: object, httpx_mock: HTTPXMock
) -> None:
    """RFC 2047 encoding folds past 78 chars by default, and a newline breaks the header."""
    httpx_mock.add_response()
    title = "Push notification when a requirement lands in production — landed"
    await notify.send("uid", title=title, body="b")

    assert "\n" not in httpx_mock.get_requests()[0].headers["Title"]


async def test_send_tolerates_trailing_slash_on_server(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response()
    with patch(
        "notify.db.get_ntfy_config", return_value=dict(_CONFIG, server="https://n.example/")
    ):
        await notify.send("uid", title="t", body="b")

    assert str(httpx_mock.get_requests()[0].url) == "https://n.example/lachesis"


# --- no topic configured ---------------------------------------------------


async def test_send_is_inert_when_no_topic(httpx_mock: HTTPXMock) -> None:
    with patch("notify.db.get_ntfy_config", return_value=dict(_CONFIG, topic="")):
        delivered = await notify.send("uid", title="t", body="b")

    assert delivered is False
    assert httpx_mock.get_requests() == []


async def test_send_is_inert_when_never_configured(httpx_mock: HTTPXMock) -> None:
    with patch("notify.db.get_ntfy_config", return_value=None):
        delivered = await notify.send("uid", title="t", body="b")

    assert delivered is False
    assert httpx_mock.get_requests() == []


# --- failures never reach the caller ---------------------------------------


async def test_send_logs_and_drops_unreachable_endpoint(
    configured: object, httpx_mock: HTTPXMock, caplog: pytest.LogCaptureFixture
) -> None:
    httpx_mock.add_exception(httpx.ConnectError("no route to host"))
    with caplog.at_level(logging.WARNING, logger="notify"):
        delivered = await notify.send("uid", title="t", body="b")

    assert delivered is False
    assert "delivery to https://ntfy.example/lachesis failed" in caplog.text


async def test_send_logs_and_drops_error_status(
    configured: object, httpx_mock: HTTPXMock, caplog: pytest.LogCaptureFixture
) -> None:
    httpx_mock.add_response(status_code=500)
    with caplog.at_level(logging.WARNING, logger="notify"):
        delivered = await notify.send("uid", title="t", body="b")

    assert delivered is False
    assert "failed" in caplog.text


async def test_send_drops_unreadable_config(
    httpx_mock: HTTPXMock, caplog: pytest.LogCaptureFixture
) -> None:
    with patch("notify.db.get_ntfy_config", side_effect=RuntimeError("no DB")):
        with caplog.at_level(logging.WARNING, logger="notify"):
            delivered = await notify.send("uid", title="t", body="b")

    assert delivered is False
    assert httpx_mock.get_requests() == []
    assert "could not read ntfy config" in caplog.text


# ---------------------------------------------------------------------------
# notify_requirement
# ---------------------------------------------------------------------------


async def test_notify_requirement_delivers_on_first_claim(
    configured: object, httpx_mock: HTTPXMock
) -> None:
    httpx_mock.add_response()
    with patch("notify.db.claim_notification", return_value=True) as claim:
        delivered = await notify.notify_requirement(
            "uid", repo="owner/repo", requirement_id="026", title="Landed", body="body"
        )

    assert delivered is True
    claim.assert_called_once_with("uid", "owner/repo", "026")
    assert len(httpx_mock.get_requests()) == 1


async def test_notify_requirement_suppresses_second_attempt(
    configured: object, httpx_mock: HTTPXMock
) -> None:
    """A requirement already claimed must not produce a second request."""
    with patch("notify.db.claim_notification", return_value=False):
        delivered = await notify.notify_requirement(
            "uid", repo="owner/repo", requirement_id="026", title="Landed", body="body"
        )

    assert delivered is False
    assert httpx_mock.get_requests() == []


async def test_notify_requirement_normalizes_repo_for_the_dedupe_key(
    configured: object, httpx_mock: HTTPXMock
) -> None:
    """A URL and a bare owner/repo are the same requirement, so one key covers both."""
    httpx_mock.add_response()
    with patch("notify.db.claim_notification", return_value=True) as claim:
        await notify.notify_requirement(
            "uid",
            repo="https://github.com/owner/repo",
            requirement_id="026",
            title="Landed",
            body="body",
        )

    claim.assert_called_once_with("uid", "owner/repo", "026")


async def test_notify_requirement_passes_priority_through(
    configured: object, httpx_mock: HTTPXMock
) -> None:
    httpx_mock.add_response()
    with patch("notify.db.claim_notification", return_value=True):
        await notify.notify_requirement(
            "uid",
            repo="owner/repo",
            requirement_id="026",
            title="Failed to deploy",
            body="body",
            priority="high",
        )

    assert httpx_mock.get_requests()[0].headers["Priority"] == "high"


async def test_notify_requirement_drops_unparseable_repo(httpx_mock: HTTPXMock) -> None:
    with patch("notify.db.claim_notification") as claim:
        delivered = await notify.notify_requirement(
            "uid", repo="not-a-repo", requirement_id="026", title="t", body="b"
        )

    assert delivered is False
    claim.assert_not_called()
    assert httpx_mock.get_requests() == []


async def test_notify_requirement_drops_when_claim_fails(
    configured: object, httpx_mock: HTTPXMock, caplog: pytest.LogCaptureFixture
) -> None:
    with patch("notify.db.claim_notification", side_effect=RuntimeError("no DB")):
        with caplog.at_level(logging.WARNING, logger="notify"):
            delivered = await notify.notify_requirement(
                "uid", repo="owner/repo", requirement_id="026", title="t", body="b"
            )

    assert delivered is False
    assert httpx_mock.get_requests() == []
    assert "could not claim notification" in caplog.text


async def test_notify_requirement_claims_before_delivering(
    configured: object, httpx_mock: HTTPXMock
) -> None:
    """A failed delivery still consumes the claim — dropped, never retried."""
    httpx_mock.add_exception(httpx.ConnectError("boom"))
    with patch("notify.db.claim_notification", return_value=True) as claim:
        delivered = await notify.notify_requirement(
            "uid", repo="owner/repo", requirement_id="026", title="t", body="b"
        )

    assert delivered is False
    claim.assert_called_once()


# ---------------------------------------------------------------------------
# destination and topic validation (SEC-012)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_server",
    [
        "http://ntfy.example",
        "http://127.0.0.1:8080",
        "ftp://ntfy.example",
        "file:///etc/passwd",
        "//ntfy.example",
        "ntfy.example",
        "https://user:pass@ntfy.example",
        "https://user:s3cret/x@ntfy.example",
        "https://user:1234567/x@ntfy.example",
        "https://user:s3cret@host:abc",
        "https://ntfy.example:0",
        "https://ntfy.example@127.0.0.1",
        "https://ntfy.example?q=1",
        "https://ntfy.example#frag",
        "https://ntfy.example\\@127.0.0.1",
        "https://ｎtfy.example",
        "https://ntfy.example/\nHost:evil",
        "https://localhost",
        "https://sub.localhost",
        "https://localhost.",
        "https://127.0.0.1",
        "https://127.255.255.254",
        "https://10.0.0.1",
        "https://172.16.0.1",
        "https://192.168.1.1",
        "https://169.254.169.254",
        "https://100.64.0.1",
        "https://0.0.0.0",
        "https://224.0.0.1",
        "https://[::1]",
        "https://[::]",
        "https://[fe80::1]",
        "https://[fe80::1%25eth0]",
        "https://[fc00::1]",
        "https://[fd12:3456::1]",
        "https://[fec0::1]",
        "https://[64:ff9b::a9fe:a9fe]",
        "https://[64:ff9b::a00:1]",
        "https://[::ffff:127.0.0.1]",
        "https://[::ffff:169.254.169.254]",
        "https://[::ffff:10.0.0.1]",
        "https://127.1",
        "https://0x7f000001",
        "https://2130706433",
    ],
)
async def test_send_refuses_unsafe_stored_server(
    bad_server: str, httpx_mock: HTTPXMock, caplog: pytest.LogCaptureFixture
) -> None:
    """Pre-existing or invalid stored server URLs must never produce an outbound request."""
    config = {"server": bad_server, "topic": "lachesis", "token": "tk_secret"}
    with patch("notify.db.get_ntfy_config", return_value=config):
        with caplog.at_level(logging.WARNING, logger="notify"):
            delivered = await notify.send("uid", title="t", body="b")

    assert delivered is False
    assert httpx_mock.get_requests() == []
    assert "refusing unsafe destination" in caplog.text
    assert "tk_secret" not in caplog.text
    assert "s3cret" not in caplog.text
    assert "1234567" not in caplog.text


@pytest.mark.parametrize(
    "bad_topic",
    [
        "foo/bar",
        "../admin",
        "topic?x=1",
        "topic#frag",
        "has space",
        "non_ascii_é",
        "a" * 65,
    ],
)
async def test_send_refuses_invalid_stored_topic(
    bad_topic: str, httpx_mock: HTTPXMock, caplog: pytest.LogCaptureFixture
) -> None:
    config = {"server": "https://ntfy.example", "topic": bad_topic, "token": ""}
    with patch("notify.db.get_ntfy_config", return_value=config):
        with caplog.at_level(logging.WARNING, logger="notify"):
            delivered = await notify.send("uid", title="t", body="b")

    assert delivered is False
    assert httpx_mock.get_requests() == []
    assert "refusing unsafe destination" in caplog.text


@pytest.mark.parametrize(
    "resolved_ips",
    [
        ["127.0.0.1"],
        ["10.0.0.5"],
        ["169.254.169.254"],
        ["100.64.0.1"],
        ["::1"],
        ["fe80::1"],
        ["64:ff9b::a9fe:a9fe"],
        ["::ffff:127.0.0.1"],
        ["93.184.216.34", "127.0.0.1"],
    ],
)
async def test_send_refuses_host_resolving_to_non_public_ip(
    resolved_ips: list[str], httpx_mock: HTTPXMock
) -> None:
    """Any non-public IP in the DNS answer rejects the whole destination."""
    infos = [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 443))
        for ip in resolved_ips
    ]
    config = {"server": "https://rebind.example", "topic": "lachesis", "token": ""}
    with (
        patch("notify.db.get_ntfy_config", return_value=config),
        patch("notify._getaddrinfo", new=AsyncMock(return_value=infos)),
    ):
        delivered = await notify.send("uid", title="t", body="b")

    assert delivered is False
    assert httpx_mock.get_requests() == []


async def test_send_refuses_unresolvable_host(httpx_mock: HTTPXMock) -> None:
    config = {"server": "https://missing.example", "topic": "lachesis", "token": ""}
    with (
        patch("notify.db.get_ntfy_config", return_value=config),
        patch("notify._getaddrinfo", new=AsyncMock(side_effect=socket.gaierror("NXDOMAIN"))),
    ):
        delivered = await notify.send("uid", title="t", body="b")

    assert delivered is False
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize(
    "public_server,expected_url",
    [
        ("https://1.1.1.1", "https://1.1.1.1/lachesis"),
        ("https://[2606:4700:4700::1111]:8443", "https://[2606:4700:4700::1111]:8443/lachesis"),
    ],
)
async def test_send_allows_public_ip_literals(
    public_server: str, expected_url: str, httpx_mock: HTTPXMock
) -> None:
    httpx_mock.add_response()
    config = {"server": public_server, "topic": "lachesis", "token": ""}
    with patch("notify.db.get_ntfy_config", return_value=config):
        delivered = await notify.send("uid", title="t", body="b")

    assert delivered is True
    assert str(httpx_mock.get_requests()[0].url) == expected_url


async def test_send_does_not_follow_redirects(configured: object, httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(status_code=302, headers={"Location": "http://127.0.0.1/secret"})
    delivered = await notify.send("uid", title="t", body="b")

    assert delivered is False
    assert len(httpx_mock.get_requests()) == 1


class _FakeStream(httpcore.AsyncNetworkStream):
    def __init__(self, tls_hostnames: list[str | None]) -> None:
        self._tls_hostnames = tls_hostnames
        self._response = b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"

    async def read(
        self,
        max_bytes: int,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> bytes:
        chunk, self._response = self._response[:max_bytes], self._response[max_bytes:]
        return chunk

    async def write(
        self,
        buffer: bytes,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> None:
        pass

    async def aclose(self) -> None:
        pass

    async def start_tls(
        self,
        ssl_context: object,
        server_hostname: str | None = None,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> httpcore.AsyncNetworkStream:
        self._tls_hostnames.append(server_hostname)
        return self

    def get_extra_info(self, info: str) -> object:
        return None


def _fake_connect_tcp(
    dialed: list[tuple[str, int]],
    tls_hostnames: list[str | None],
) -> object:
    async def connect_tcp(
        self: object,
        host: str,
        port: int,
        **_kwargs: object,
    ) -> httpcore.AsyncNetworkStream:
        dialed.append((host, port))
        return _FakeStream(tls_hostnames)

    return connect_tcp


async def test_send_dials_pinned_ip_and_ignores_proxy_env(
    configured: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        monkeypatch.setenv(var, "http://127.0.0.1:9999")

    dialed: list[tuple[str, int]] = []
    tls_hostnames: list[str | None] = []

    with patch.object(
        httpcore.AnyIOBackend,
        "connect_tcp",
        _fake_connect_tcp(dialed, tls_hostnames),
    ):
        delivered = await notify.send("uid", title="t", body="b")

    assert delivered is True
    assert dialed == [("93.184.216.34", 443)]
    assert tls_hostnames == ["ntfy.example"]


async def test_send_supports_idna2008_host() -> None:
    config = {"server": "https://faß.example", "topic": "lachesis", "token": ""}
    resolved_hosts: list[str] = []
    dialed: list[tuple[str, int]] = []
    tls_hostnames: list[str | None] = []

    async def fake_getaddrinfo(host: str, port: int) -> list[tuple[object, ...]]:
        resolved_hosts.append(host)
        addr = ("93.184.216.34", 443)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", addr)]

    with (
        patch("notify.db.get_ntfy_config", return_value=config),
        patch("notify._getaddrinfo", side_effect=fake_getaddrinfo),
        patch.object(
            httpcore.AnyIOBackend,
            "connect_tcp",
            _fake_connect_tcp(dialed, tls_hostnames),
        ),
    ):
        delivered = await notify.send("uid", title="t", body="b")

    assert delivered is True
    assert resolved_hosts == ["xn--fa-hia.example"]
    assert dialed == [("93.184.216.34", 443)]
    assert tls_hostnames == ["xn--fa-hia.example"]


async def test_send_bounds_dns_resolution_timeout(
    configured: object, httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(notify, "DELIVERY_TIMEOUT", 0.05)

    async def slow_getaddrinfo(host: str, port: int) -> list[tuple[object, ...]]:
        await asyncio.sleep(5.0)
        return []

    started = time.monotonic()
    with patch("notify._getaddrinfo", side_effect=slow_getaddrinfo):
        delivered = await notify.send("uid", title="t", body="b")
    elapsed = time.monotonic() - started

    assert delivered is False
    assert elapsed < 1.0
    assert httpx_mock.get_requests() == []


async def test_send_bounds_total_delivery_timeout(
    configured: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(notify, "DELIVERY_TIMEOUT", 0.06)

    async def slow_getaddrinfo(host: str, port: int) -> list[tuple[object, ...]]:
        await asyncio.sleep(0.04)
        addr = ("93.184.216.34", port)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", addr)]

    async def slow_connect_tcp(
        self: object,
        host: str,
        port: int,
        **_kwargs: object,
    ) -> httpcore.AsyncNetworkStream:
        await asyncio.sleep(0.04)
        return _FakeStream([])

    started = time.monotonic()
    with (
        patch("notify._getaddrinfo", side_effect=slow_getaddrinfo),
        patch.object(httpcore.AnyIOBackend, "connect_tcp", slow_connect_tcp),
    ):
        delivered = await notify.send("uid", title="t", body="b")
    elapsed = time.monotonic() - started

    assert delivered is False
    assert elapsed < 1.0


async def test_pinned_ip_backend_connects_to_validated_ip_only() -> None:
    backend = notify._PinnedIPBackend("ntfy.example", ["93.184.216.34", "93.184.216.35"])
    inner = AsyncMock()
    inner.connect_tcp = AsyncMock(side_effect=[httpcore.ConnectError("first down"), "stream-ok"])
    backend._inner = inner

    stream = await backend.connect_tcp("NTFY.EXAMPLE", 443, timeout=5.0)
    assert stream == "stream-ok"
    assert inner.connect_tcp.call_args_list[0].args == ("93.184.216.34", 443)
    assert inner.connect_tcp.call_args_list[1].args == ("93.184.216.35", 443)

    with pytest.raises(httpcore.ConnectError, match="unexpected destination host"):
        await backend.connect_tcp("127.0.0.1", 443)

    with pytest.raises(httpcore.ConnectError, match="unix sockets"):
        await backend.connect_unix_socket("/var/run/docker.sock")


async def test_pinned_ip_backend_falls_back_on_connect_timeout() -> None:
    backend = notify._PinnedIPBackend("ntfy.example", ["93.184.216.34", "93.184.216.35"])
    inner = AsyncMock()
    inner.connect_tcp = AsyncMock(
        side_effect=[httpcore.ConnectTimeout("first timed out"), "stream-ok"]
    )
    backend._inner = inner

    stream = await backend.connect_tcp("ntfy.example", 443, timeout=10.0)
    assert stream == "stream-ok"
    first_timeout = inner.connect_tcp.call_args_list[0].kwargs["timeout"]
    second_timeout = inner.connect_tcp.call_args_list[1].kwargs["timeout"]
    assert first_timeout == 5.0
    assert second_timeout == 5.0

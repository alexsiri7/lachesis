"""Tests for mcp/notify.py — best-effort ntfy delivery and per-requirement dedupe."""

from __future__ import annotations

import logging
import socket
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
        "https://ntfy.example@127.0.0.1",
        "https://ntfy.example?q=1",
        "https://ntfy.example#frag",
        "https://ntfy.example\\@127.0.0.1",
        "https://ntfy.example:",
        "https://ntfy.example/../../admin",
        "https://ntfy.example/a;b",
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


async def test_send_ignores_proxy_environment(
    configured: object, httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9999")
    httpx_mock.add_response()
    delivered = await notify.send("uid", title="t", body="b")

    assert delivered is True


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

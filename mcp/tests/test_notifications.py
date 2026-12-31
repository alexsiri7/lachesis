"""Tests for mcp/tools/notifications.py — ntfy configuration MCP tools."""

from __future__ import annotations

import asyncio
import socket
import time
from unittest.mock import AsyncMock, patch

import pytest

import notify
from auth import current_db_user_id
from tools.notifications import send_test_notification, set_ntfy_config


@pytest.fixture()
def set_user_id():
    """Set current_db_user_id for the test, reset afterwards."""
    token = current_db_user_id.set("test-uid")
    yield "test-uid"
    current_db_user_id.reset(token)


@pytest.fixture()
def clear_user_id():
    """Ensure current_db_user_id returns None (its default)."""
    token = current_db_user_id.set(None)
    yield
    current_db_user_id.reset(token)


# ---------------------------------------------------------------------------
# set_ntfy_config
# ---------------------------------------------------------------------------


async def test_set_ntfy_config_stores_topic(set_user_id: str) -> None:
    stored = {"server": "https://ntfy.sh", "topic": "lachesis", "token": ""}
    with patch("tools.notifications.db.set_ntfy_config", return_value=stored) as mock:
        result = await set_ntfy_config("lachesis")

    mock.assert_called_once_with("test-uid", "https://ntfy.sh", "lachesis", "")
    assert result == {"server": "https://ntfy.sh", "topic": "lachesis", "token_set": False}


async def test_set_ntfy_config_never_returns_the_token(set_user_id: str) -> None:
    stored = {"server": "https://ntfy.sh", "topic": "lachesis", "token": "tk_secret"}
    with patch("tools.notifications.db.set_ntfy_config", return_value=stored):
        result = await set_ntfy_config("lachesis", token="tk_secret")

    assert result["token_set"] is True
    assert "tk_secret" not in str(result)


async def test_set_ntfy_config_clears_with_empty_topic(set_user_id: str) -> None:
    stored = {"server": "https://ntfy.sh", "topic": "", "token": ""}
    with patch("tools.notifications.db.set_ntfy_config", return_value=stored) as mock:
        result = await set_ntfy_config("")

    mock.assert_called_once_with("test-uid", "https://ntfy.sh", "", "")
    assert result["topic"] == ""


async def test_set_ntfy_config_trims_whitespace(set_user_id: str) -> None:
    stored = {"server": "https://n.example", "topic": "lachesis", "token": ""}
    with patch("tools.notifications.db.set_ntfy_config", return_value=stored) as mock:
        await set_ntfy_config("  lachesis  ", server="  https://n.example  ")

    mock.assert_called_once_with("test-uid", "https://n.example", "lachesis", "")


async def test_set_ntfy_config_raises_when_no_user(clear_user_id: None) -> None:
    with pytest.raises(RuntimeError, match="No DB user ID in request context"):
        await set_ntfy_config("lachesis")


# ---------------------------------------------------------------------------
# send_test_notification
# ---------------------------------------------------------------------------


async def test_send_test_notification_reports_delivery(set_user_id: str) -> None:
    config = {"server": "https://ntfy.sh", "topic": "lachesis", "token": ""}
    with patch("tools.notifications.db.get_ntfy_config", return_value=config):
        with patch("tools.notifications.notify.send", return_value=True) as send:
            result = await send_test_notification()

    assert result["sent"] is True
    assert result["topic"] == "lachesis"
    assert send.call_args.kwargs["title"] == "Lachesis test notification"


async def test_send_test_notification_reports_no_topic(set_user_id: str) -> None:
    with patch("tools.notifications.db.get_ntfy_config", return_value=None):
        with patch("tools.notifications.notify.send") as send:
            result = await send_test_notification()

    assert result["sent"] is False
    assert "no topic configured" in result["reason"]
    send.assert_not_called()


async def test_send_test_notification_reports_failed_delivery(set_user_id: str) -> None:
    config = {"server": "https://ntfy.sh", "topic": "lachesis", "token": ""}
    with patch("tools.notifications.db.get_ntfy_config", return_value=config):
        with patch("tools.notifications.notify.send", return_value=False):
            result = await send_test_notification()

    assert result["sent"] is False
    assert "delivery failed" in result["reason"]


async def test_send_test_notification_bypasses_the_dedupe_record(set_user_id: str) -> None:
    """The test hook exists to be run repeatedly, so it must never claim a requirement."""
    config = {"server": "https://ntfy.sh", "topic": "lachesis", "token": ""}
    with patch("tools.notifications.db.get_ntfy_config", return_value=config):
        with patch("tools.notifications.notify.send", return_value=True):
            with patch("db.claim_notification") as claim:
                await send_test_notification()
                await send_test_notification()

    claim.assert_not_called()


async def test_send_test_notification_raises_when_no_user(clear_user_id: None) -> None:
    with pytest.raises(RuntimeError, match="No DB user ID in request context"):
        await send_test_notification()


@pytest.mark.parametrize(
    "bad_server",
    [
        "http://ntfy.sh",
        "https://127.0.0.1",
        "https://user:pass@ntfy.sh",
        "https://ｎtfy.example",
    ],
)
async def test_set_ntfy_config_refuses_unsafe_server(bad_server: str, set_user_id: str) -> None:
    with patch("tools.notifications.db.set_ntfy_config") as mock:
        with pytest.raises(ValueError):
            await set_ntfy_config("lachesis", server=bad_server)

    mock.assert_not_called()


async def test_set_ntfy_config_blank_server_uses_default(set_user_id: str) -> None:
    stored = {"server": "https://ntfy.sh", "topic": "lachesis", "token": ""}
    with patch("tools.notifications.db.set_ntfy_config", return_value=stored) as mock:
        result = await set_ntfy_config("lachesis", server="")

    mock.assert_called_once_with("test-uid", "https://ntfy.sh", "lachesis", "")
    assert result["server"] == "https://ntfy.sh"


async def test_set_ntfy_config_clears_without_dns_or_persisting_unsafe_server(
    set_user_id: str,
) -> None:
    stored = {"server": "https://ntfy.sh", "topic": "", "token": ""}
    with (
        patch("notify._getaddrinfo", new=AsyncMock(side_effect=socket.gaierror("DNS down"))),
        patch("tools.notifications.db.set_ntfy_config", return_value=stored) as mock,
    ):
        result = await set_ntfy_config("", server="http://127.0.0.1")

    mock.assert_called_once_with("test-uid", "https://ntfy.sh", "", "")
    assert result == {"server": "https://ntfy.sh", "topic": "", "token_set": False}


async def test_set_ntfy_config_refuses_host_resolving_to_private_ip(
    set_user_id: str,
) -> None:
    infos = [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.1", 443)),
    ]
    with (
        patch("notify._getaddrinfo", new=AsyncMock(return_value=infos)),
        patch("tools.notifications.db.set_ntfy_config") as mock,
    ):
        with pytest.raises(ValueError, match="non-public"):
            await set_ntfy_config("lachesis", server="https://internal.example")

    mock.assert_not_called()


@pytest.mark.parametrize(
    "bad_topic",
    [
        "foo/bar",
        "../admin",
        "topic?a=1",
        "topic#frag",
        "a b",
        "topic.name",
        "é",
        "a" * 65,
    ],
)
async def test_set_ntfy_config_refuses_invalid_topic(bad_topic: str, set_user_id: str) -> None:
    with patch("tools.notifications.db.set_ntfy_config") as mock:
        with pytest.raises(ValueError, match="topic"):
            await set_ntfy_config(bad_topic)

    mock.assert_not_called()


async def test_set_ntfy_config_accepts_max_length_valid_topic(set_user_id: str) -> None:
    topic = "A1_-" * 16
    stored = {"server": "https://ntfy.sh", "topic": topic, "token": ""}
    with patch("tools.notifications.db.set_ntfy_config", return_value=stored) as mock:
        result = await set_ntfy_config(topic)

    mock.assert_called_once_with("test-uid", "https://ntfy.sh", topic, "")
    assert result["topic"] == topic


async def test_set_ntfy_config_bounds_dns_resolution_timeout(
    set_user_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(notify, "DELIVERY_TIMEOUT", 0.05)

    async def slow_getaddrinfo(host: str, port: int) -> list[tuple[object, ...]]:
        await asyncio.sleep(1.5)
        addr = ("93.184.216.34", port)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", addr)]

    started = time.monotonic()
    with (
        patch("notify._getaddrinfo", side_effect=slow_getaddrinfo),
        patch("tools.notifications.db.set_ntfy_config") as mock,
    ):
        with pytest.raises(ValueError, match="could not resolve"):
            await set_ntfy_config("lachesis", server="https://slow.example")
    elapsed = time.monotonic() - started

    assert elapsed < 1.0
    mock.assert_not_called()

"""Shared unit-test setup."""

from __future__ import annotations

import socket
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest

import notify


@pytest.fixture(autouse=True)
def _no_antigravity_fuel() -> Iterator[None]:
    """read_fuel reads the Antigravity quota too; unit tests have no database, so it is
    empty unless a test patches ``db.list_antigravity_fuel`` itself."""
    with patch("db.list_antigravity_fuel", return_value=[]):
        yield


@pytest.fixture(autouse=True)
def _mock_ntfy_test_dns() -> Iterator[None]:
    """Unit tests use placeholder ntfy hosts without live DNS."""
    real_getaddrinfo = notify._getaddrinfo

    async def fake_getaddrinfo(host: str, port: int) -> list[tuple[Any, ...]]:
        if host in {"ntfy.example", "n.example", "ntfy.sh"}:
            addr = ("93.184.216.34", port)
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", addr)]
        return await real_getaddrinfo(host, port)

    with patch("notify._getaddrinfo", side_effect=fake_getaddrinfo):
        yield

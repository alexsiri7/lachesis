"""Shared unit-test setup."""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _no_antigravity_fuel() -> Iterator[None]:
    """read_fuel reads the Antigravity quota too; unit tests have no database, so it is
    empty unless a test patches ``db.list_antigravity_fuel`` itself."""
    with patch("db.list_antigravity_fuel", return_value=[]):
        yield

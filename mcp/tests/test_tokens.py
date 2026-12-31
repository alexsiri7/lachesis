"""Tests for mcp/tools/tokens.py — factory tokens."""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import patch

import pytest

from auth import current_db_user_id, via_factory_token
from tools.tokens import revoke_factory_token


@pytest.fixture()
def set_user_id() -> Iterator[str]:
    token = current_db_user_id.set("test-uid")
    yield "test-uid"
    current_db_user_id.reset(token)


async def test_a_factory_token_cannot_revoke_tokens(set_user_id: str) -> None:
    signed_in_with_a_factory_token = via_factory_token.set(True)

    try:
        with patch("db.revoke_factory_token") as revoke:
            with pytest.raises(PermissionError):
                await revoke_factory_token("cron")
    finally:
        via_factory_token.reset(signed_in_with_a_factory_token)

    revoke.assert_not_called()


async def test_revoking_an_unknown_token_says_so(set_user_id: str) -> None:
    with patch("db.revoke_factory_token", return_value=False):
        with pytest.raises(ValueError, match="no active factory token"):
            await revoke_factory_token("cron")

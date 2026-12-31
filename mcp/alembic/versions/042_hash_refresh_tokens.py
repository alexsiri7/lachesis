"""Hash existing refresh tokens in place

Revision ID: 042
Revises: 041
Create Date: 2026-12-31

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "042"
down_revision: str | None = "041"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

HASH_STORED_TOKENS = """
UPDATE lachesis_refresh_tokens
SET token = encode(sha256(convert_to(token, 'UTF8')), 'hex')
WHERE token !~ '^[0-9a-f]{64}$'
"""


def upgrade() -> None:
    op.execute(HASH_STORED_TOKENS)


def downgrade() -> None:
    # A SHA-256 hash cannot be reversed.
    pass

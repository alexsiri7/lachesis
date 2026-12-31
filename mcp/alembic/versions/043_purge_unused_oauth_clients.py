"""Purge existing OAuth clients that never completed a sign-in

Revision ID: 043
Revises: 042
Create Date: 2026-12-31

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "043"
down_revision: str | None = "042"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Valid only before the first refresh-token purge removes expired rows, because a missing
# token row is treated as never used at any age; do not re-run by hand later.
PURGE_UNUSED_CLIENTS = """
DELETE FROM lachesis_oauth_clients c
WHERE c.created_at <= now() - interval '7 days'
  AND NOT EXISTS (
      SELECT 1 FROM lachesis_refresh_tokens t WHERE t.data->>'client_id' = c.client_id
  )
"""


def upgrade() -> None:
    op.execute(PURGE_UNUSED_CLIENTS)


def downgrade() -> None:
    # Deleted client registrations cannot be restored.
    pass

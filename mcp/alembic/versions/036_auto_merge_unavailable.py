"""Per-repo record that the repository's plan lacks auto-merge

A private repository whose plan lacks auto-merge cannot have it allowed; the factory's
pull-request maintenance merges its green pull requests directly instead. Configuring
the repository for unattended merges records this, so neither the repository nor its
Lachesis pull requests are reported as a Lachesis fault for want of auto-merge.

Revision ID: 036
Revises: 035
Create Date: 2026-12-16

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "036"
down_revision: str | None = "035"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "lachesis_repos",
        sa.Column(
            "auto_merge_unavailable",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    op.drop_column("lachesis_repos", "auto_merge_unavailable")

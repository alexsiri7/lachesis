"""Antigravity fuel: the agy plan's quota per model group, as the factory last read it

Each row is one limit of one model group of the owner's Google Antigravity plan, as
`agy /usage` reports it: the group (e.g. "Gemini Models"), the window (`weekly` or
`5h`), the percent of it left, and when it resets. A report replaces every row.

Revision ID: 035
Revises: 034
Create Date: 2026-12-06

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "035"
down_revision: str | None = "034"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "lachesis_antigravity_fuel",
        sa.Column("user_id", sa.UUID(as_uuid=False), nullable=False),
        sa.Column("group_name", sa.Text(), nullable=False),
        sa.Column("window", sa.Text(), nullable=False),
        sa.Column("remaining_percent", sa.Float(), nullable=False),
        sa.Column("resets_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column(
            "reported_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["lachesis_users.id"],
            name="lachesis_antigravity_fuel_user_id_fkey",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "user_id", "group_name", "window", name="lachesis_antigravity_fuel_pkey"
        ),
    )


def downgrade() -> None:
    op.drop_table("lachesis_antigravity_fuel")

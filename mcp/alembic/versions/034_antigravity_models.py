"""Antigravity models: the agy models the factory may route work to

Google Antigravity is a second source of capacity beside the Claude accounts. Each row
is one model id (as `agy models` lists it) the owner registered for routing; an empty
set turns Antigravity routing off.

Revision ID: 034
Revises: 033
Create Date: 2026-11-28

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "034"
down_revision: str | None = "033"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "lachesis_antigravity_models",
        sa.Column("user_id", sa.UUID(as_uuid=False), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["lachesis_users.id"],
            name="lachesis_antigravity_models_user_id_fkey",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", "model", name="lachesis_antigravity_models_pkey"),
    )


def downgrade() -> None:
    op.drop_table("lachesis_antigravity_models")

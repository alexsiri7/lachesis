"""Milestone reviews: lachesis_milestone_reviews

One row per review of a milestone: when it started and, once finished, when and with the
tokens it used. A started milestone is due for review when a spec change in it merged after
its latest finished review here; that is derived on every read, so only the reviews
themselves are stored.

Revision ID: 037
Revises: 036
Create Date: 2026-12-17

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "037"
down_revision: str | None = "036"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "lachesis_milestone_reviews",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("user_id", sa.UUID(as_uuid=False), nullable=False),
        sa.Column("repo_name", sa.Text(), nullable=False),
        sa.Column("milestone_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "started_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("reviewed_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("tokens_in", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("tokens_out", sa.BigInteger(), nullable=False, server_default="0"),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["lachesis_users.id"],
            name="lachesis_milestone_reviews_user_id_fkey",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["milestone_id"],
            ["lachesis_milestones.id"],
            name="lachesis_milestone_reviews_milestone_id_fkey",
            ondelete="CASCADE",
        ),
        if_not_exists=True,
    )
    op.create_index(
        "lachesis_milestone_reviews_lookup",
        "lachesis_milestone_reviews",
        ["user_id", "milestone_id", "started_at"],
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_table("lachesis_milestone_reviews", if_exists=True)

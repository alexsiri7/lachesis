"""Sprint plans: lachesis_sprint_plans

The points a sprint planned, recorded by the first read of its plan. The plan is derived
on every read and shrinks as its issues close, so its review needs the points as they
stood when the sprint began. One row per account and sprint start.

Revision ID: 038
Revises: 037
Create Date: 2026-12-17

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "038"
down_revision: str | None = "037"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "lachesis_sprint_plans",
        sa.Column("user_id", sa.UUID(as_uuid=False), nullable=False),
        sa.Column("sprint_start", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("planned_points", sa.Integer(), nullable=False),
        sa.Column(
            "recorded_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["lachesis_users.id"],
            name="lachesis_sprint_plans_user_id_fkey",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", "sprint_start", name="lachesis_sprint_plans_pkey"),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_table("lachesis_sprint_plans", if_exists=True)

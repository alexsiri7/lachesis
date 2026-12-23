"""Relabel the reviews reported as audits after 039 ran

The factory went on reporting reviews as audits until its own update was live, so the runs
reported in between missed 039's relabel.

Revision ID: 040
Revises: 039
Create Date: 2026-12-23

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "040"
down_revision: str | None = "039"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("UPDATE lachesis_usage_reports SET kind = 'review' WHERE kind = 'audit'")


def downgrade() -> None:
    # A relabelled run is indistinguishable from one reported as a review; 039's
    # downgrade returns both to audit.
    pass

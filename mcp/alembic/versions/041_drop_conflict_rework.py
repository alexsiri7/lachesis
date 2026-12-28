"""Drop the rework counted against a run that only conflicted with main

The run on leave-now#120 used up its rounds because another pull request merged during its
last one. Its review had passed the code, but the factory reported it as rework
(interstellarai.net#607 stops that). The event log keeps the report.

Revision ID: 041
Revises: 040
Create Date: 2026-12-28

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "041"
down_revision: str | None = "040"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Named by its run, so on any other database this matches nothing.
    op.execute(
        """
        DELETE FROM lachesis_run_outcomes o
        USING lachesis_usage_reports r
        WHERE o.run_id = r.id AND o.id = 451 AND o.outcome = 'rework'
          AND r.repo_name = 'alexsiri7/leave-now' AND r.issue = 120
          AND r.kind = 'implementation' AND r.model = 'antigravity/gemini-4-hydrogen-high'
        """
    )


def downgrade() -> None:
    # The report was wrong; there is nothing to return to.
    pass

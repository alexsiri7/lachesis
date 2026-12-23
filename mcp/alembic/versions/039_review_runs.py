"""Reviews as their own kind of work: allow kind review, and relabel past reviews

Reviews of pull requests were reported as audits. Every audit run reported so far is one:
the factory's codebase audits name no issue, so they were never reported as runs, only
recorded in lachesis_audit_runs. Their outcomes follow, as they name the run.

Revision ID: 039
Revises: 038
Create Date: 2026-12-23

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "039"
down_revision: str | None = "038"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("lachesis_usage_reports", "lachesis_estimates")


def _allow(kinds: str) -> None:
    for table in _TABLES:
        op.create_check_constraint(f"{table}_kind_check", table, f"kind IN ({kinds})")


def _drop() -> None:
    for table in _TABLES:
        op.drop_constraint(f"{table}_kind_check", table, type_="check")


def upgrade() -> None:
    _drop()
    _allow("'triage', 'summarising', 'audit', 'review', 'tests', 'implementation', 'spec work'")
    op.execute("UPDATE lachesis_usage_reports SET kind = 'review' WHERE kind = 'audit'")


def downgrade() -> None:
    for table in _TABLES:
        op.execute(f"UPDATE {table} SET kind = 'audit' WHERE kind = 'review'")
    _drop()
    _allow("'triage', 'summarising', 'audit', 'tests', 'implementation', 'spec work'")

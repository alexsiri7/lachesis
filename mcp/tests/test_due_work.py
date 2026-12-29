"""Unit tests with plain data for due_work."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, get_args
from unittest.mock import AsyncMock, patch

import pytest

import due_work
from tools import audits, milestones
from vocabulary import AuditKind

NOW = datetime(2026, 10, 9, 12, 0, tzinfo=UTC)


def _run(
    days_ago: float,
    *,
    repo: str = "owner/a",
    kind: str = "tests",
    model: str = "claude",
    outcome: str = "clean",
    capability: str | None = None,
    issues: list[int] | None = None,
    tokens_in: int = 10,
    tokens_out: int = 5,
) -> dict[str, Any]:
    return {
        "repo_name": repo,
        "kind": kind,
        "finished_at": NOW - timedelta(days=days_ago),
        "model": model,
        "outcome": outcome,
        "capability": capability,
        "issues": issues or [],
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
    }


def _pull(number: int, days_ago: float, *, merged: bool = True) -> dict[str, Any]:
    return {
        "number": number,
        "is_pull_request": True,
        "merged": merged,
        "state": "closed" if merged else "open",
        "closed_at": (NOW - timedelta(days=days_ago)).isoformat() if merged else None,
        "labels": [],
    }


def _estimates(*, tokens: int | None = 100) -> dict[AuditKind, dict[str, Any]]:
    return {
        kind: {"estimate_tokens": tokens, "confidence": "low", "samples": 1}
        for kind in get_args(AuditKind)
    }


# ---------------------------------------------------------------------------
# Complete audit due rule
# ---------------------------------------------------------------------------


def test_audit_due_covers_every_due_reason() -> None:
    # Never run
    assert due_work.audit_due("architecture", [], [], "claude", NOW) == (True, 0)

    # Last run failed even after an earlier clean run
    runs = [_run(5, kind="architecture"), _run(1, kind="architecture", outcome="failed")]
    assert due_work.audit_due("architecture", runs, [], "claude", NOW) == (True, 0)

    # Merges since last successful run
    assert due_work.audit_due(
        "architecture", [_run(2, kind="architecture")], [_pull(1, 1)], "claude", NOW
    ) == (True, 1)

    # Auditor model changed
    assert due_work.audit_due(
        "architecture", [_run(2, kind="architecture", model="other")], [], "claude", NOW
    ) == (True, 0)

    # Capability never audited makes per-capability audit due even without merges
    assert due_work.audit_due(
        "tests",
        [_run(1, kind="tests", capability="fuel")],
        [],
        "claude",
        NOW,
        capability="backlog",
    ) == (True, 0)

    # Quiet with same model and audited capability is not due
    assert due_work.audit_due(
        "tests",
        [_run(1, kind="tests", capability="fuel")],
        [],
        "claude",
        NOW,
        capability="fuel",
    ) == (False, 0)


def test_same_auditor_counts_concrete_claude_only_not_antigravity() -> None:
    assert due_work.same_auditor("claude-opus-4-6", "claude") is True
    assert due_work.same_auditor("antigravity/claude-opus-4-6", "claude") is False
    assert (
        due_work.same_auditor("antigravity/claude-opus-4-6", "antigravity/claude-opus-4-6") is True
    )


def test_audit_due_north_star_requires_north_star() -> None:
    assert due_work.audit_due("north-star", [], [_pull(1, 1)], "claude", NOW) == (False, 1)
    assert due_work.audit_due(
        "north-star", [], [_pull(1, 1)], "claude", NOW, has_north_star=True
    ) == (True, 1)
    assert due_work.audit_due(
        "north-star",
        [_run(2, kind="north-star")],
        [_pull(1, 5)],
        "claude",
        NOW,
        has_north_star=True,
    ) == (False, 0)


def test_audit_due_security_interval_boundary() -> None:
    assert due_work.audit_due("security", [_run(60, kind="security")], [], "claude", NOW) == (
        True,
        0,
    )
    assert due_work.audit_due("security", [_run(59.9, kind="security")], [], "claude", NOW) == (
        False,
        0,
    )
    assert due_work.audit_due("clean-code", [_run(90, kind="clean-code")], [], "claude", NOW) == (
        False,
        0,
    )


# ---------------------------------------------------------------------------
# Audit history derivation and priority order
# ---------------------------------------------------------------------------


def test_derive_audit_history_orders_by_merges_then_oldest_run() -> None:
    runs = [
        # owner/a: clean-code 2 merges; architecture 1 merge; tests failed 2d ago (0 merges)
        _run(10, repo="owner/a", kind="clean-code"),
        _run(5, repo="owner/a", kind="architecture"),
        _run(2, repo="owner/a", kind="security"),
        _run(2.5, repo="owner/a", kind="tests", capability="auth"),
        _run(2, repo="owner/a", kind="tests", capability="auth", outcome="failed"),
        _run(1, repo="owner/a", kind="requirements", capability="auth"),
        # owner/b: 0 merges — clean-code never ran, security 70d old, architecture failed 10d ago
        _run(70, repo="owner/b", kind="security"),
        _run(10, repo="owner/b", kind="architecture", outcome="failed"),
        _run(1, repo="owner/b", kind="tests"),
        _run(1, repo="owner/b", kind="requirements"),
    ]
    reads = [
        ("owner/a", ([_pull(1, 7), _pull(2, 3)], ["auth"], False)),
        ("owner/b", ([], [], False)),
        ("owner/gone", None),
    ]

    history = due_work.derive_audit_history(reads, runs, "claude", _estimates(), NOW)

    assert history["unreadable"] == ["owner/gone"]
    # Age tie-break disagrees with (repo, kind) order on every 0-merge pair:
    # ("owner/b", "clean-code") > ("owner/b", "architecture"),
    # ("owner/b", "security") > ("owner/b", "architecture"), and
    # ("owner/b", "architecture") > ("owner/a", "tests").
    assert [(item["repo"], item["kind"]) for item in history["due"]] == [
        ("owner/a", "clean-code"),  # 2 merges
        ("owner/a", "architecture"),  # 1 merge
        ("owner/b", "clean-code"),  # 0 merges, never run (datetime.min)
        ("owner/b", "security"),  # 0 merges, 70 days old
        ("owner/b", "architecture"),  # 0 merges, 10 days old (failed)
        ("owner/a", "tests"),  # 0 merges, 2 days old (failed)
    ]


def test_derive_audit_history_respects_capabilities_and_north_star_directly() -> None:
    runs = [
        _run(1, repo="owner/a", kind="architecture"),
        _run(1, repo="owner/a", kind="security"),
        _run(1, repo="owner/a", kind="clean-code"),
        _run(1, repo="owner/a", kind="tests", capability="auth"),
        _run(1, repo="owner/a", kind="requirements", capability="auth"),
    ]
    reads = [("owner/a", ([], ["auth", "billing"], False))]

    history = due_work.derive_audit_history(reads, runs, "claude", _estimates(), NOW)

    due_pairs = [(item["kind"], item["capability"]) for item in history["due"]]
    assert due_pairs == [("requirements", "billing"), ("tests", "billing")]
    by_kind = {a["kind"]: a for a in history["repos"][0]["audits"]}
    assert by_kind["north-star"]["due"] is False
    assert by_kind["tests"]["due"] is True
    assert by_kind["tests"]["capability"] == "billing"


def test_derive_audit_history_keeps_duplicate_repo_rows() -> None:
    reads = [
        ("owner/a", ([], [], False)),
        ("owner/a", ([], [], False)),
    ]

    history = due_work.derive_audit_history(reads, [], "claude", _estimates(), NOW)

    assert [entry["repo"] for entry in history["repos"]] == ["owner/a", "owner/a"]
    assert len(history["due"]) == 10


async def test_audit_history_preserves_duplicate_registered_rows() -> None:
    registered = [
        {"repo_name": "https://github.com/owner/a"},
        {"repo_name": "owner/a"},
    ]
    with (
        patch("tools.audits.route_run", AsyncMock(return_value={"model": "claude"})),
        patch("tools.audits.db.list_audit_runs", return_value=[]),
        patch("tools.audits.db.list_repos", return_value=registered),
        patch("tools.audits.github.list_all_issues", AsyncMock(return_value=[])),
        patch("tools.audits._capabilities", AsyncMock(return_value=[])),
        patch("tools.audits._north_star", AsyncMock(return_value=None)),
    ):
        history = await audits.audit_history("test-uid")

    assert [entry["repo"] for entry in history["repos"]] == ["owner/a", "owner/a"]
    assert len(history["due"]) == 10


# ---------------------------------------------------------------------------
# Milestone review due rules, priority order, hold, and done filtering
# ---------------------------------------------------------------------------


def _candidate(
    milestone_id: int,
    repo: str = "owner/a",
    title: str = "Milestone",
    spec_changes: list[int] | None = None,
) -> dict[str, Any]:
    return {
        "id": milestone_id,
        "repo_name": repo,
        "title": title,
        "spec_changes": spec_changes or [100 + milestone_id],
    }


def _review(
    milestone_id: int,
    *,
    started_hours_ago: float,
    reviewed_hours_ago: float | None = None,
    id: int = 1,
) -> dict[str, Any]:
    return {
        "id": id,
        "milestone_id": milestone_id,
        "started_at": NOW - timedelta(hours=started_hours_ago),
        "reviewed_at": (
            NOW - timedelta(hours=reviewed_hours_ago) if reviewed_hours_ago is not None else None
        ),
    }


def test_due_reviews_order_and_exclude_done_milestones() -> None:
    candidates = [
        _candidate(1, "owner/a", "Newer review, 1 merge"),
        _candidate(2, "owner/b", "Never reviewed, 1 merge"),
        _candidate(3, "owner/a", "Recent review, 2 merges"),
        _candidate(4, "owner/a", "Done milestone, 3 merges"),
        _candidate(5, "owner/a", "No merges"),
        _candidate(6, "owner/b", "Older review, 1 merge"),
    ]
    counts = {1: 1, 2: 1, 3: 2, 4: 3, 6: 1}
    last_reviewed = {
        1: NOW - timedelta(days=3),
        3: NOW - timedelta(days=1),
        6: NOW - timedelta(days=10),
    }
    estimate = {"estimate_tokens": 250, "confidence": "normal", "samples": 5}

    ordered = due_work.due_reviews(candidates, counts, last_reviewed, {"owner/a": {4}}, estimate)

    # Milestone 6 (owner/b, 10 days ago) comes before 1 (owner/a, 3 days ago),
    # and never-reviewed 2 (owner/b) comes before reviewed 1 (owner/a).
    assert [entry["milestone"] for entry in ordered] == [3, 2, 6, 1]
    assert ordered[1]["last_reviewed_at"] is None
    assert ordered[0]["estimate_tokens"] == 250


@pytest.mark.parametrize(
    ("reviews", "expected"),
    [
        ([_review(7, started_hours_ago=23.9)], [7]),
        ([_review(7, started_hours_ago=24.0)], []),
        ([_review(7, started_hours_ago=1.0, reviewed_hours_ago=0.5)], []),
        (
            [
                _review(7, started_hours_ago=2.0, id=2),
                _review(7, started_hours_ago=30.0, reviewed_hours_ago=29.0, id=1),
            ],
            [7],
        ),
        (
            [
                _review(7, started_hours_ago=30.0, id=1),
                _review(7, started_hours_ago=1.0, reviewed_hours_ago=0.5, id=2),
            ],
            [],
        ),
    ],
)
def test_in_progress_reviews_24_hour_hold(
    reviews: list[dict[str, Any]], expected: list[int]
) -> None:
    assert sorted(due_work.in_progress_reviews(reviews, NOW)) == expected


def test_derive_review_history_excludes_done_and_reports_unreadable() -> None:
    candidates = [
        _candidate(1, "owner/a", "Active due", [10]),
        _candidate(2, "owner/a", "Done milestone", [11]),
        _candidate(3, "owner/b", "Derivation failed", [12]),
    ]
    listings = {
        "owner/a": [_pull(10, 1), _pull(11, 1)],
        "owner/b": [_pull(12, 1)],
        "owner/c": None,
    }
    reviews = [
        _review(1, started_hours_ago=48, reviewed_hours_ago=47, id=1),
        _review(1, started_hours_ago=2, id=2),
    ]
    last_reviewed = due_work.last_reviewed_at(reviews)
    counts = due_work.review_merge_counts(candidates, listings, last_reviewed)
    estimate = {"estimate_tokens": None, "confidence": "low", "samples": 0}

    history = due_work.derive_review_history(
        ["owner/a", "owner/b", "owner/c"],
        candidates,
        counts,
        last_reviewed,
        {"owner/a": {2}, "owner/b": None},
        reviews,
        estimate,
        {"owner/c"},
        NOW,
    )

    assert [entry["milestone"] for entry in history["due"]] == [1]
    assert history["in_progress"] == [1]
    assert history["unreadable"] == ["owner/b", "owner/c"]


async def test_review_history_derives_only_repos_with_merges() -> None:
    candidates = [
        _candidate(1, "owner/merged", "Merged", [10]),
        _candidate(2, "owner/quiet", "Quiet", [20]),
    ]
    listings = {
        "owner/merged": [_pull(10, 1)],
        "owner/quiet": [_pull(20, 1, merged=False)],
    }

    async def list_all_issues(repo: str) -> list[dict[str, Any]]:
        return listings[repo]

    progress = AsyncMock(side_effect=RuntimeError("should only be called for owner/merged"))
    with (
        patch(
            "tools.milestones.db.list_repos",
            return_value=[{"repo_name": "owner/merged"}, {"repo_name": "owner/quiet"}],
        ),
        patch("tools.milestones.db.list_review_candidates", return_value=candidates),
        patch("tools.milestones.db.list_milestone_reviews", return_value=[]),
        patch("tools.milestones.github.list_all_issues", side_effect=list_all_issues),
        patch("tools.milestones.read_spec_progress", progress),
    ):
        history = await milestones.review_history("test-uid")

    progress.assert_awaited_once_with("owner/merged")
    assert history["unreadable"] == ["owner/merged"]

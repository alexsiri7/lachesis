"""Tests for mcp/tools/sprints.py — the week's budget and the plan that fills it."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import db
import main
from auth import current_db_user_id
from settings import settings
from tools.estimates import price_per_point
from tools.fuel import fuel_status
from tools.sprints import (
    capacity_points,
    ended_sprint,
    estimate_accuracy,
    plan_sprint,
    plan_with_improvement,
    read_sprint,
    repeated_failures,
    report_sprint,
    sizes_misjudged,
    sprint_budget,
    sprint_findings,
    sprint_spending,
    trial_issues,
    trial_share,
)


@pytest.fixture(autouse=True)
def _no_accounts_overflow_or_experiments():
    """No registered accounts, overflow report or open experiments unless a test says
    otherwise."""
    with (
        patch("db.list_fuel", return_value=[]),
        patch("db.get_overflow", return_value=None),
        patch("db.list_open_experiments", return_value=[]),
    ):
        yield


@pytest.fixture(autouse=True)
def _no_audits():
    """Audits in the plan and the review are covered by their own tests below."""
    with (
        patch(
            "tools.sprints.audit_history",
            AsyncMock(return_value={"model": "claude", "repos": [], "due": [], "unreadable": []}),
        ),
        patch("db.list_audit_runs", return_value=[]),
    ):
        yield


@pytest.fixture(autouse=True)
def _no_milestone_reviews():
    """Milestone reviews in the plan are covered by their own tests below."""
    with patch(
        "tools.sprints.review_history", AsyncMock(return_value={"due": [], "unreadable": []})
    ):
        yield


@pytest.fixture(autouse=True)
def _no_sprint_history():
    """No sprint planned or reported before unless a test says otherwise."""
    with (
        patch("db.record_sprint_plan"),
        patch("db.sprint_planned_points", return_value=None),
        patch("db.list_sprint_reports", return_value=[]),
    ):
        yield


_RESETS_AT = datetime(2026, 10, 11, 9, tzinfo=UTC)
_NOW = _RESETS_AT - timedelta(days=2)


@pytest.fixture()
def set_user_id():
    token = current_db_user_id.set("test-uid")
    yield "test-uid"
    current_db_user_id.reset(token)


def _fuel(
    used: float = 40.0,
    spent: float = 0.5,
    cap: float = 1.0,
    resets_at: datetime = _RESETS_AT,
) -> dict[str, Any]:
    return {
        "weekly_used_percent": used,
        "weekly_resets_at": resets_at,
        "shorter_limit_until": None,
        "overflow_spent_usd": spent,
        "overflow_cap_usd": cap,
        "reported_at": resets_at - timedelta(days=3),
    }


def _entry(number: int, *, labels: list[str] | None = None) -> dict:
    return {
        "repo": "owner/repo",
        "number": number,
        "title": f"Issue {number}",
        "tier": "other",
        "labels": labels or [],
    }


def _estimates(tokens: dict[int, int | None]) -> dict[tuple[str, int], int | None]:
    return {("owner/repo", number): value for number, value in tokens.items()}


# ---------------------------------------------------------------------------
# sprint_budget
# ---------------------------------------------------------------------------


def test_no_fuel_means_no_sprint() -> None:
    assert sprint_budget(None, _NOW, 1_000_000, 5.0) is None


def test_the_budget_is_the_allowance_outside_the_reserve_and_the_overflow_cap() -> None:
    budget = sprint_budget(_fuel(), _NOW, 1_000_000, 5.0)

    assert budget is not None
    assert budget["start"] == _RESETS_AT - timedelta(days=7)
    assert budget["end"] == _RESETS_AT
    assert budget["allowance"]["budget_tokens"] == 900_000
    assert budget["overflow"]["budget_tokens"] == 200_000
    assert budget["budget_tokens"] == 1_100_000
    assert budget["spent_tokens"] == 500_000
    assert budget["left_tokens"] == 600_000
    assert budget["within_pace"] is True


def test_the_reserve_is_never_counted_as_spendable() -> None:
    budget = sprint_budget(_fuel(used=90.0, spent=1.0), _NOW, 1_000_000, 5.0)

    assert budget is not None
    assert budget["spent_tokens"] == budget["budget_tokens"]
    assert budget["left_tokens"] == 0


def test_a_reported_week_that_has_reset_leaves_the_whole_budget() -> None:
    now = _RESETS_AT + timedelta(days=1)
    budget = sprint_budget(_fuel(used=90.0, spent=1.0), now, 1_000_000, 5.0)

    assert budget is not None
    assert budget["start"] == _RESETS_AT
    assert budget["spent_tokens"] == 0
    assert budget["left_tokens"] == budget["budget_tokens"]
    assert budget["within_pace"] is None


# ---------------------------------------------------------------------------
# plan_sprint
# ---------------------------------------------------------------------------


def test_plan_fills_the_budget() -> None:
    """Scenario: Plan fills the budget — 100 left, issues of 40, 40 and 30."""
    plan, not_planned = plan_sprint(
        [_entry(1), _entry(2), _entry(3)], _estimates({1: 40, 2: 40, 3: 30}), 100
    )

    assert [item["number"] for item in plan] == [1, 2]
    assert not_planned == 1


def test_plan_goes_on_to_smaller_work_that_still_fits() -> None:
    plan, not_planned = plan_sprint(
        [_entry(1), _entry(2), _entry(3), _entry(4)],
        _estimates({1: 40, 2: 40, 3: 30, 4: 20}),
        100,
    )

    assert [item["number"] for item in plan] == [1, 2, 4]
    assert not_planned == 1


def test_plan_includes_unestimated_work_and_never_waits_on_the_author() -> None:
    entries = [_entry(2, labels=["needs-author"]), _entry(3)]

    plan, not_planned = plan_sprint(entries, {}, 100)

    assert plan == [
        {
            "repo": "owner/repo",
            "number": 3,
            "title": "Issue 3",
            "tier": "other",
            "size": None,
            "estimate_tokens": None,
        }
    ]
    assert not_planned == 0


# ---------------------------------------------------------------------------
# read_sprint
# ---------------------------------------------------------------------------


def _open_issue(number: int, created_at: datetime) -> dict[str, Any]:
    return {
        "number": number,
        "title": f"Issue {number}",
        "labels": [],
        "body": "",
        "created_at": created_at.isoformat(),
    }


@contextlib.contextmanager
def _two_repos(
    *,
    focus: list[dict] | None = None,
    unreadable: str | None = None,
    sizes: dict[tuple[str, int], int] | None = None,
    delays: dict[str, float] | None = None,
):
    """Repos A and B, each with one recent issue estimated at 60 of 100 tokens left; each
    GitHub read of a repo in *delays* takes that many seconds."""
    now = datetime.now(UTC)
    open_issues = {
        "owner/a": [_open_issue(1, now - timedelta(hours=2))],
        "owner/b": [_open_issue(2, now - timedelta(hours=1))],
    }

    async def list_open_issues(repo: str) -> list[dict[str, Any]]:
        await asyncio.sleep((delays or {}).get(repo, 0))
        if repo == unreadable:
            raise RuntimeError("gone")
        return open_issues[repo]

    async def list_all_issues(repo: str) -> list[dict[str, Any]]:
        await asyncio.sleep((delays or {}).get(repo, 0))
        if repo == unreadable:
            raise RuntimeError("gone")
        return [{**item, "state": "closed", "is_pull_request": False} for item in closed[repo]]

    # Closed issue 9 in owner/a: 3 points that cost 120 tokens.
    closed = {"owner/a": [_open_issue(9, now - timedelta(days=9))], "owner/b": []}
    usage = {"owner/a": {9: {"implementation": 120}}, "owner/b": {}}
    models = {"owner/a": {9: {"claude": 120}}, "owner/b": {}}

    estimates = [
        {"repo_name": "owner/a", "issue": 1, "kind": "implementation", "tokens": 60},
        {"repo_name": "owner/b", "issue": 2, "kind": "implementation", "tokens": 60},
    ]
    with (
        patch("db.list_runs", return_value=[]),
        patch("db.list_repos", return_value=[{"repo_name": "owner/a"}, {"repo_name": "owner/b"}]),
        patch(
            "db.get_fuel",
            return_value=_fuel(used=0.0, spent=0.0, resets_at=now + timedelta(days=3)),
        ),
        patch("db.list_estimates", return_value=estimates),
        patch("db.sizes_by_issue", return_value={("owner/a", 9): 3, **(sizes or {})}),
        patch(
            "db.usage_by_issue",
            side_effect=lambda _u, repo, by="kind": (models if by == "model" else usage)[repo],
        ),
        patch("db.list_backlog", return_value=[]),
        patch("db.list_milestones", return_value=[]),
        patch("db.list_focus", return_value=focus or []),
        patch("github.list_open_issues", AsyncMock(side_effect=list_open_issues)),
        patch("github.list_all_issues", AsyncMock(side_effect=list_all_issues)),
        patch.object(settings, "claude_weekly_allowance_tokens", 111),
        patch.object(settings, "claude_usd_per_million_tokens", 0.0),
    ):
        yield


async def test_read_sprint_plans_the_backlog_in_order(set_user_id: str) -> None:
    with _two_repos():
        result = await read_sprint()

    assert result["reported"] is True
    assert result["left_tokens"] == 100
    assert [(item["repo"], item["number"]) for item in result["plan"]] == [("owner/a", 1)]
    assert result["planned_tokens"] == 60
    assert result["not_planned"] == 1
    assert result["unreadable"] == []


async def test_read_sprint_states_its_capacity_in_points_at_the_price_of_a_point(
    set_user_id: str,
) -> None:
    """Scenario: How far the budget goes — a budget of 100 at 40 per point is 2 points."""
    with _two_repos():
        result = await read_sprint()

    assert result["budget_tokens"] == 100
    assert result["tokens_per_point"] == 40
    assert result["price_confidence"] == "low"
    assert result["capacity_points"] == 2


async def test_read_sprint_counts_the_points_planned_but_not_an_issue_to_split(
    set_user_id: str,
) -> None:
    with _two_repos(sizes={("owner/a", 1): 5, ("owner/b", 2): 21}):
        result = await read_sprint()

    assert [(item["number"], item.get("split", False)) for item in result["plan"]] == [
        (1, False),
        (2, True),
    ]
    assert result["planned_points"] == 5


async def test_read_sprint_records_its_planned_points_and_reads_the_velocity(
    set_user_id: str,
) -> None:
    """Scenario: Points planned against delivered — the points delivered sprint by sprint."""
    reports = [
        {"report": {"start": "old"}},
        {"report": {"points": {"planned": 40, "delivered": 31}}},
        {"report": {"points": {"planned": None, "delivered": 12}}},
    ]
    with (
        _two_repos(sizes={("owner/a", 1): 5}),
        patch("db.record_sprint_plan") as record,
        patch("db.list_sprint_reports", return_value=reports),
    ):
        result = await read_sprint()

    record.assert_called_once_with("test-uid", result["start"], 5)
    assert result["velocity"] == [31, 12]


def test_improvement_work_is_planned_first_within_its_share() -> None:
    """Scenario: Improvement share respected — a budget of 100 gives improvement work 10."""
    plan, not_planned = plan_with_improvement(
        [_entry(1), _entry(2), _entry(3), _entry(4)],
        {("owner/repo", 2), ("owner/repo", 3)},
        _estimates({1: 50, 2: 6, 3: 6, 4: 40}),
        left_tokens=100,
        improvement_tokens=10,
    )

    assert [(item["number"], item.get("improvement", False)) for item in plan] == [
        (2, True),
        (1, False),
        (4, False),
    ]
    assert not_planned == 1


def test_trials_are_planned_first_and_never_beyond_their_share() -> None:
    """Scenario: Trial share respected — a budget of 100 gives trials 10; a trial that
    does not fit is planned for a trusted model, and one that is improvement work too
    counts against the trial share."""
    plan, not_planned = plan_with_improvement(
        [_entry(1), _entry(2), _entry(3), _entry(4)],
        {("owner/repo", 3)},
        _estimates({1: 50, 2: 6, 3: 4, 4: 6}),
        left_tokens=100,
        improvement_tokens=10,
        trial_issues={("owner/repo", 2), ("owner/repo", 3), ("owner/repo", 4)},
        trial_tokens=10,
    )

    assert [
        (item["number"], item.get("trial", False), item.get("improvement", False)) for item in plan
    ] == [(2, True, False), (3, True, True), (1, False, False), (4, False, False)]
    assert sum(item["estimate_tokens"] for item in plan if item.get("trial")) <= 10
    assert not_planned == 0


def test_an_issue_whose_trial_failed_is_not_planned_as_a_trial() -> None:
    """Scenario: Failed trial redone — route_run gives the redo to a trusted model, so the
    plan does not count it against the trial share."""
    haiku = "claude-haiku"
    runs = [
        {
            "id": n,
            "repo_name": "owner/repo",
            "issue": n,
            "size": 1,
            "model": haiku,
            "kind": "tests" if n <= 5 else "implementation",
            "tokens_in": 100,
            "tokens_out": 10,
            "cost_usd": None,
            "rework": 1 if n == 6 else 0,
            "retries": 0,
            "audit_findings": 0,
        }
        for n in range(1, 7)
    ]
    estimates = [
        {"repo_name": "owner/repo", "issue": number, "kind": "implementation", "tokens": 6}
        for number in (6, 7)
    ]
    fuel = {**fuel_status(_fuel(used=0.0), _NOW), "accounts": []}

    found = trial_issues(
        estimates,
        {("owner/repo", 6): 1, ("owner/repo", 7): 1},
        runs,
        {"owner/repo": set(range(1, 6))},
        fuel,
        5.0,
    )

    assert found == {("owner/repo", 7)}


def _due_audit(kind: str, estimate: int | None) -> dict[str, Any]:
    return {
        "repo": "owner/repo",
        "kind": kind,
        "capability": None,
        "estimate_tokens": estimate,
        "confidence": "normal",
        "samples": 5,
    }


def test_due_audits_share_the_budget_after_improvement_work() -> None:
    """Scenario: Audits share the budget — 40, 40 and an audit of 30 in 100."""
    plan, not_planned = plan_with_improvement(
        [_entry(1), _entry(2), _entry(3)],
        {("owner/repo", 3)},
        _estimates({1: 40, 2: 40, 3: 5}),
        left_tokens=100,
        improvement_tokens=10,
        due_audits=[_due_audit("security", 30), _due_audit("tests", 90)],
    )

    assert [item.get("number") or item["audit"] for item in plan] == [3, "security", 1]
    assert sum(item["estimate_tokens"] for item in plan) <= 100
    assert not_planned == 2


def test_an_audit_no_run_has_measured_is_not_planned() -> None:
    plan, not_planned = plan_with_improvement(
        [_entry(1)],
        set(),
        _estimates({1: 10}),
        left_tokens=100,
        improvement_tokens=10,
        due_audits=[_due_audit("north-star", None)],
    )

    assert [item["number"] for item in plan] == [1]
    assert not_planned == 0


def _due_review(milestone: int, estimate: int | None) -> dict[str, Any]:
    return {
        "repo": "owner/repo",
        "milestone": milestone,
        "title": f"Milestone {milestone}",
        "estimate_tokens": estimate,
        "confidence": "low",
    }


def test_due_milestone_reviews_share_the_budget_after_the_audits() -> None:
    """An unestimated review is planned while budget is left; an estimated one counts."""
    plan, not_planned = plan_with_improvement(
        [_entry(1), _entry(2)],
        set(),
        _estimates({1: 30, 2: 30}),
        left_tokens=100,
        improvement_tokens=0,
        due_audits=[_due_audit("security", 30)],
        due_reviews=[_due_review(7, None), _due_review(8, 30), _due_review(9, 50)],
    )

    assert [
        item.get("number") or item.get("audit") or item["milestone_review"] for item in plan
    ] == ["security", 7, 8, 1]
    assert not_planned == 2


async def test_read_sprint_plans_the_due_audits_and_names_repos_it_could_not_audit(
    set_user_id: str,
) -> None:
    history = {
        "model": "claude",
        "repos": [],
        "due": [{**_due_audit("security", 30), "repo": "owner/b"}],
        "unreadable": ["owner/c"],
    }
    with _two_repos(), patch("tools.sprints.audit_history", AsyncMock(return_value=history)):
        result = await read_sprint()

    assert [(item["repo"], item.get("audit") or item["number"]) for item in result["plan"]] == [
        ("owner/b", "security"),
        ("owner/a", 1),
    ]
    assert result["planned_tokens"] == 90
    assert result["planned_points"] == 0
    assert result["unreadable"] == ["owner/c"]


def test_improvement_work_never_takes_more_than_is_left() -> None:
    plan, _ = plan_with_improvement(
        [_entry(1), _entry(2)],
        {("owner/repo", 1)},
        _estimates({1: 8, 2: 1}),
        left_tokens=5,
        improvement_tokens=10,
    )

    assert [item["number"] for item in plan] == [2]


def _experiment_row(issues: list[int]) -> dict[str, Any]:
    return {
        "id": 4,
        "repo_name": "owner/b",
        "title": "Self-review",
        "change": "Review the diff first.",
        "measure": "rework_rate",
        "baseline": 40.0,
        "target": 10.0,
        "issues": issues,
        "state": "open",
        "results": [],
        "created_at": _NOW,
    }


async def test_read_sprint_plans_open_experiments_first_in_their_share(
    set_user_id: str,
) -> None:
    with (
        _two_repos(),
        patch("db.list_open_experiments", return_value=[_experiment_row([2])]),
        patch.object(settings, "improvement_share_percent", 60),
    ):
        result = await read_sprint()

    assert result["improvement_budget_tokens"] == 60
    assert [(item["repo"], item["number"], item.get("improvement")) for item in result["plan"]] == [
        ("owner/b", 2, True)
    ]


def test_with_no_price_there_is_no_capacity() -> None:
    assert capacity_points(100, price_per_point([])) is None


async def test_read_sprint_replans_when_focus_changes(set_user_id: str) -> None:
    """Scenario: Focus changes mid-sprint — the plan is redone from the new order."""
    focus = [{"repo_name": "owner/b", "milestone_id": None}]

    with _two_repos(focus=focus):
        result = await read_sprint()

    assert [(item["repo"], item["number"]) for item in result["plan"]] == [("owner/b", 2)]
    assert result["plan"][0]["tier"] == "focus"


async def test_read_sprint_plans_the_repos_it_can_read(set_user_id: str) -> None:
    with _two_repos(unreadable="owner/a"):
        result = await read_sprint()

    assert result["unreadable"] == ["owner/a"]
    assert [(item["repo"], item["number"]) for item in result["plan"]] == [("owner/b", 2)]


async def test_read_sprint_names_a_repo_whose_runs_it_cannot_price(set_user_id: str) -> None:
    run = {**_ledger_run(1, "claude", 10), "repo_name": "owner/a"}
    with (
        _two_repos(unreadable="owner/a"),
        patch("db.list_runs", return_value=[run]),
    ):
        result = await read_sprint()

    assert result["unreadable"] == ["owner/a"]
    assert [(item["repo"], item["number"]) for item in result["plan"]] == [("owner/b", 2)]


async def test_read_sprint_names_every_repo_when_the_audits_cannot_be_read(
    set_user_id: str,
) -> None:
    with (
        _two_repos(),
        patch("tools.sprints.audit_history", AsyncMock(side_effect=RuntimeError("gone"))),
    ):
        result = await read_sprint()

    assert result["unreadable"] == ["owner/a", "owner/b"]
    assert [(item["repo"], item["number"]) for item in result["plan"]] == [("owner/a", 1)]


async def test_read_sprint_reads_the_repos_at_once(set_user_id: str) -> None:
    now = datetime.now(UTC)
    listing = {"owner/a": asyncio.Event(), "owner/b": asyncio.Event()}
    other = {"owner/a": "owner/b", "owner/b": "owner/a"}
    open_issues = {
        "owner/a": [_open_issue(1, now - timedelta(hours=2))],
        "owner/b": [_open_issue(2, now - timedelta(hours=1))],
    }

    async def list_open_issues(repo: str) -> list[dict[str, Any]]:
        # One after another, the first listing would wait for a second that never starts.
        listing[repo].set()
        await asyncio.wait_for(listing[other[repo]].wait(), 5)
        return open_issues[repo]

    with (
        _two_repos(),
        patch("github.list_open_issues", AsyncMock(side_effect=list_open_issues)),
    ):
        result = await read_sprint()

    assert result["unreadable"] == []
    assert [(item["repo"], item["number"]) for item in result["plan"]] == [("owner/a", 1)]


async def test_read_sprint_reads_the_backlog_records_off_the_event_loop(set_user_id: str) -> None:
    # One after another, or on the event loop, the barrier is never met.
    both_reading = threading.Barrier(2, timeout=5)

    def list_backlog(_user_id: str, _repo: str) -> list[dict[str, Any]]:
        both_reading.wait()
        return []

    with (
        _two_repos(),
        patch("db.list_backlog", side_effect=list_backlog),
    ):
        result = await read_sprint()

    assert result["unreadable"] == []


async def test_read_sprint_reads_the_usage_history_off_the_event_loop(set_user_id: str) -> None:
    # On the event loop, the usage reads would hold the call past its own deadline.
    release = threading.Event()

    def usage_by_issue(_user_id: str, _repo: str, by: str = "kind") -> dict:
        release.wait(3)
        return {}

    with (
        _two_repos(),
        patch("db.usage_by_issue", side_effect=usage_by_issue),
        patch("tools.sprints._SPRINT_SECONDS", 0.3),
    ):
        try:
            result = await asyncio.wait_for(read_sprint(), 5)
        finally:
            release.set()

    assert result["unreadable"] == ["owner/a", "owner/b"]


async def test_read_sprint_names_every_repo_when_the_usage_history_cannot_be_read(
    set_user_id: str,
) -> None:
    with (
        _two_repos(),
        patch("db.usage_by_issue", side_effect=RuntimeError("gone")),
    ):
        result = await read_sprint()

    assert result["unreadable"] == ["owner/a", "owner/b"]
    assert [(item["repo"], item["number"]) for item in result["plan"]] == [("owner/a", 1)]


async def test_read_sprint_names_a_repo_it_did_not_read_in_time(set_user_id: str) -> None:
    run = {**_ledger_run(1, "claude", 10), "repo_name": "owner/a"}
    with (
        _two_repos(delays={"owner/a": 60}),
        patch("db.list_runs", return_value=[run]),
        patch("tools.sprints._SPRINT_SECONDS", 0.2),
    ):
        result = await asyncio.wait_for(read_sprint(), 5)

    assert result["unreadable"] == ["owner/a"]
    assert [(item["repo"], item["number"]) for item in result["plan"]] == [("owner/b", 2)]


async def test_read_sprint_names_every_repo_when_the_audits_are_not_read_in_time(
    set_user_id: str,
) -> None:
    async def audit_history(_user_id: str) -> dict[str, Any]:
        await asyncio.sleep(60)
        raise AssertionError("not cut short")

    with (
        _two_repos(),
        patch("tools.sprints.audit_history", audit_history),
        patch("tools.sprints._SPRINT_SECONDS", 0.2),
    ):
        result = await asyncio.wait_for(read_sprint(), 5)

    assert result["unreadable"] == ["owner/a", "owner/b"]
    assert [(item["repo"], item["number"]) for item in result["plan"]] == [("owner/a", 1)]


async def test_read_sprint_names_every_repo_when_the_milestone_reviews_cannot_be_read(
    set_user_id: str,
) -> None:
    with (
        _two_repos(),
        patch("tools.sprints.review_history", AsyncMock(side_effect=RuntimeError("gone"))),
    ):
        result = await read_sprint()

    assert result["unreadable"] == ["owner/a", "owner/b"]
    assert [(item["repo"], item["number"]) for item in result["plan"]] == [("owner/a", 1)]


async def test_read_sprint_names_every_repo_when_the_milestone_reviews_are_not_read_in_time(
    set_user_id: str,
) -> None:
    async def review_history(_user_id: str) -> dict[str, Any]:
        await asyncio.sleep(60)
        raise AssertionError("not cut short")

    with (
        _two_repos(),
        patch("tools.sprints.review_history", review_history),
        patch("tools.sprints._SPRINT_SECONDS", 0.2),
    ):
        result = await asyncio.wait_for(read_sprint(), 5)

    assert result["unreadable"] == ["owner/a", "owner/b"]
    assert [(item["repo"], item["number"]) for item in result["plan"]] == [("owner/a", 1)]


async def test_read_sprint_with_no_fuel_has_no_sprint(set_user_id: str) -> None:
    with patch("db.get_fuel", return_value=None):
        result = await read_sprint()

    assert result["reported"] is False
    assert "report_fuel" in result["explanation"]


async def test_read_sprint_is_registered_read_only() -> None:
    tools = {tool.name: tool for tool in await main.mcp.list_tools()}
    assert tools["read_sprint"].annotations.readOnlyHint is True


# ---------------------------------------------------------------------------
# The ended sprint and its report
# ---------------------------------------------------------------------------

_END = _RESETS_AT - timedelta(days=7)
_START = _END - timedelta(days=7)


def test_the_ended_sprint_is_the_week_before_the_current_one() -> None:
    assert ended_sprint(_fuel(), _NOW) == (_START, _END)


def test_no_fuel_means_no_sprint_has_ended() -> None:
    assert ended_sprint(None, _NOW) is None


def _run(
    issue: int,
    *,
    cost: float | None = None,
    retries: int = 0,
    rework: int = 0,
    repo: str = "owner/repo",
    model: str = "claude",
) -> dict[str, Any]:
    return {
        "repo_name": repo,
        "issue": issue,
        "model": model,
        "tokens_in": 100,
        "tokens_out": 10,
        "cost_usd": cost,
        "retries": retries,
        "rework": rework,
    }


def _ledger_run(run_id: int, model: str, tokens: int) -> dict[str, Any]:
    return {
        "id": run_id,
        "repo_name": "owner/repo",
        "issue": run_id,
        "size": 1,
        "model": model,
        "kind": "tests",
        "tokens_in": tokens,
        "tokens_out": 0,
        "cost_usd": None,
        "rework": 0,
        "retries": 0,
        "audit_findings": 0,
    }


_TRIAL_BUDGET = {
    "budget_tokens": 150_500_000,
    "spent_tokens": 31_000_000,
    "start": _START,
    "end": _END,
}


def test_trial_spend_counts_only_this_sprints_trial_runs() -> None:
    """DeepSeek's first five runs were trials this sprint, their 5M of the 86M its runs reported;
    Qwen's trial ran in an earlier sprint and counts for nothing."""
    earlier = _ledger_run(1, "qwen/qwen-coder", 500_000_000)
    in_sprint = [_ledger_run(n, "deepseek/deepseek-chat", 1_000_000) for n in range(2, 8)]
    in_sprint.append(_ledger_run(8, "claude", 80_000_000))
    closed = {"owner/repo": set(range(1, 9))}

    with patch("db.list_runs", return_value=in_sprint):
        share = trial_share("uid", _TRIAL_BUDGET, [earlier, *in_sprint], closed)

    assert share == {
        "budget_tokens": 15_050_000,
        "spent_tokens": 1_802_326,
        "left_tokens": 13_247_674,
    }


def test_trial_spend_is_never_more_than_the_sprints_spending() -> None:
    """The sprint of #447: trial runs reported 220M of the 300M tokens its runs reported where
    it spent 31M, so the trials count 220/300 of the 31M."""
    in_sprint = [_ledger_run(n, "deepseek/deepseek-chat", 44_000_000) for n in range(1, 6)]
    in_sprint.append(_ledger_run(6, "claude", 80_000_000))

    with patch("db.list_runs", return_value=in_sprint):
        share = trial_share("uid", _TRIAL_BUDGET, in_sprint, {"owner/repo": set(range(1, 7))})

    assert share == {"budget_tokens": 15_050_000, "spent_tokens": 22_733_333, "left_tokens": 0}


def test_trial_spend_reaches_the_sprints_spending_when_every_run_was_a_trial() -> None:
    """Every run reported 220M where the sprint spent 31M: the trials spent all of it."""
    in_sprint = [_ledger_run(n, "deepseek/deepseek-chat", 44_000_000) for n in range(1, 6)]

    with patch("db.list_runs", return_value=in_sprint):
        share = trial_share("uid", _TRIAL_BUDGET, in_sprint, {"owner/repo": set(range(1, 6))})

    assert share["spent_tokens"] == _TRIAL_BUDGET["spent_tokens"]


def test_trial_spend_is_the_trial_runs_tokens_when_runs_reported_less_than_was_spent() -> None:
    in_sprint = [
        _ledger_run(1, "deepseek/deepseek-chat", 1_000_000),
        _ledger_run(2, "claude", 1_000_000),
    ]

    with patch("db.list_runs", return_value=in_sprint):
        share = trial_share("uid", _TRIAL_BUDGET, in_sprint, {"owner/repo": {1, 2}})

    assert share == {
        "budget_tokens": 15_050_000,
        "spent_tokens": 1_000_000,
        "left_tokens": 14_050_000,
    }


def test_trial_spend_is_zero_when_the_sprint_reported_no_run_tokens() -> None:
    with patch("db.list_runs", return_value=[]):
        share = trial_share("uid", _TRIAL_BUDGET, [], {})

    assert share == {"budget_tokens": 15_050_000, "spent_tokens": 0, "left_tokens": 15_050_000}


def test_spending_splits_claude_runs_from_overflow_runs() -> None:
    runs = [
        _run(1),
        _run(2),
        _run(3, cost=0.104, model="deepseek"),
        _run(4, cost=0.2, model="deepseek"),
    ]

    spending = sprint_spending(runs, _fuel(resets_at=_END), _END)

    assert spending["claude"] == {
        "runs": 2,
        "tokens": 220,
        "allowance_used_percent": 40.0,
        "accounts": [{"name": "unnamed", "runs": 2, "tokens": 220}],
    }
    assert spending["overflow"] == {
        "runs": 2,
        "tokens": 220,
        "cost_usd": 0.3,
        "spent_usd": 0.5,
        "cap_usd": 1.0,
    }
    assert spending["models"] == [
        {"model": "claude", "runs": 2, "tokens": 220, "cost_usd": 0.0},
        {"model": "deepseek", "runs": 2, "tokens": 220, "cost_usd": 0.3},
    ]


def test_spending_leaves_out_a_fuel_report_on_another_week() -> None:
    spending = sprint_spending([], _fuel(resets_at=_RESETS_AT), _END)

    assert spending["claude"]["allowance_used_percent"] is None
    assert spending["overflow"]["spent_usd"] is None
    assert spending["overflow"]["cap_usd"] is None


def _estimate(issue: int, tokens: int | None, capability: str | None = "backlog") -> dict:
    return {
        "repo_name": "owner/repo",
        "issue": issue,
        "kind": "implementation",
        "capability": capability,
        "tokens": tokens,
    }


def test_estimate_accuracy_compares_each_issue_and_each_kind_and_capability() -> None:
    estimates = [_estimate(1, 100), _estimate(2, 300), _estimate(3, 50, capability=None)]
    usage = {"owner/repo": {1: {"implementation": 150, "tests": 50}, 2: {"tests": 100}, 3: {}}}

    sizes = {("owner/repo", 1): 2}

    accuracy = estimate_accuracy([("owner/repo", n) for n in (1, 2, 3)], estimates, usage, sizes)

    assert [
        (i["number"], i["size"], i["actual_tokens"], i["ratio"]) for i in accuracy["issues"]
    ] == [
        (1, 2, 200, 2.0),
        (2, None, 100, 0.33),
    ]
    assert accuracy["by_kind_and_capability"] == [
        {
            "kind": "implementation",
            "capability": "backlog",
            "issues": 2,
            "estimate_tokens": 400,
            "actual_tokens": 300,
            "ratio": 0.75,
        }
    ]
    assert accuracy["by_size"] == [
        {"size": 2, "issues": 1, "estimate_tokens": 100, "actual_tokens": 200, "ratio": 2.0},
        {"size": None, "issues": 1, "estimate_tokens": 300, "actual_tokens": 100, "ratio": 0.33},
    ]


def test_estimate_accuracy_skips_issues_without_an_estimate() -> None:
    usage = {"owner/repo": {1: {"tests": 10}, 2: {"tests": 10}}}

    accuracy = estimate_accuracy(
        [("owner/repo", 1), ("owner/repo", 2)], [_estimate(1, None)], usage, {}
    )

    assert accuracy == {"issues": [], "by_kind_and_capability": [], "by_size": []}


def _accuracy(issue: int, estimate: int, actual: int) -> dict[str, Any]:
    return {
        "repo": "owner/repo",
        "number": issue,
        "kind": "implementation",
        "capability": "backlog",
        "size": 5,
        "estimate_tokens": estimate,
        "actual_tokens": actual,
        "ratio": round(actual / estimate, 2),
    }


def test_a_repeated_estimate_miss_is_a_finding_on_each_issue() -> None:
    """Scenario: Repeated estimate miss."""
    issues = [_accuracy(1, 40_000, 95_000), _accuracy(2, 10_000, 25_000)]

    findings = sprint_findings(_START, _END, sizes_misjudged(issues), [])

    assert [(f["repo"], f["issue"]) for f in findings] == [("owner/repo", 1), ("owner/repo", 2)]
    assert findings[0]["misses"][0]["kind"] == "size_misjudged"


def test_only_an_issue_over_twice_its_estimate_is_a_size_misjudged() -> None:
    """Scenario: Size misjudged."""
    issues = [_accuracy(1, 100, 201), _accuracy(2, 100, 200), _accuracy(3, 100, 20)]

    assert [issue["number"] for issue in sizes_misjudged(issues)] == [1]


def test_retries_and_rework_on_an_issue_are_one_finding() -> None:
    runs = [_run(5, retries=2), _run(5, rework=1), _run(6)]

    (finding,) = sprint_findings(_START, _END, [], runs)

    assert finding["issue"] == 5
    assert finding["misses"] == [{"kind": "retry", "count": 2}, {"kind": "rework", "count": 1}]
    assert finding["text"].endswith("review: 2 retries. 1 rework.")


def _listed(
    number: int,
    state: str = "open",
    closed_at: datetime | None = None,
    state_reason: str | None = None,
    *,
    is_pull_request: bool = False,
    body: str = "",
) -> dict[str, Any]:
    return {
        "number": number,
        "body": body,
        "title": f"Issue {number}",
        "url": f"https://github.com/owner/repo/issues/{number}",
        "state": state,
        "is_pull_request": is_pull_request,
        "closed_at": closed_at.isoformat().replace("+00:00", "Z") if closed_at else None,
        "state_reason": state_reason,
    }


@contextlib.contextmanager
def _ended_sprint(
    *,
    stored: dict | None = None,
    claimed: bool = True,
    unreadable: str | None = None,
):
    """A sprint with two milestones done, issues 1 and 2 delivered and 10-12 carried over."""
    inside = _START + timedelta(days=2)
    listing = [
        _listed(1, "closed", inside, "completed"),
        _listed(2, "closed", inside, "completed"),
        _listed(3, "closed", inside, "not_planned"),
        _listed(4, "closed", _START - timedelta(hours=1), "completed"),
        _listed(5, "closed", _END, "completed"),
        _listed(6, "closed", inside, is_pull_request=True),
        _listed(10),
        _listed(11),
        _listed(12),
        _listed(13),
    ]
    runs = [_run(10, retries=1), _run(11), _run(12, cost=0.25), _run(1)]

    async def list_all_issues(repo: str) -> list[dict[str, Any]]:
        if repo == unreadable:
            raise RuntimeError("gone")
        return listing

    mocks = {
        "notify": AsyncMock(return_value=True),
        "record_note": MagicMock(),
        "claim": MagicMock(
            side_effect=lambda uid, start, end, report: {"report": report} if claimed else None
        ),
    }
    with (
        patch("db.get_fuel", return_value=_fuel(resets_at=_RESETS_AT)),
        patch("tools.sprints.datetime", wraps=datetime) as clock,
        patch("db.get_sprint_report", return_value=stored),
        patch("db.list_runs", return_value=runs) as list_runs,
        patch("db.list_repos", return_value=[{"repo_name": "owner/repo"}]),
        patch("github.list_all_issues", AsyncMock(side_effect=list_all_issues)),
        patch("db.usage_by_issue", return_value={1: {"implementation": 500}, 2: {"tests": 10}}),
        patch("db.list_estimates", return_value=[_estimate(1, 100), _estimate(2, 10)]),
        patch(
            "db.sizes_by_issue",
            return_value={("owner/repo", 1): 3, ("owner/repo", 2): 2, ("owner/repo", 10): 5},
        ),
        patch("db.sprint_planned_points", return_value=8) as planned_points,
        patch(
            "db.milestones_done_between",
            return_value=[
                {"repo_name": "owner/repo", "id": 7, "title": "M7", "done_at": inside},
                {"repo_name": "owner/repo", "id": 8, "title": "M8", "done_at": inside},
            ],
        ),
        patch("db.claim_sprint_report", mocks["claim"]),
        patch("db.record_note", mocks["record_note"]),
        patch("tools.sprints.notify.send", mocks["notify"]),
    ):
        clock.now.return_value = _NOW
        mocks["list_runs"] = list_runs
        mocks["planned_points"] = planned_points
        yield mocks


async def test_report_sprint_reports_the_sprint_that_ended(set_user_id: str) -> None:
    """Scenario: Sprint ends — one push and a report on delivery, spending, estimates and
    carryover."""
    with _ended_sprint() as mocks:
        result = await report_sprint()

    assert result["reported"] is True
    assert result["first_report"] is True
    assert (result["start"], result["end"]) == (_START.isoformat(), _END.isoformat())
    mocks["list_runs"].assert_called_once_with("test-uid", start=_START, end=_END)
    assert [m["id"] for m in result["delivered"]["milestones"]] == [7, 8]
    assert [i["number"] for i in result["delivered"]["issues"]] == [1, 2]
    assert [i["number"] for i in result["carryover"]] == [10, 11, 12]
    assert result["spending"]["claude"]["tokens"] == 330
    assert result["spending"]["overflow"]["cost_usd"] == 0.25
    assert [(i["number"], i["ratio"]) for i in result["estimates"]["issues"]] == [
        (1, 5.0),
        (2, 1.0),
    ]
    assert result["points"] == {"planned": 8, "delivered": 5}
    mocks["planned_points"].assert_called_once_with("test-uid", _START, _END)
    assert [i["number"] for i in result["sizes_misjudged"]] == [1]
    assert [f["issue"] for f in result["findings"]] == [1, 10]
    assert result["experiments"] == []
    assert result["unreadable"] == []

    mocks["claim"].assert_called_once()
    notes = mocks["record_note"].call_args_list
    assert [(c.args[3], c.kwargs["issue"]) for c in notes] == [("finding", 1), ("finding", 10)]
    mocks["notify"].assert_awaited_once()
    push = mocks["notify"].await_args.kwargs
    assert push["title"] == "Sprint report: 2026-09-27 to 2026-10-04"
    assert push["body"].splitlines() == [
        "Delivered: 2 milestones, 2 issues.",
        "Points: 5 delivered, of 8 planned.",
        "Spent: 330 Claude tokens (unnamed: 330); 110 overflow tokens, $0.25.",
        "Estimates: actual 4.64x estimated over 2 issues.",
        "Sizes misjudged: 1.",
        "Audits: 0, filing 0 findings.",
        "Carried over: 3 issues.",
        "Findings: 2.",
    ]


def _audit_run(finished_at: datetime, issues: list[int]) -> dict[str, Any]:
    return {
        "repo_name": "owner/repo",
        "kind": "security",
        "capability": None,
        "finished_at": finished_at,
        "outcome": "findings" if issues else "clean",
        "model": "claude",
        "issues": issues,
        "tokens_in": 20,
        "tokens_out": 10,
    }


async def test_report_sprint_lists_the_audits_that_ran_with_their_findings(
    set_user_id: str,
) -> None:
    """Scenario: Audits in the review."""
    inside = _START + timedelta(days=2)
    runs = [
        _audit_run(_START - timedelta(hours=1), [30]),
        _audit_run(inside, [40, 41]),
        _audit_run(_END, [50]),
    ]
    with _ended_sprint() as mocks, patch("db.list_audit_runs", return_value=runs):
        result = await report_sprint()

    assert result["audits"] == [
        {
            "repo": "owner/repo",
            "kind": "security",
            "capability": None,
            "finished_at": inside.isoformat(),
            "outcome": "findings",
            "model": "claude",
            "issues": [40, 41],
            "tokens": 30,
        }
    ]
    assert "Audits: 1, filing 2 findings." in mocks["notify"].await_args.kwargs["body"]


async def test_report_sprint_lists_every_open_experiment(set_user_id: str) -> None:
    with (
        _ended_sprint(),
        patch("db.list_open_experiments", return_value=[_experiment_row([50])]),
    ):
        result = await report_sprint()

    [experiment] = result["experiments"]
    assert (experiment["id"], experiment["repo"], experiment["issues"]) == (4, "owner/b", [50])
    assert (experiment["measure"], experiment["baseline"], experiment["target"]) == (
        "rework_rate",
        40.0,
        10.0,
    )
    assert (experiment["state"], experiment["results"]) == ("open", [])


_WIDGETS = "Build it.\n\n---\nSpec change: #1\nCapability: widgets"


def test_a_failure_on_three_issues_of_one_capability_is_repeated() -> None:
    runs = [
        *(_run(n, retries=1) for n in (1, 2, 3)),
        _run(1, rework=1),
        _run(2, rework=2),
        _run(4, retries=1),
        _run(1, retries=1, repo="owner/b"),
    ]
    capabilities = {
        **{("owner/repo", n): "widgets" for n in (1, 2, 3)},
        ("owner/repo", 4): None,
        ("owner/b", 1): "widgets",
    }

    assert repeated_failures(runs, capabilities) == [
        {"repo": "owner/repo", "outcome": "retry", "capability": "widgets", "issues": [1, 2, 3]}
    ]


@contextlib.contextmanager
def _three_retries_in_widgets():
    listing = [_listed(n, body=_WIDGETS) for n in (10, 11, 12)]
    with (
        _ended_sprint(),
        patch("db.list_runs", return_value=[_run(n, retries=1) for n in (10, 11, 12)]),
        patch("github.list_all_issues", AsyncMock(return_value=listing)),
        patch("db.create_experiment") as create,
    ):
        yield create


async def test_report_sprint_stops_the_line_with_an_experiment(set_user_id: str) -> None:
    with _three_retries_in_widgets() as create:
        result = await report_sprint()

    assert result["stop_the_line"] == [
        {"repo": "owner/repo", "outcome": "retry", "capability": "widgets", "issues": [10, 11, 12]}
    ]
    create.assert_called_once()
    user_id, repo, title, _, _, baseline, target, issues = create.call_args.args
    assert (user_id, repo, title) == ("test-uid", "owner/repo", "Stop the line: retry in widgets")
    assert (baseline, target, issues) == (3, 0, [10, 11, 12])


async def test_report_sprint_keeps_the_line_stopped_by_an_open_experiment(
    set_user_id: str,
) -> None:
    open_fix = {
        **_experiment_row([10, 11, 12]),
        "repo_name": "owner/repo",
        "title": "Stop the line: retry in widgets",
    }
    with (
        _three_retries_in_widgets() as create,
        patch("db.list_open_experiments", return_value=[open_fix]),
    ):
        result = await report_sprint()

    create.assert_not_called()
    assert [e["issues"] for e in result["experiments"]] == [[10, 11, 12]]


async def test_report_sprint_returns_a_stored_report_without_sending(set_user_id: str) -> None:
    stored = {"report": {"start": _START.isoformat(), "findings": []}}

    with _ended_sprint(stored=stored) as mocks:
        result = await report_sprint()

    assert result == {"reported": True, "first_report": False, **stored["report"]}
    mocks["claim"].assert_not_called()
    mocks["record_note"].assert_not_called()
    mocks["notify"].assert_not_awaited()


async def test_report_sprint_that_loses_the_claim_returns_the_winners_report(
    set_user_id: str,
) -> None:
    winner = {"start": "winner", "findings": ["sentinel"]}

    with (
        _ended_sprint(claimed=False) as mocks,
        patch("db.get_sprint_report", side_effect=[None, {"report": winner}]),
    ):
        result = await report_sprint()

    assert result == {"reported": True, "first_report": False, **winner}
    mocks["record_note"].assert_not_called()
    mocks["notify"].assert_not_awaited()


async def test_report_sprint_reports_the_repos_it_can_read(set_user_id: str) -> None:
    with _ended_sprint(unreadable="owner/repo") as mocks:
        result = await report_sprint()

    assert result["unreadable"] == ["owner/repo"]
    assert result["delivered"]["issues"] == []
    mocks["notify"].assert_awaited_once()


async def test_report_sprint_with_no_fuel_reports_nothing(set_user_id: str) -> None:
    with patch("db.get_fuel", return_value=None):
        result = await report_sprint()

    assert result["reported"] is False
    assert "report_fuel" in result["explanation"]


async def test_report_sprint_is_registered_as_a_write() -> None:
    tools = {tool.name: tool for tool in await main.mcp.list_tools()}
    assert tools["report_sprint"].annotations is None or not (
        tools["report_sprint"].annotations.readOnlyHint
    )


def test_spending_splits_claude_runs_by_account() -> None:
    runs = [{**_run(1), "account": "main"}, {**_run(2), "account": "factory"}, _run(3, cost=0.1)]

    claude = sprint_spending(runs, None, _END)["claude"]

    assert claude["accounts"] == [
        {"name": "factory", "runs": 1, "tokens": 110},
        {"name": "main", "runs": 1, "tokens": 110},
    ]


def test_the_budget_counts_every_accounts_share_less_its_reserve() -> None:
    now = _END - timedelta(days=3)
    accounts = [
        {
            "name": "factory",
            "share_percent": 100.0,
            "reserve_percent": 10.0,
            "reserve_released": False,
            "used_percent": 10.0,
            "within_pace": False,
            "usable_percent": 70.0,
            "paused": False,
        },
        {
            "name": "main",
            "share_percent": 65.0,
            "reserve_percent": 6.5,
            "reserve_released": False,
            "used_percent": 60.0,
            "within_pace": True,
            "usable_percent": 0.0,
            "paused": False,
        },
    ]

    budget = sprint_budget(_fuel(resets_at=_END), now, 1_000, 5.0, accounts)

    # factory 90 + main 58.5 of 1000 tokens; main's 60 used counts only up to its 58.5.
    assert budget["allowance"]["budget_tokens"] == 900 + 585
    assert budget["allowance"]["spent_tokens"] == 100 + 585
    # factory is behind pace and main has nothing usable left: nothing is within pace.
    assert budget["within_pace"] is False

    main_released = {**accounts[1], "reserve_released": True, "usable_percent": 5.0}
    released = sprint_budget(_fuel(resets_at=_END), now, 1_000, 5.0, [accounts[0], main_released])

    # main's reserve is released in its last 24 hours: its whole 65 counts, 60 of it spent.
    assert released["allowance"]["budget_tokens"] == 900 + 650
    assert released["allowance"]["spent_tokens"] == 100 + 600
    assert released["within_pace"] is True


def test_plan_offers_splitting_an_issue_too_big_to_plan() -> None:
    """An issue sized larger than 13 is not planned itself; splitting it is."""
    entries = [_entry(1), _entry(2)]

    plan, _ = plan_sprint(entries, {}, 100, {("owner/repo", 1): db.TOO_BIG})

    assert [(item["number"], item.get("split")) for item in plan] == [(1, True), (2, None)]


async def test_read_sprint_counts_only_the_trial_runs_share_of_the_sprints_spending(
    set_user_id: str,
) -> None:
    """A sprint of trusted and trial runs whose reported tokens exceed what it spent: the
    trials' figure is their share of the spending, below it."""
    now = datetime.now(UTC)
    runs = [
        {**_ledger_run(1, "claude", 200), "repo_name": "owner/a"},
        {**_ledger_run(2, "deepseek/deepseek-chat", 100), "repo_name": "owner/a"},
        {**_ledger_run(3, "deepseek/deepseek-chat", 100), "repo_name": "owner/a"},
    ]
    with (
        _two_repos(),
        patch("db.list_runs", return_value=runs),
        patch(
            "db.get_fuel",
            return_value=_fuel(used=50.0, spent=0.0, resets_at=now + timedelta(days=3)),
        ),
    ):
        result = await read_sprint()

    assert result["spent_tokens"] == 56
    assert result["trial_spent_tokens"] == 28

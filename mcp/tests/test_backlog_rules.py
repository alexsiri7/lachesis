"""Unit tests for mcp/backlog_rules.py — the backlog ordering rules, on plain data."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from backlog_rules import (
    Focus,
    Tier,
    TieredIssue,
    ageing_candidates,
    ageing_threshold,
    apply_ageing,
    assign_tier,
    author_request_candidates,
    focus_of,
    is_recent_author_request,
    is_started,
    rank,
    unblocked_since,
)

_NOW = datetime(2026, 10, 4, 12, tzinfo=UTC)
_RESET = datetime(2026, 9, 29, 9, tzinfo=UTC)
_THRESHOLD = datetime(2026, 9, 15, 9, tzinfo=UTC)
_NO_FOCUS = Focus(whole_repo=False, milestone_ids=frozenset())


def _milestone(id: int = 1, **fields: Any) -> dict[str, Any]:
    return {"id": id, "started_at": _RESET, "dropped_at": None, **fields}


def _tier(labels: tuple[str, ...] = (), **facts: Any) -> Tier:
    issue = {
        "number": 1,
        "title": "Issue",
        "labels": list(labels),
        "created_at": "2026-10-01T00:00:00Z",
    }
    defaults = {"interrupt": False, "milestone": None, "focus": _NO_FOCUS, "author_request": False}
    return assign_tier(issue, **{**defaults, **facts}).tier


def _issue(number: int = 1, tier: Tier = Tier.OTHER, **fields: Any) -> TieredIssue:
    defaults = {
        "title": f"Issue {number}",
        "labels": [],
        "created_at": _THRESHOLD,
        "milestone": None,
        "interrupt": False,
    }
    return TieredIssue(number=number, tier=tier, **{**defaults, **fields})


def _numbers(issues: list[TieredIssue]) -> list[int]:
    return [entry["number"] for entry in rank(issues)]


def test_each_tier_yields_to_the_ones_above_it() -> None:
    everything = {
        "labels": ("security",),
        "interrupt": True,
        "focus": Focus(whole_repo=False, milestone_ids=frozenset({1})),
        "author_request": True,
        "milestone": _milestone(),
    }

    assert _tier(**everything) == Tier.INTERRUPT
    assert _tier(**{**everything, "interrupt": False}) == Tier.SECURITY
    below_security = {**everything, "interrupt": False, "labels": ()}
    assert _tier(**below_security) == Tier.FOCUS
    assert _tier(**{**below_security, "focus": _NO_FOCUS}) == Tier.AUTHOR_REQUEST
    assert _tier(milestone=_milestone()) == Tier.MILESTONE
    assert _tier() == Tier.OTHER


def test_a_focus_on_the_repo_covers_issues_outside_any_milestone() -> None:
    assert _tier(focus=Focus(whole_repo=True, milestone_ids=frozenset())) == Tier.FOCUS


def test_a_focus_on_another_milestone_changes_nothing() -> None:
    focus = Focus(whole_repo=False, milestone_ids=frozenset({2}))

    assert _tier(focus=focus, milestone=_milestone(1)) == Tier.MILESTONE


def test_only_a_started_milestone_not_dropped_lifts_its_issues() -> None:
    planned = _milestone(started_at=None)
    dropped = _milestone(dropped_at=_NOW)

    assert _tier(milestone=planned) == Tier.OTHER
    assert _tier(milestone=dropped) == Tier.OTHER
    assert [is_started(m) for m in (_milestone(), planned, dropped)] == [True, False, False]


def test_focus_records_combine_repo_and_milestones() -> None:
    assert focus_of([]) == _NO_FOCUS
    assert focus_of([{"milestone_id": 3}, {"milestone_id": None}]) == Focus(True, frozenset({3}))


def test_only_spec_changes_that_can_decide_a_tier_are_candidates() -> None:
    issues = [
        {"number": 1, "labels": []},
        {"number": 2, "labels": ["security"]},
        {"number": 3, "labels": []},
    ]
    spec_changes = {1: 10, 2: 20, 3: None}

    assert author_request_candidates(issues, spec_changes, _NO_FOCUS) == {10}
    assert author_request_candidates(issues, spec_changes, Focus(True, frozenset())) == set()


@pytest.mark.parametrize(
    ("labels", "merged_at", "recent"),
    [
        (["author-request"], "2026-09-20T12:00:01Z", True),
        (["author-request"], "2026-09-20T12:00:00Z", False),
        (["author-request"], None, False),
        (["spec-change"], "2026-10-03T00:00:00Z", False),
    ],
)
def test_an_author_request_is_recent_for_two_sprints_after_it_merges(
    labels: list[str], merged_at: str | None, recent: bool
) -> None:
    assert is_recent_author_request({"labels": labels, "merged_at": merged_at}, _NOW) is recent


def test_an_issue_is_unblocked_since_its_last_blocker_closed() -> None:
    first = {"state": "closed", "closed_at": "2026-09-16T00:00:00Z"}
    last = {"state": "closed", "closed_at": "2026-09-18T00:00:00Z"}
    still_open = {"state": "open", "closed_at": None}

    assert unblocked_since([], _THRESHOLD) == _THRESHOLD
    assert unblocked_since([last, first], _THRESHOLD) == datetime(2026, 9, 18, tzinfo=UTC)
    assert unblocked_since([first], _NOW) == _NOW
    assert unblocked_since([first, still_open], _THRESHOLD) is None


def test_the_ageing_threshold_is_two_whole_sprints_before_this_one() -> None:
    assert ageing_threshold(_RESET, _NOW) == _THRESHOLD


def test_waiting_work_moves_up_exactly_one_tier() -> None:
    waiting = [
        _issue(1, Tier.FOCUS),
        _issue(2, Tier.AUTHOR_REQUEST),
        _issue(3, Tier.MILESTONE, milestone=_milestone()),
        _issue(4, Tier.OTHER),
    ]

    aged = apply_ageing(waiting, {1: [], 2: [], 3: [], 4: []}, _THRESHOLD)

    assert [(issue.tier, issue.aged) for issue in aged] == [
        (Tier.SECURITY, True),
        (Tier.FOCUS, True),
        (Tier.AUTHOR_REQUEST, True),
        (Tier.MILESTONE, True),
    ]


@pytest.mark.parametrize(
    "issue",
    [
        _issue(tier=Tier.INTERRUPT),
        _issue(tier=Tier.SECURITY),
        _issue(labels=["archon:in-progress"]),
        _issue(labels=["needs-author"]),
        _issue(created_at=_THRESHOLD + timedelta(seconds=1)),
    ],
    ids=["interrupt", "security", "in-progress", "needs-author", "too-recent"],
)
def test_work_that_cannot_age_keeps_its_tier_without_its_blockers(issue: TieredIssue) -> None:
    assert ageing_candidates([issue], _THRESHOLD) == []
    assert apply_ageing([issue], {}, _THRESHOLD) == [issue]


@pytest.mark.parametrize(
    "blocker",
    [
        {"state": "open", "closed_at": None},
        {"state": "closed", "closed_at": "2026-09-16T00:00:00Z"},
    ],
    ids=["still-blocked", "unblocked-too-recently"],
)
def test_time_spent_blocked_does_not_count_as_waiting(blocker: dict[str, Any]) -> None:
    issue = _issue()

    assert ageing_candidates([issue], _THRESHOLD) == [1]
    assert apply_ageing([issue], {1: [blocker]}, _THRESHOLD) == [issue]


def test_nothing_ages_with_no_fuel_reported() -> None:
    ancient = _issue(created_at=datetime(2020, 1, 1, tzinfo=UTC))
    threshold = ageing_threshold(None, _NOW)

    assert ageing_candidates([ancient], threshold) == []
    assert apply_ageing([ancient], {}, threshold) == [ancient]


def test_higher_tiers_come_first_then_older_issues_then_lower_numbers() -> None:
    older = _THRESHOLD - timedelta(days=1)
    ranked = rank(
        [
            _issue(1, created_at=older),
            _issue(4, Tier.SECURITY),
            _issue(3, Tier.SECURITY),
            _issue(5, Tier.SECURITY, created_at=older),
        ]
    )

    assert [(e["number"], e["position"], e["tier"]) for e in ranked] == [
        (5, 0, "security"),
        (3, 1, "security"),
        (4, 2, "security"),
        (1, 3, "other"),
    ]


def test_the_milestone_with_fewest_open_issues_comes_first() -> None:
    older = _THRESHOLD - timedelta(days=1)
    far, near = _milestone(1), _milestone(2)

    assert _numbers(
        [
            _issue(1, Tier.MILESTONE, milestone=far, created_at=older),
            _issue(2, Tier.MILESTONE, milestone=far, created_at=older),
            _issue(3, Tier.MILESTONE, milestone=near),
        ]
    ) == [3, 1, 2]


def test_a_milestones_issues_in_higher_tiers_count_as_open_in_it() -> None:
    split, whole = _milestone(1), _milestone(2, started_at=_RESET - timedelta(days=1))

    assert _numbers(
        [
            _issue(1, Tier.SECURITY, milestone=whole),
            _issue(2, Tier.MILESTONE, milestone=whole),
            _issue(3, Tier.MILESTONE, milestone=split),
        ]
    ) == [1, 3, 2]


def test_equally_near_milestones_go_by_start_then_id() -> None:
    first_started = _milestone(3, started_at=_RESET - timedelta(days=1))

    assert _numbers(
        [
            _issue(1, Tier.MILESTONE, milestone=_milestone(2)),
            _issue(2, Tier.MILESTONE, milestone=_milestone(1)),
            _issue(3, Tier.MILESTONE, milestone=first_started),
        ]
    ) == [3, 2, 1]


def test_work_aged_into_the_milestone_tier_comes_after_milestone_work() -> None:
    aged = _issue(
        1,
        Tier.MILESTONE,
        milestone=_milestone(2, started_at=None),
        aged=True,
        created_at=_THRESHOLD - timedelta(days=9),
    )

    assert _numbers([aged, _issue(2, Tier.MILESTONE, milestone=_milestone())]) == [2, 1]

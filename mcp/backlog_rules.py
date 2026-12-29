"""The rules that order the backlog: tiers, ageing and tie-breaks, on plain data.

Tiers, highest first: interrupt; security (labelled ``security``); the author's focus, on
the repo or on the milestone holding the issue's spec change; work on a spec change the
author asked for (labelled ``author-request``), for two sprints after it merges; work on an
active milestone, the one with fewest open issues first; everything else. Older issues come
first within a tier. An issue that has waited, unblocked and not in progress, for two whole
sprints moves up one tier — interrupt and security work never age.

Reads nothing itself: the caller fetches the issues, records and blockers.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import IntEnum
from typing import Any, NamedTuple

SECURITY_LABEL = "security"
IN_PROGRESS_LABEL = "archon:in-progress"
NEEDS_AUTHOR_LABEL = "needs-author"
AUTHOR_REQUEST_LABEL = "author-request"

SPRINT = timedelta(days=7)
_SPRINTS_TO_AGE = 2
# Work on a spec change the author asked for keeps its tier this long after the merge.
_AUTHOR_REQUEST_SPRINTS = 2

# Sorts after every active milestone, so issues outside the milestone tier, or aged
# into it, fall back to age alone.
_NO_MILESTONE = (math.inf, math.inf, math.inf)


class Tier(IntEnum):
    """The backlog's tiers, highest first; the lowercase name is the one callers see."""

    INTERRUPT = 0
    SECURITY = 1
    FOCUS = 2
    AUTHOR_REQUEST = 3
    MILESTONE = 4
    OTHER = 5


class Focus(NamedTuple):
    """What the author focuses on in one repository: all of it, or some milestones."""

    whole_repo: bool
    milestone_ids: frozenset[int]


@dataclass(frozen=True)
class TieredIssue:
    """An open issue with its tier, before it has a position."""

    number: int
    title: str
    labels: list[str]
    created_at: datetime
    milestone: dict[str, Any] | None
    tier: Tier
    interrupt: bool
    aged: bool = False


def sprint_start(resets_at: datetime, now: datetime) -> datetime:
    """Return when the sprint holding *now* started: sprints start at each weekly reset.

    *resets_at* is any one reset, past or future.
    """
    return resets_at + ((now - resets_at) // SPRINT) * SPRINT


def is_started(milestone: dict[str, Any]) -> bool:
    return milestone["started_at"] is not None and milestone["dropped_at"] is None


def has_open_blocker(blockers: list[dict[str, Any]]) -> bool:
    return any(blocker["state"] != "closed" for blocker in blockers)


def unblocked_since(blockers: list[dict[str, Any]], since: datetime) -> datetime | None:
    """Return when the issue *blockers* block last became unblocked, no earlier than *since*.

    ``None`` when a blocker is still open.
    """
    if has_open_blocker(blockers):
        return None
    closed = [
        datetime.fromisoformat(b["closed_at"]) for b in blockers if b["closed_at"] is not None
    ]
    return max([since, *closed])


def is_recent_author_request(pull: dict[str, Any], now: datetime) -> bool:
    """Whether *pull* is a spec change the author asked for, merged in the last two sprints."""
    if not pull["merged_at"] or AUTHOR_REQUEST_LABEL not in pull["labels"]:
        return False
    merged_at = datetime.fromisoformat(pull["merged_at"])
    return now - merged_at < _AUTHOR_REQUEST_SPRINTS * SPRINT


def focus_of(focuses: list[dict[str, Any]]) -> Focus:
    """Combine one repository's focus records; one naming no milestone is on all of it."""
    ids = [focus["milestone_id"] for focus in focuses]
    return Focus(None in ids, frozenset(id for id in ids if id is not None))


def author_request_candidates(
    issues: list[dict[str, Any]], spec_changes: dict[int, int | None], focus: Focus
) -> set[int]:
    """Return the spec changes whose pull request can decide an issue's tier.

    *spec_changes* holds the spec change each issue number implements, if any. Only work
    that could land in a tier below focus needs its spec change read.
    """
    if focus.whole_repo:
        return set()
    return {
        spec_change
        for issue in issues
        if (spec_change := spec_changes[issue["number"]]) is not None
        and SECURITY_LABEL not in issue["labels"]
    }


def assign_tier(
    issue: dict[str, Any],
    *,
    interrupt: bool,
    milestone: dict[str, Any] | None,
    focus: Focus,
    author_request: bool,
) -> TieredIssue:
    """Place *issue* in the highest tier it qualifies for.

    *milestone* is the one holding its spec change, and *author_request* whether that spec
    change is a recent request of the author's.
    """
    if interrupt:
        tier = Tier.INTERRUPT
    elif SECURITY_LABEL in issue["labels"]:
        tier = Tier.SECURITY
    elif focus.whole_repo or (milestone is not None and milestone["id"] in focus.milestone_ids):
        tier = Tier.FOCUS
    elif author_request:
        tier = Tier.AUTHOR_REQUEST
    elif milestone is not None and is_started(milestone):
        tier = Tier.MILESTONE
    else:
        tier = Tier.OTHER
    return TieredIssue(
        number=issue["number"],
        title=issue["title"],
        labels=issue["labels"],
        created_at=datetime.fromisoformat(issue["created_at"]),
        milestone=milestone,
        tier=tier,
        interrupt=interrupt,
    )


def ageing_threshold(resets_at: datetime | None, now: datetime) -> datetime:
    """Return the time an issue must have waited since to age, two whole sprints ago.

    With no fuel reported there is no reset to count sprints from, so nothing ages.
    """
    if resets_at is None:
        return datetime.min.replace(tzinfo=UTC)
    return sprint_start(resets_at, now) - _SPRINTS_TO_AGE * SPRINT


def ageing_candidates(issues: Iterable[TieredIssue], threshold: datetime) -> list[int]:
    """Return the numbers of the issues that age unless blocked since *threshold*."""
    return [
        issue.number
        for issue in issues
        if issue.tier > Tier.SECURITY
        and IN_PROGRESS_LABEL not in issue.labels
        and NEEDS_AUTHOR_LABEL not in issue.labels
        and issue.created_at <= threshold
    ]


def apply_ageing(
    issues: list[TieredIssue], blockers: dict[int, list[dict[str, Any]]], threshold: datetime
) -> list[TieredIssue]:
    """Move each issue that has waited unblocked since *threshold* up one tier.

    *blockers* must hold every one of the :func:`ageing_candidates`.
    """
    candidates = set(ageing_candidates(issues, threshold))

    def aged(issue: TieredIssue) -> TieredIssue:
        if issue.number not in candidates:
            return issue
        since = unblocked_since(blockers[issue.number], issue.created_at)
        if since is None or since > threshold:
            return issue
        return replace(issue, tier=Tier(issue.tier - 1), aged=True)

    return [aged(issue) for issue in issues]


def rank(issues: list[TieredIssue]) -> list[dict[str, Any]]:
    """Return *issues* in backlog order, each with its ``position`` in it.

    Each entry's ``sort_key`` compares with those of other repositories' entries.
    """
    open_in_milestone = Counter(issue.milestone["id"] for issue in issues if issue.milestone)

    def sort_key(issue: TieredIssue) -> tuple[Any, ...]:
        milestone_key = _NO_MILESTONE
        if issue.tier == Tier.MILESTONE and not issue.aged and issue.milestone is not None:
            milestone_key = (
                float(open_in_milestone[issue.milestone["id"]]),
                issue.milestone["started_at"].timestamp(),
                float(issue.milestone["id"]),
            )
        return (issue.tier, milestone_key, issue.created_at, issue.number)

    return [
        {
            "number": issue.number,
            "title": issue.title,
            "labels": issue.labels,
            "created_at": issue.created_at,
            "tier": issue.tier.name.lower(),
            "aged": issue.aged,
            "interrupt": issue.interrupt,
            "sort_key": sort_key(issue),
            "position": position,
        }
        for position, issue in enumerate(sorted(issues, key=sort_key))
    ]

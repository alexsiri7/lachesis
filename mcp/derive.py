"""Requirement status read off the GitHub issues a requirement links to.

The ``status`` field in a requirement file is hand-maintained, so it drifts from
what actually happened to the work.  These helpers compute a second status from
the issues and their pull requests, so a listing can report both and say when
they disagree.  A spec change records no status, so for one the derived status
is the only one there is.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from typing import Literal, TypedDict

import frontmatter

import proved
from backlog_rules import IN_PROGRESS_LABEL
from status import INACTIVE_STATUSES, canonical_status

DerivedStatus = Literal["idea", "in-progress", "done"]
DerivationSource = Literal["issues", "unlinked", "unavailable"]
UnlinkedKind = Literal["awaiting_pr", "never_linked"]
ActivityFailure = Literal["rate_limited", "inaccessible", "transient"]
UnavailableCause = Literal["rate_limited", "inaccessible", "transient", "issue_missing"]
SpecChangeState = Literal["open", "merged", "closed"]

PROGRESS_RANK: dict[str, int] = {
    "draft": 0,
    "idea": 1,
    "planned": 1,
    "in-progress": 2,
    "done": 3,
}

FAILING_CONCLUSIONS: frozenset[str] = frozenset(
    {"FAILURE", "TIMED_OUT", "STARTUP_FAILURE", "ERROR"}
)

_ISSUES_SECTION = re.compile(r"^## Issues\b[^\n]*\n(?:(?!^## )[^\n]*\n?)*", re.MULTILINE)
_ISSUE_BULLET = re.compile(r"^\s*[-*]\s*#(\d+)\b")

TRUSTED_ASSOCIATIONS: frozenset[str] = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_PULL_MENTION = re.compile(r"(?<![\w/])#(\d+)\b")


class CommentFacts(TypedDict):
    """One issue comment reduced to its author's repository relationship and body."""

    author_association: str | None
    body: str


class CheckFacts(TypedDict):
    """One check context on a pull request's head commit."""

    conclusion: str | None
    at: str | None


class PullFacts(TypedDict):
    """A pull request that declares it closes one of the requirement's issues."""

    number: int
    state: str
    merged: bool
    updated_at: str | None
    merged_at: str | None
    merge_commit: str | None
    is_draft: bool
    checks: list[CheckFacts]


class BlockerFacts(TypedDict):
    """An open issue a linked issue declares itself blocked by, possibly elsewhere."""

    repo: str
    number: int
    last_activity: str | None


class IssueFacts(TypedDict):
    """The observable state of one linked issue."""

    number: int
    state: str
    updated_at: str | None
    closed_at: str | None
    labels: list[str]
    closed_by_commit: bool
    blocked_by: list[BlockerFacts]
    pulls: list[PullFacts]


class Signals(TypedDict):
    """States that look like progress but are not, each reported on its own."""

    closed_without_merge: bool
    closed_but_recorded_in_progress: bool
    checks_failing_since: str | None
    unlinked: UnlinkedKind | None


class Derived(TypedDict):
    """The derived view reported alongside a requirement's recorded status."""

    status: DerivedStatus | None
    source: DerivationSource
    unavailable_cause: UnavailableCause | None
    diverged: bool
    last_activity: str | None
    landed_at: str | None
    landed_commit: str | None
    linked_issues: list[int]
    blocked_by: list[BlockerFacts]
    signals: Signals


def linked_issue_numbers(post: frontmatter.Post) -> list[int]:
    """Return the issue numbers a requirement links to, in document order.

    The ``## Issues`` bullets are the source: ``link_issues`` writes every issue
    there while frontmatter keeps only the first, so ``github_issue`` is unioned
    in rather than trusted alone.  Only a number opening a bullet counts, which
    leaves cross-repo references and prose mentions out.
    """
    numbers: list[int] = []
    section = _ISSUES_SECTION.search(post.content)
    if section:
        for line in section.group(0).splitlines():
            match = _ISSUE_BULLET.match(line)
            if match and int(match.group(1)) not in numbers:
                numbers.append(int(match.group(1)))
    recorded = post.get("github_issue")
    if isinstance(recorded, int) and recorded not in numbers:
        numbers.append(recorded)
    return numbers


def landed(issue: IssueFacts) -> bool:
    """True when the issue was closed by code that merged.

    A squash merge closes its issue through the squash commit, which leaves
    ``closedByPullRequestsReferences`` empty — the closing commit is then the
    only evidence the work landed.
    """
    return issue["closed_by_commit"] or any(pull["merged"] for pull in issue["pulls"])


def is_trusted_association(author_association: str | None) -> bool:
    """Whether *author_association* carries write access to the repository.

    Only people with write access are trusted to name a pull request in a
    comment: they could close the issue or mark its requirement done by hand
    anyway, whereas anyone can comment.
    """
    return author_association in TRUSTED_ASSOCIATIONS


def named_pulls(issue_number: int, comments: Sequence[CommentFacts]) -> list[int]:
    """Return the numbers an issue's trusted comments name, other than *issue_number*."""
    named = {
        int(match)
        for comment in comments
        if is_trusted_association(comment["author_association"])
        for match in _PULL_MENTION.findall(comment["body"])
    }
    named.discard(issue_number)
    return sorted(named)


def issues_needing_evidence(facts: Mapping[int, IssueFacts]) -> list[int]:
    """Return closed issues in *facts* with no linked merged pull request or closing commit."""
    return [
        number
        for number, issue in facts.items()
        if issue["state"] == "CLOSED" and not landed(issue)
    ]


def issue_from_pull(pull: PullFacts) -> IssueFacts:
    """Stand *pull* in for an issue: a requirement that recorded a pull request's
    number in place of an issue's is tracking that pull request.
    """
    return {
        "number": pull["number"],
        "state": "OPEN" if pull["state"] == "OPEN" else "CLOSED",
        "updated_at": pull["updated_at"],
        "labels": [],
        "closed_by_commit": False,
        "closed_at": pull["merged_at"],
        "blocked_by": [],
        "pulls": [pull],
    }


def evidence_pull_numbers(
    absent: Sequence[int], named: Mapping[int, Sequence[int]], facts: Mapping[int, IssueFacts]
) -> list[int]:
    """Return the pull request numbers to look up beyond what *facts* already hold."""
    mentioned = {number for mentions in named.values() for number in mentions}
    return sorted((set(absent) | mentioned) - set(facts))


def combine_landing_evidence(
    facts: Mapping[int, IssueFacts],
    *,
    absent: Sequence[int],
    comments: Mapping[int, Sequence[CommentFacts]],
    pulls: Mapping[int, PullFacts],
    unread_pulls: AbstractSet[int] = frozenset(),
) -> dict[int, IssueFacts]:
    """Combine initial issue *facts* with read *comments* and *pulls*.

    Pull requests standing in for *absent* numbers are added as issue facts,
    merged pull requests named in trusted comments are attached to their closed
    issues, and unlanded closed issues whose comments or named pull requests
    went unread are withdrawn so they do not read as closed without a merge.
    """
    unlanded = issues_needing_evidence(facts)
    named = {
        number: mentions
        for number, issue_comments in comments.items()
        if (mentions := named_pulls(number, issue_comments))
    }
    resolved: dict[int, IssueFacts] = {
        number: {**issue, "pulls": list(issue["pulls"])} for number, issue in facts.items()
    }
    for number in absent:
        if number in pulls:
            resolved[number] = issue_from_pull(pulls[number])
    for number, mentions in named.items():
        if number not in resolved:
            continue
        linked = {pull["number"] for pull in resolved[number]["pulls"]}
        resolved[number]["pulls"].extend(
            pulls[m] for m in mentions if m in pulls and pulls[m]["merged"] and m not in linked
        )
    unsettled = [n for n in unlanded if n not in comments] + [
        n
        for n, mentions in named.items()
        if n in resolved and not landed(resolved[n]) and unread_pulls.intersection(mentions)
    ]
    for number in unsettled:
        resolved.pop(number, None)
    return resolved


def _last_activity(issues: list[IssueFacts]) -> str | None:
    stamps = [
        stamp
        for issue in issues
        for stamp in (issue["updated_at"], *(pull["updated_at"] for pull in issue["pulls"]))
        if stamp
    ]
    return max(stamps) if stamps else None


def _issue_landed_at(issue: IssueFacts) -> str | None:
    """When this issue's work landed, preferring the merge over the close.

    A squash merge closes its issue through the squash commit, so an issue can
    carry both a merged pull request and a commit closer.  The merge is the
    moment the work landed; the close time only stands in when no merged pull
    request offers a timestamp.
    """
    merges = [pull["merged_at"] for pull in issue["pulls"] if pull["merged"] and pull["merged_at"]]
    if merges:
        return max(merges)
    return issue["closed_at"] if issue["closed_by_commit"] else None


def _landed_at(issues: list[IssueFacts]) -> str | None:
    """When the last of the requirement's issues landed."""
    stamps = [stamp for issue in issues if (stamp := _issue_landed_at(issue))]
    return max(stamps) if stamps else None


def _landed_commit(issues: list[IssueFacts]) -> str | None:
    """The commit of the last pull request to merge, across every linked issue.

    Taken across the issues directly rather than off whichever landing supplied
    ``landed_at``, which can be a squash-close naming no pull request.  It is
    ``None`` only when no linked pull request merged at all, and deployment
    questions then have nothing to ask about.
    """
    merges = [
        (pull["merged_at"], pull["merge_commit"])
        for issue in issues
        for pull in issue["pulls"]
        if pull["merged"] and pull["merged_at"] is not None
    ]
    return max(merges, key=lambda merge: merge[0])[1] if merges else None


def _blocking_issues(issues: list[IssueFacts]) -> list[BlockerFacts]:
    """Return the open blockers of the requirement's still-open issues.

    A closed issue explains nothing about why the requirement is quiet, so its
    blockers are left out.  The same blocker reached through two linked issues
    is reported once.
    """
    unique: dict[tuple[str, int], BlockerFacts] = {}
    for issue in issues:
        if issue["state"] == "CLOSED":
            continue
        for blocker in issue["blocked_by"]:
            unique.setdefault((blocker["repo"], blocker["number"]), blocker)
    return [unique[key] for key in sorted(unique)]


def _checks_failing_since(issues: list[IssueFacts]) -> str | None:
    """Return the earliest failing check across the open, non-draft pull requests.

    Keyed off the check rather than the pull request: a pull request's own
    timestamp moves on every comment or push, which would report a fresh time
    for checks that have been broken for a week.
    """
    stamps = [
        check["at"]
        for issue in issues
        for pull in issue["pulls"]
        if pull["state"] == "OPEN" and not pull["is_draft"]
        for check in pull["checks"]
        if check["at"] and check["conclusion"] in FAILING_CONCLUSIONS
    ]
    return min(stamps) if stamps else None


def _rule_word(issue: IssueFacts | None, failure: ActivityFailure | None) -> str:
    """How the proved rule is told of one linked issue."""
    if issue is None:
        return proved.GONE if failure is None else proved.UNREAD
    return proved.found(
        closed=issue["state"] == "CLOSED",
        by_commit=issue["closed_by_commit"],
        merged=any(pull["merged"] for pull in issue["pulls"]),
    )


def _empty_signals() -> Signals:
    return {
        "closed_without_merge": False,
        "closed_but_recorded_in_progress": False,
        "checks_failing_since": None,
        "unlinked": None,
    }


def derive(
    recorded_status: str | None,
    numbers: list[int],
    facts: dict[int, IssueFacts],
    *,
    on_pr_branch: bool,
    failure: ActivityFailure | None = None,
) -> Derived:
    """Derive a requirement's status from *facts* about the issues in *numbers*.

    *facts* holds every issue that was read and is routinely partial: *failure*
    names what went wrong reading the rest, and a requirement whose own issues
    came back derives normally regardless of it.  One with an issue the *failure*
    may have left unread is unreadable as a whole: the unread issue could be the
    one still open, and calling the rest done would announce a landing that has
    not happened.  Issues absent from *facts* without a *failure* have been
    deleted or transferred, so they are passed over while any other remains, and
    a requirement whose issues are all missing reports as unreadable rather than
    as untouched work.  ``unavailable_cause`` says which of the two happened.

    Only ``idea``, ``in-progress`` and ``done`` are ever derived.  ``draft`` and
    ``planned`` are author bookkeeping with no work-side signature, and
    ``cancelled`` / ``superseded`` are author intent that an observation must
    never contradict — those are reported as diverging from nothing.  A
    *recorded_status* of ``None`` is work that records no status, which diverges
    from nothing either.
    """
    signals = _empty_signals()
    if not numbers:
        signals["unlinked"] = "awaiting_pr" if on_pr_branch else "never_linked"
        return {
            "status": None,
            "source": "unlinked",
            "unavailable_cause": None,
            "diverged": False,
            "last_activity": None,
            "landed_at": None,
            "landed_commit": None,
            "linked_issues": [],
            "blocked_by": [],
            "signals": signals,
        }

    issues = [facts[number] for number in numbers if number in facts]
    if not issues or (failure is not None and len(issues) < len(numbers)):
        return {
            "status": None,
            "source": "unavailable",
            "unavailable_cause": failure or "issue_missing",
            "diverged": False,
            "last_activity": None,
            "landed_at": None,
            "landed_commit": None,
            "linked_issues": numbers,
            "blocked_by": [],
            "signals": signals,
        }

    recorded = None if recorded_status is None else canonical_status(recorded_status)
    closed = [issue for issue in issues if issue["state"] == "CLOSED"]
    all_closed = len(closed) == len(issues)
    signals["closed_but_recorded_in_progress"] = all_closed and recorded == "in-progress"
    status: DerivedStatus
    if proved.is_done(_rule_word(facts.get(number), failure) for number in numbers):
        status = "done"
    elif all_closed:
        status = "in-progress"
        signals["closed_without_merge"] = True
    elif (
        closed
        or any(issue["pulls"] for issue in issues)
        or any(IN_PROGRESS_LABEL in issue["labels"] for issue in issues)
    ):
        status = "in-progress"
    else:
        status = "idea"
    signals["checks_failing_since"] = _checks_failing_since(issues)
    is_done = status == "done"

    return {
        "status": status,
        "source": "issues",
        "unavailable_cause": None,
        "diverged": (
            recorded not in INACTIVE_STATUSES
            and recorded in PROGRESS_RANK
            and PROGRESS_RANK[recorded] != PROGRESS_RANK[status]
        ),
        "last_activity": _last_activity(issues),
        "landed_at": _landed_at(issues) if is_done else None,
        "landed_commit": _landed_commit(issues) if is_done else None,
        "linked_issues": numbers,
        "blocked_by": _blocking_issues(issues),
        "signals": signals,
    }


def derive_spec_change(
    state: SpecChangeState,
    updated_at: str | None,
    numbers: list[int],
    facts: dict[int, IssueFacts],
    *,
    failure: ActivityFailure | None = None,
) -> Derived:
    """Derive a spec change's status from the issues in *numbers*, those naming it.

    A spec change records no status of its own, so it never diverges.  Its pull
    request is part of the work: while open it is what the change awaits, and its
    own movement counts towards ``last_activity``.  It is done only once that pull
    request has merged, and only when every issue naming it was read: a *failure*
    that left any of them unread makes the whole change unreadable.  Whether its
    scenarios pass is read separately, and holds it in progress until they do.
    """
    derived = derive(None, numbers, facts, on_pr_branch=state == "open", failure=failure)
    if derived["status"] == "done" and state != "merged":
        hold_in_progress(derived)
    stamps = [stamp for stamp in (derived["last_activity"], updated_at) if stamp]
    derived["last_activity"] = max(stamps) if stamps else None
    return derived


def hold_in_progress(derived: Derived) -> None:
    """Report built work that is not finished yet, such as a spec change whose scenarios fail."""
    derived["status"] = "in-progress"
    derived["landed_at"] = None
    derived["landed_commit"] = None


def mark_unreadable(derived: Derived, cause: UnavailableCause) -> None:
    """Report work whose status could not be read, such as a spec change GitHub would not diff."""
    derived["status"] = None
    derived["source"] = "unavailable"
    derived["unavailable_cause"] = cause
    derived["landed_at"] = None
    derived["landed_commit"] = None


def spec_change_dropped(
    state: SpecChangeState, numbers: list[int], facts: dict[int, IssueFacts]
) -> str | None:
    """Say why a spec change was dropped, or ``None`` when it was not.

    Every issue has to have been read before all of them can be called abandoned.
    """
    if state == "closed":
        return "its pull request closed without merging"
    issues = [facts[number] for number in numbers if number in facts]
    if (
        issues
        and len(issues) == len(numbers)
        and all(issue["state"] == "CLOSED" and not landed(issue) for issue in issues)
    ):
        return "every issue naming it closed without a merged pull request"
    return None

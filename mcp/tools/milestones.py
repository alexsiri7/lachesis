"""Lachesis MCP tool implementations — milestones, whose state is read from the work."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

import httpx

import db
import github
import notify
from derive import landed
from spec_reference import SpecReference

from .audits import _merged_since
from .estimates import estimate_milestone_review
from .repos import _require_user_id, normalize_repo
from .requirements import _resolve_repo
from .specs import (
    SpecProgress,
    _not_using_specs,
    read_spec_progress,
    spec_change_requirements,
    spec_change_status,
    uses_specs,
)

logger = logging.getLogger(__name__)

Entries = dict[int, dict[str, Any]]


class Derivation(NamedTuple):
    """A started milestone's state as read from its spec changes and production.

    An inconclusive derivation is one where a spec change could not be read, so
    its state says only that the milestone is not finished.
    """

    state: db.MilestoneState
    conclusive: bool
    last_merge: str | None
    deployment: github.DeploymentVerdict | None


def _is_started(milestone: dict[str, Any]) -> bool:
    return milestone["started_at"] is not None and milestone["dropped_at"] is None


def _closed_out(entry: dict[str, Any]) -> bool:
    """Whether the spec change merged and every issue naming it is closed."""
    derived = entry["derived"]
    return (
        entry["state"] == "merged"
        and derived["source"] == "issues"
        and (derived["status"] == "done" or derived["signals"]["closed_without_merge"])
    )


def _last_merge(entries: list[dict[str, Any]]) -> str | None:
    """The commit of the latest landing among *entries*, all of which landed."""
    latest = max(entries, key=lambda entry: entry["derived"]["landed_at"] or "")
    return latest["derived"]["landed_commit"]


def _partition_readable(
    spec_changes: list[int], entries: Entries
) -> tuple[list[dict[str, Any]], list[int]]:
    """Split *spec_changes* into the entries that were read and the numbers that were not."""
    read: list[dict[str, Any]] = []
    unreadable: list[int] = []
    for number in spec_changes:
        entry = entries.get(number)
        if entry is None or spec_change_status(entry) == "unreadable":
            unreadable.append(number)
        else:
            read.append(entry)
    return read, unreadable


async def derive_milestone_state(
    repo: str, spec_changes: list[int], entries: Entries
) -> Derivation:
    """Derive a started milestone's state from its *spec_changes*' *entries*.

    It is done only once every spec change merged, every issue naming one closed
    by merged code, and production includes the last of those merges; a spec
    change no issue names is unfinished work, not vacuously done.
    """
    read, unreadable = _partition_readable(spec_changes, entries)
    if unreadable:
        return Derivation("active", False, None, None)
    if not read or not all(_closed_out(entry) for entry in read):
        return Derivation("active", True, None, None)
    if not all(entry["derived"]["status"] == "done" for entry in read):
        return Derivation("verifying", True, None, None)
    commit = _last_merge(read)
    if commit is None:
        return Derivation("verifying", True, None, None)
    deployment = await github.get_production_deployment(repo, commit)
    state: db.MilestoneState = (
        "done" if deployment is not None and deployment["state"] == "success" else "verifying"
    )
    return Derivation(state, True, commit, deployment)


def _work(spec_changes: list[int], entries: Entries) -> list[dict[str, Any]]:
    work = []
    for number in spec_changes:
        entry = entries.get(number)
        work.append(
            {
                "spec_change": number,
                "title": entry["title"] if entry else None,
                "url": entry["url"] if entry else None,
                "status": spec_change_status(entry) if entry else "missing",
            }
        )
    return work


def _delivered(view: dict[str, Any]) -> str:
    """Summarise what done milestone *view* delivered, for its report note."""
    lines = [f"Done and available: {view['title']}.", f"Goal: {view['goal']}", ""]
    lines.extend(f"- #{w['spec_change']} {w['title']} ({w['url']})" for w in view["work"])
    deployment = view["deployment"] or {}
    lines.extend(["", f"Last merge {view['last_merge']}, live at {deployment.get('url')}."])
    return "\n".join(lines)


async def _report_done(user_id: str, repo: str, view: dict[str, Any]) -> None:
    """Report done milestone *view* with a note and a push notification, once ever.

    The claim is taken first and gates both, so a report that fails after it is
    dropped rather than repeated. Never raises.
    """
    try:
        if not db.claim_notification(user_id, repo, f"milestone:{view['id']}"):
            return
        db.record_note(
            user_id, repo, "lachesis", "report", _delivered(view), milestone=str(view["id"])
        )
        deployment = view["deployment"] or {}
        await notify.send(
            user_id,
            title=f"Milestone done: {view['title']} ({repo})",
            body=f"{view['goal']}\n\nDone and available: every spec change in it is live.",
            click=deployment.get("url") or f"https://github.com/{repo}",
            tags=["tada"],
        )
    except Exception:
        logger.warning(
            "could not report milestone %s in %s as done", view["id"], repo, exc_info=True
        )


async def _view(
    user_id: str, repo: str, milestone: dict[str, Any], entries: Entries
) -> dict[str, Any]:
    """Return *milestone* as read, deriving its state when it has started.

    A conclusive derivation that changed the state records it as an event; a
    failure to record never fails the read, and the next read tries again. The
    first read that finds it done also reports it, and a failure to report never
    fails the read either.
    """
    view: dict[str, Any] = {
        "id": milestone["id"],
        "repo": repo,
        "title": milestone["title"],
        "goal": milestone["goal"],
        "state": "dropped" if milestone["dropped_at"] is not None else "planned",
        "created_at": milestone["created_at"],
        "started_at": milestone["started_at"],
        "dropped_at": milestone["dropped_at"],
        "spec_changes": list(milestone["spec_changes"]),
    }
    if not _is_started(milestone):
        return view
    derivation = await derive_milestone_state(repo, view["spec_changes"], entries)
    view.update(
        state=derivation.state,
        work=_work(view["spec_changes"], entries),
        last_merge=derivation.last_merge,
        deployment=derivation.deployment,
    )
    if derivation.conclusive:
        try:
            db.record_milestone_state(user_id, repo, milestone["id"], derivation.state)
        except Exception:
            logger.warning(
                "could not record the state of milestone %s in %s",
                milestone["id"],
                repo,
                exc_info=True,
            )
    if derivation.state == "done":
        await _report_done(user_id, repo, view)
    return view


def _entries_of(progress: SpecProgress) -> Entries:
    return {c.entry["spec_change"]: c.entry for c in progress.landing_candidates}


async def _entries(repo: str) -> Entries:
    return _entries_of(await read_spec_progress(repo))


def _require_milestone(user_id: str, repo: str, milestone: int) -> dict[str, Any]:
    row = db.get_milestone(user_id, repo, milestone)
    if row is None:
        raise ValueError(f"Milestone {milestone} not found in {repo}")
    return row


def _require_started(milestone: dict[str, Any]) -> None:
    if not _is_started(milestone):
        state = "dropped" if milestone["dropped_at"] is not None else "planned"
        raise ValueError(
            f"Milestone {milestone['id']} is {state}; only a started milestone is reviewed"
        )


def _check_spec_change(repo: str, spec_change: int, entries: Entries) -> None:
    entry = entries.get(spec_change)
    if entry is None:
        raise ValueError(f"#{spec_change} is not a spec change in {repo}")
    if entry["dropped"]:
        raise ValueError(f"Spec change #{spec_change} was dropped: {entry['reason']}")


async def _refuse_if_done(
    user_id: str, repo: str, milestone: dict[str, Any], entries: Entries, action: str
) -> None:
    if not _is_started(milestone):
        return
    if (await _view(user_id, repo, milestone, entries))["state"] == "done":
        raise ValueError(f"Milestone {milestone['id']} is done; {action}")


async def create_milestone(
    repo: str, title: str, goal: str, spec_changes: list[int] | None = None
) -> dict[str, Any]:
    """Create a planned milestone in *repo* grouping *spec_changes*.

    Each spec change must be one of the repository's spec changes, not dropped,
    and in no other milestone. Returns the milestone as read.
    """
    title = title.strip()
    goal = goal.strip()
    if not title:
        raise ValueError("title must not be empty")
    if not goal:
        raise ValueError("goal must not be empty")
    user_id = _require_user_id()
    repo = await _resolve_repo(repo, require_registered=True)
    if not await uses_specs(repo):
        raise ValueError(_not_using_specs(repo)["message"] + " A milestone groups spec changes.")
    numbers = sorted(set(spec_changes or []))
    if numbers:
        entries = await _entries(repo)
        for number in numbers:
            _check_spec_change(repo, number, entries)
    milestone = db.create_milestone(user_id, repo, title, goal, numbers)
    return await _view(user_id, repo, milestone, {})


async def start_milestone(repo: str, milestone: int) -> dict[str, Any]:
    """Start the planned *milestone* in *repo*. Returns the milestone as read."""
    user_id = _require_user_id()
    repo = await _resolve_repo(repo, require_registered=True)
    row = db.start_milestone(user_id, repo, milestone)
    return await _view(user_id, repo, row, await _entries(repo))


async def drop_milestone(repo: str, milestone: int) -> dict[str, Any]:
    """Drop *milestone* in *repo* unless it is done. Returns the milestone as read."""
    user_id = _require_user_id()
    repo = await _resolve_repo(repo, require_registered=True)
    row = _require_milestone(user_id, repo, milestone)
    entries = await _entries(repo) if _is_started(row) else {}
    await _refuse_if_done(user_id, repo, row, entries, "it cannot be dropped")
    return await _view(user_id, repo, db.drop_milestone(user_id, repo, milestone), {})


async def add_milestone_spec_change(repo: str, milestone: int, spec_change: int) -> dict[str, Any]:
    """Add *spec_change* to *milestone* in *repo* unless it is done or dropped.

    Returns the milestone as read.
    """
    user_id = _require_user_id()
    repo = await _resolve_repo(repo, require_registered=True)
    row = _require_milestone(user_id, repo, milestone)
    if row["dropped_at"] is not None:
        raise ValueError(f"Milestone {milestone} is dropped; spec changes cannot join it")
    entries = await _entries(repo)
    _check_spec_change(repo, spec_change, entries)
    await _refuse_if_done(user_id, repo, row, entries, "its spec changes are fixed")
    row = db.add_milestone_spec_change(user_id, repo, milestone, spec_change)
    return await _view(user_id, repo, row, entries)


async def remove_milestone_spec_change(
    repo: str, milestone: int, spec_change: int
) -> dict[str, Any]:
    """Remove *spec_change* from *milestone* in *repo* unless it is done.

    Returns the milestone as read.
    """
    user_id = _require_user_id()
    repo = await _resolve_repo(repo, require_registered=True)
    row = _require_milestone(user_id, repo, milestone)
    entries = await _entries(repo) if _is_started(row) else {}
    await _refuse_if_done(user_id, repo, row, entries, "its spec changes are fixed")
    row = db.remove_milestone_spec_change(user_id, repo, milestone, spec_change)
    return await _view(user_id, repo, row, entries)


async def get_milestone(repo: str, milestone: int) -> dict[str, Any]:
    """Return *milestone* in *repo* as read, its state derived from the work."""
    user_id = _require_user_id()
    repo = await _resolve_repo(repo, require_registered=True)
    row = _require_milestone(user_id, repo, milestone)
    entries = await _entries(repo) if _is_started(row) else {}
    return await _view(user_id, repo, row, entries)


async def list_milestones(repo: str) -> list[dict[str, Any]]:
    """Return every milestone in *repo* as read, oldest first."""
    user_id = _require_user_id()
    repo = await _resolve_repo(repo, require_registered=True)
    rows = db.list_milestones(user_id, repo)
    entries = await _entries(repo) if any(_is_started(row) for row in rows) else {}
    return [await _view(user_id, repo, row, entries) for row in rows]


def _normalized(text: str) -> str:
    return " ".join(text.split()).casefold()


def _names(ref: SpecReference, spec_change: int, capability: str, requirement: str) -> bool:
    """Whether *ref* names *requirement* of *capability* in *spec_change*."""
    return (
        ref.spec_change == spec_change
        and ref.capability == capability
        and ref.requirement is not None
        and _normalized(ref.requirement) == _normalized(requirement)
    )


async def _requirements_without_issues(
    repo: str, spec_changes: list[int], references: dict[int, SpecReference]
) -> tuple[list[dict[str, Any]], set[int]]:
    """Return the requirements *spec_changes* add or change that no issue names.

    Also returns the spec changes whose requirements could not be read.
    """
    results = await asyncio.gather(
        *(spec_change_requirements(repo, number) for number in spec_changes),
        return_exceptions=True,
    )
    gaps: list[dict[str, Any]] = []
    unreadable: set[int] = set()
    for number, result in zip(spec_changes, results, strict=True):
        if isinstance(result, BaseException) and not isinstance(result, httpx.HTTPError):
            raise result
        if result is None or isinstance(result, BaseException):
            logger.warning(
                "could not read the requirements of spec change %s in %s: %r",
                number,
                repo,
                result,
            )
            unreadable.add(number)
            continue
        gaps.extend(
            {
                "spec_change": number,
                "capability": capability,
                "requirement": requirement,
                "change": change,
            }
            for capability, requirement, change in result
            if not any(_names(ref, number, capability, requirement) for ref in references.values())
        )
    return gaps, unreadable


async def _not_in_production(repo: str, entry: dict[str, Any]) -> dict[str, Any] | None:
    derived = entry["derived"]
    commit = derived["landed_commit"]
    if derived["status"] != "done" or commit is None:
        return None
    deployment = await github.get_production_deployment(repo, commit)
    if deployment is not None and deployment["state"] == "success":
        return None
    return {"spec_change": entry["spec_change"], "commit": commit, "deployment": deployment}


def _blocking_questions(
    user_id: str, repo: str, milestone: int, spec_changes: list[int], issues: set[int]
) -> list[dict[str, Any]]:
    return [
        question
        for question in db.list_open_questions(user_id)
        if question["repo_name"] == repo
        and question["kind"] != "budget"
        and (
            issues.intersection(question["blocks"])
            or question["milestone"] == str(milestone)
            or question["spec_change"] in spec_changes
        )
    ]


async def review_milestone(repo: str, milestone: int) -> dict[str, Any]:
    """Return started *milestone* in *repo* as read, with what it is missing.

    ``gaps`` holds the requirements its spec changes add or change that no issue
    names, the issues closed without a merged pull request, the spec changes merged
    but not yet in production, and the open questions blocking its work (a budget
    question never does).  Gaps are
    only claimed about what was read: ``unreadable`` lists the spec changes that
    could not be, which are never clean.
    """
    user_id = _require_user_id()
    repo = await _resolve_repo(repo, require_registered=True)
    row = _require_milestone(user_id, repo, milestone)
    _require_started(row)
    progress = await read_spec_progress(repo)
    entries = _entries_of(progress)
    view = await _view(user_id, repo, row, entries)
    spec_changes: list[int] = view["spec_changes"]

    read, unread_entries = _partition_readable(spec_changes, entries)
    issues = {n for n, ref in progress.references.items() if ref.spec_change in spec_changes}
    closed_without_merge = [
        {"issue": n, "spec_change": entry["spec_change"]}
        for entry in read
        for n in sorted(entry["derived"]["linked_issues"])
        if (facts := progress.facts.get(n)) is not None
        and facts["state"] == "CLOSED"
        and not landed(facts)
    ]
    lagging = await asyncio.gather(*(_not_in_production(repo, entry) for entry in read))
    requirements, unread_requirements = await _requirements_without_issues(
        repo,
        [entry["spec_change"] for entry in read if entry["state"] != "closed"],
        progress.references,
    )
    unreadable = set(unread_entries) | unread_requirements
    for item in view.get("work", []):
        entry = entries.get(item["spec_change"])
        linked = sorted(entry["derived"]["linked_issues"]) if entry else []
        item["issues"] = len(linked)
        item["issues_done"] = sum(
            1
            for n in linked
            if (facts := progress.facts.get(n)) is not None
            and facts["state"] == "CLOSED"
            and landed(facts)
        )
    return {
        **view,
        "gaps": {
            "requirements_without_issues": requirements,
            "issues_closed_without_merge": closed_without_merge,
            "merges_not_in_production": [gap for gap in lagging if gap is not None],
            "open_questions": _blocking_questions(user_id, repo, milestone, spec_changes, issues),
        },
        "unreadable": [number for number in spec_changes if number in unreadable],
    }


# A review started and not yet recorded is not offered again for this long, so two agents do
# not take the same review; one whose run died is offered again once it has passed.
_REVIEW_HOLD = timedelta(hours=24)


def _merged_since_review(
    spec_changes: list[int], last_reviewed: datetime | None, listing: list[github.IssueSummary]
) -> int:
    """The *spec_changes* that *listing* shows merged after *last_reviewed* (any merged when
    it is None): a milestone with any is due for review."""
    return _merged_since(
        [item for item in listing if item["number"] in spec_changes], last_reviewed
    )


async def _listing(repo: str) -> list[github.IssueSummary] | None:
    """*repo*'s whole listing, ``None`` when it cannot be read."""
    try:
        return await github.list_all_issues(repo)
    except Exception as exc:
        logger.warning("review_history: could not read %s error=%r", repo, exc)
        return None


async def _done(repo: str, candidates: list[dict[str, Any]]) -> set[int] | None:
    """The ids of *candidates* in *repo* that are done, derived from the work as every read
    of a milestone derives it; ``None`` when the work cannot be read."""
    try:
        entries = await _entries(repo)
        derived = await asyncio.gather(
            *(derive_milestone_state(repo, c["spec_changes"], entries) for c in candidates)
        )
    except Exception as exc:
        logger.warning("review_history: could not derive the milestones of %s error=%r", repo, exc)
        return None
    return {c["id"] for c, d in zip(candidates, derived, strict=True) if d.state == "done"}


def _in_progress(reviews: list[dict[str, Any]], now: datetime) -> dict[int, datetime]:
    """When each milestone's latest review started, among *reviews* in any order, for
    those not yet recorded that started within ``_REVIEW_HOLD`` of *now*."""
    by_start = sorted(reviews, key=lambda review: (review["started_at"], review["id"]))
    latest = {review["milestone_id"]: review for review in by_start}
    return {
        milestone: review["started_at"]
        for milestone, review in latest.items()
        if review["reviewed_at"] is None and review["started_at"] > now - _REVIEW_HOLD
    }


async def review_history(user_id: str) -> dict[str, Any]:
    """The milestones due for review across the registered repositories, in order, each
    with its estimate: most spec changes merged since the last review first, then one never
    reviewed, then the oldest review. A done milestone is never due. ``in_progress`` names
    the milestones whose review started within ``_REVIEW_HOLD`` and is not yet recorded;
    ``unreadable`` names the repositories whose listing or milestones could not be read."""
    registered = {normalize_repo(row["repo_name"]) for row in db.list_repos(user_id)}
    candidates = [
        candidate
        for candidate in db.list_review_candidates(user_id)
        if normalize_repo(candidate["repo_name"]) in registered
    ]
    reviews = db.list_milestone_reviews(user_id)
    last_reviewed: dict[int, datetime] = {}
    for review in reviews:
        if review["reviewed_at"] is not None:
            milestone = review["milestone_id"]
            last_reviewed[milestone] = max(
                review["reviewed_at"], last_reviewed.get(milestone, review["reviewed_at"])
            )
    repos = sorted({normalize_repo(candidate["repo_name"]) for candidate in candidates})
    listings = dict(zip(repos, await asyncio.gather(*map(_listing, repos)), strict=True))
    merged: dict[str, list[tuple[dict[str, Any], int]]] = {}
    for candidate in candidates:
        repo = normalize_repo(candidate["repo_name"])
        listing = listings[repo]
        if listing is None:
            continue
        count = _merged_since_review(
            candidate["spec_changes"], last_reviewed.get(candidate["id"]), listing
        )
        if count:
            merged.setdefault(repo, []).append((candidate, count))
    done = dict(
        zip(
            merged,
            await asyncio.gather(
                *(_done(repo, [c for c, _ in pairs]) for repo, pairs in merged.items())
            ),
            strict=True,
        )
    )
    estimate = estimate_milestone_review(
        [review for review in reviews if review["reviewed_at"] is not None]
    )
    epoch = datetime.min.replace(tzinfo=UTC)
    due: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    for repo, pairs in merged.items():
        finished = done[repo]
        if finished is None:
            continue
        for candidate, count in pairs:
            if candidate["id"] in finished:
                continue
            last = last_reviewed.get(candidate["id"])
            due.append(
                (
                    (-count, last is not None, last or epoch, repo, candidate["id"]),
                    {
                        "repo": repo,
                        "milestone": candidate["id"],
                        "title": candidate["title"],
                        "merged_since": count,
                        "last_reviewed_at": last.isoformat() if last else None,
                        **estimate,
                    },
                )
            )
    due.sort(key=lambda entry: entry[0])
    return {
        "due": [entry for _, entry in due],
        "in_progress": sorted(_in_progress(reviews, datetime.now(UTC))),
        "unreadable": [
            repo for repo in repos if listings[repo] is None or done.get(repo, set()) is None
        ],
    }


async def next_milestone_review(
    user_id: str, repo: str | None, budget: dict[str, Any] | None
) -> dict[str, Any] | None:
    """The first milestone due for review, in *repo* when one is named, that may start now:
    never one whose review is in progress.

    With a sprint *budget*, reviews are drawn as issues other than security work are: only
    within pace, and only when the estimate fits the budget left.
    """
    # sprints imports this module, so it cannot be imported at the top.
    from .sprints import fits

    if budget is not None and budget["within_pace"] is False:
        return None
    history = await review_history(user_id)
    busy = set(history["in_progress"])
    for review in history["due"]:
        if review["milestone"] in busy:
            continue
        if repo is not None and review["repo"] != repo:
            continue
        if budget is not None and not fits(review["estimate_tokens"], budget["left_tokens"]):
            continue
        return review
    return None


def _review_view(review: dict[str, Any]) -> dict[str, Any]:
    reviewed_at = review["reviewed_at"]
    return {
        **review,
        "started_at": review["started_at"].isoformat(),
        "reviewed_at": reviewed_at.isoformat() if reviewed_at is not None else None,
    }


async def start_milestone_review(repo: str, milestone: int) -> dict[str, Any]:
    """Record that a review of started *milestone* in *repo* starts now, so the factory is
    not offered it again for ``_REVIEW_HOLD`` unless it is recorded first.

    Refused while a review of it that started within that time is not yet recorded.
    """
    user_id = _require_user_id()
    repo = await _resolve_repo(repo, require_registered=True)
    row = _require_milestone(user_id, repo, milestone)
    _require_started(row)
    started = _in_progress(db.list_milestone_reviews(user_id), datetime.now(UTC)).get(milestone)
    if started is not None:
        raise ValueError(
            f"A review of milestone {milestone} started at {started.isoformat()} and is not "
            "recorded yet: finish it with report_milestone_review."
        )
    return _review_view(db.start_milestone_review(user_id, repo, milestone))


async def report_milestone_review(
    repo: str, milestone: int, tokens_in: int = 0, tokens_out: int = 0
) -> dict[str, Any]:
    """Record that the started review of *milestone* in *repo* finished, with the tokens it
    used: the milestone is not due again until another of its spec changes merges.

    Refused when no review of it was started and left unrecorded.
    """
    if tokens_in < 0 or tokens_out < 0:
        raise ValueError("tokens must not be negative")
    user_id = _require_user_id()
    repo = await _resolve_repo(repo, require_registered=True)
    row = _require_milestone(user_id, repo, milestone)
    _require_started(row)
    review = db.finish_milestone_review(user_id, repo, milestone, tokens_in, tokens_out)
    if review is None:
        raise ValueError(
            f"No review of milestone {milestone} is in progress: start it with "
            "start_milestone_review."
        )
    return _review_view(review)

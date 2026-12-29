"""Pure derivation of which audits and milestone reviews are due, in priority order."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from datetime import UTC, datetime, timedelta
from typing import Any

AUDIT_LABEL = "audit"

# A security audit falls due this long after its last successful run, changes or not.
SECURITY_INTERVAL = timedelta(days=60)

AUDIT_KINDS: tuple[str, ...] = (
    "architecture",
    "security",
    "clean-code",
    "tests",
    "requirements",
    "north-star",
)

# Audits that cover one capability at a time in a repository that uses specs.
PER_CAPABILITY: tuple[str, ...] = ("tests", "requirements")

# A review started and not yet recorded is not offered again for this long, so two agents do
# not take the same review; one whose run died is offered again once it has passed.
REVIEW_HOLD = timedelta(hours=24)

_CLAUDE = "claude"
_ANTIGRAVITY_PREFIX = "antigravity/"
_DEFAULT_ESTIMATE: dict[str, Any] = {
    "estimate_tokens": None,
    "confidence": "low",
    "samples": 0,
}


def parse_time(value: str) -> datetime:
    """Parse an ISO timestamp, treating a naive value as UTC."""
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def merged_since(listing: Sequence[Mapping[str, Any]], since: datetime | None) -> int:
    """Pull requests merged into *listing*'s repository after *since* (all when None)."""
    return sum(
        1
        for item in listing
        if item["is_pull_request"]
        and item["merged"]
        and item["closed_at"]
        and (since is None or parse_time(item["closed_at"]) > since)
    )


def last_run(
    runs: Sequence[Mapping[str, Any]], *, successful: bool = False
) -> Mapping[str, Any] | None:
    """Return the latest run in *runs* (oldest first), optionally excluding failed ones."""
    chosen = [run for run in runs if not successful or run["outcome"] != "failed"]
    return chosen[-1] if chosen else None


def same_auditor(ran: str, routed: str) -> bool:
    """Whether a run on *ran* counts as one on *routed*, the model route_run names. A run
    reports its concrete Claude model, where the route may say only ``claude``."""
    return ran == routed or (
        routed == _CLAUDE and _CLAUDE in ran.lower() and not ran.startswith(_ANTIGRAVITY_PREFIX)
    )


def next_capability(capabilities: Sequence[str], runs: Sequence[Mapping[str, Any]]) -> str | None:
    """The capability audited least recently by these *runs*, one never audited first."""
    if not capabilities:
        return None
    last: dict[str, datetime] = {}
    for run in runs:
        if run["capability"] in capabilities and run["outcome"] != "failed":
            last[run["capability"]] = run["finished_at"]
    epoch = datetime.min.replace(tzinfo=UTC)
    return min(capabilities, key=lambda name: (last.get(name, epoch), name))


def last_audited(capability: str, runs: Sequence[Mapping[str, Any]]) -> str | None:
    """When *capability* was last audited successfully by these *runs*, ``None`` if never."""
    audited = [r for r in runs if r["capability"] == capability and r["outcome"] != "failed"]
    return audited[-1]["finished_at"].isoformat() if audited else None


def audit_due(
    kind: str,
    runs: Sequence[Mapping[str, Any]],
    listing: Sequence[Mapping[str, Any]],
    model: str,
    now: datetime,
    capability: str | None = None,
    has_north_star: bool = False,
) -> tuple[bool, int]:
    """Whether an audit of *kind* with these *runs* (oldest first) is due, and the pull
    requests merged since its last successful run.

    Covers every rule: missing north star, never run, failed last run, never-audited
    *capability*, merges since, auditor model change, and the security interval.
    """
    last = last_run(runs)
    success = last_run(runs, successful=True)
    merged = merged_since(listing, success["finished_at"] if success else None)
    if kind == "north-star" and not has_north_star:
        return False, merged
    if last is None or last["outcome"] == "failed" or success is None:
        return True, merged
    if merged or not same_auditor(success["model"], model):
        return True, merged
    if capability is not None and last_audited(capability, runs) is None:
        return True, merged
    if kind == "security" and now - success["finished_at"] >= SECURITY_INTERVAL:
        return True, merged
    return False, merged


def open_findings(run: Mapping[str, Any] | None, listing: Sequence[Mapping[str, Any]]) -> list[int]:
    """The issues *run* filed that are still open in *listing*."""
    if run is None:
        return []
    still_open = {int(item["number"]) for item in listing if item["state"] == "open"}
    return [number for number in run["issues"] if number in still_open]


def run_view(run: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Format one audit *run* for ``audit_history``."""
    if run is None:
        return None
    return {
        "finished_at": run["finished_at"].isoformat(),
        "outcome": run["outcome"],
        "model": run["model"],
        "issues": run["issues"],
        "capability": run["capability"],
        "tokens": run["tokens_in"] + run["tokens_out"],
    }


def open_audit(listing: Sequence[Mapping[str, Any]]) -> int | None:
    """The open audit issue number in *listing*, or ``None`` when none is open."""
    for item in listing:
        if (
            not item["is_pull_request"]
            and item["state"] == "open"
            and AUDIT_LABEL in item["labels"]
        ):
            return int(item["number"])
    return None


def derive_audit_history(
    reads: Mapping[str, tuple[Sequence[Mapping[str, Any]], Sequence[str], bool] | None],
    runs: Sequence[Mapping[str, Any]],
    model: str,
    estimates: Mapping[str, Mapping[str, Any]],
    now: datetime,
) -> dict[str, Any]:
    """Turn per-repo reads, audit *runs*, routed *model*, *estimates* and *now* into
    per-repository audit views, ordered due audits, and unreadable repository names."""
    listings: list[dict[str, Any]] = []
    due: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    unreadable: list[str] = []
    epoch = datetime.min.replace(tzinfo=UTC)
    for repo, read in reads.items():
        if read is None:
            unreadable.append(repo)
            continue
        listing, capabilities, has_north_star = read
        repo_runs = [r for r in runs if r["repo_name"] == repo]
        audits = []
        for kind in AUDIT_KINDS:
            mine = [r for r in repo_runs if r["kind"] == kind]
            capability = next_capability(capabilities, mine) if kind in PER_CAPABILITY else None
            is_due, merged = audit_due(
                kind,
                mine,
                listing,
                model,
                now,
                capability=capability,
                has_north_star=has_north_star,
            )
            last = last_run(mine)
            audits.append(
                {
                    "kind": kind,
                    "last_run": run_view(last),
                    "open_findings": open_findings(last, listing),
                    "due": is_due,
                    "merged_since": merged,
                    "capability": capability,
                }
            )
            if is_due:
                oldest = last["finished_at"] if last else epoch
                due.append(
                    (
                        (-merged, oldest, repo, kind),
                        {
                            "repo": repo,
                            "kind": kind,
                            "capability": capability,
                            **estimates.get(kind, _DEFAULT_ESTIMATE),
                        },
                    )
                )
        listings.append(
            {
                "repo": repo,
                "audits": audits,
                "open_audit": open_audit(listing),
                "capabilities": [
                    {"capability": name, "last_audited": last_audited(name, repo_runs)}
                    for name in capabilities
                ],
            }
        )
    due.sort(key=lambda entry: entry[0])
    return {
        "model": model,
        "repos": listings,
        "due": [entry for _, entry in due],
        "unreadable": unreadable,
    }


def merged_since_review(
    spec_changes: Sequence[int],
    last_reviewed: datetime | None,
    listing: Sequence[Mapping[str, Any]],
) -> int:
    """The *spec_changes* that *listing* shows merged after *last_reviewed* (any merged when
    it is None): a milestone with any is due for review."""
    return merged_since([item for item in listing if item["number"] in spec_changes], last_reviewed)


def last_reviewed_at(reviews: Sequence[Mapping[str, Any]]) -> dict[int, datetime]:
    """Latest ``reviewed_at`` timestamp per milestone across recorded *reviews*."""
    last: dict[int, datetime] = {}
    for review in reviews:
        if review["reviewed_at"] is not None:
            milestone = review["milestone_id"]
            last[milestone] = max(review["reviewed_at"], last.get(milestone, review["reviewed_at"]))
    return last


def review_merge_counts(
    candidates: Sequence[Mapping[str, Any]],
    listings: Mapping[str, Sequence[Mapping[str, Any]] | None],
    last_reviewed: Mapping[int, datetime],
) -> dict[int, int]:
    """Merged spec-change counts since last review per milestone with at least one merge."""
    counts: dict[int, int] = {}
    for candidate in candidates:
        listing = listings.get(candidate["repo_name"])
        if listing is None:
            continue
        count = merged_since_review(
            candidate["spec_changes"], last_reviewed.get(candidate["id"]), listing
        )
        if count:
            counts[candidate["id"]] = count
    return counts


def in_progress_reviews(reviews: Sequence[Mapping[str, Any]], now: datetime) -> dict[int, datetime]:
    """When each milestone's latest review started, among *reviews* in any order, for
    those not yet recorded that started within ``REVIEW_HOLD`` of *now*."""
    by_start = sorted(reviews, key=lambda review: (review["started_at"], review["id"]))
    latest = {review["milestone_id"]: review for review in by_start}
    return {
        milestone: review["started_at"]
        for milestone, review in latest.items()
        if review["reviewed_at"] is None and review["started_at"] > now - REVIEW_HOLD
    }


def due_reviews(
    candidates: Sequence[Mapping[str, Any]],
    counts: Mapping[int, int],
    last_reviewed: Mapping[int, datetime],
    done_ids: AbstractSet[int],
    estimate: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Order due milestone reviews: most merged spec changes first, then never reviewed,
    then oldest review, excluding milestones in *done_ids* or without merges."""
    epoch = datetime.min.replace(tzinfo=UTC)
    due: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    for candidate in candidates:
        milestone_id = candidate["id"]
        count = counts.get(milestone_id, 0)
        if not count or milestone_id in done_ids:
            continue
        repo = candidate["repo_name"]
        last = last_reviewed.get(milestone_id)
        due.append(
            (
                (-count, last is not None, last or epoch, repo, milestone_id),
                {
                    "repo": repo,
                    "milestone": milestone_id,
                    "title": candidate["title"],
                    "merged_since": count,
                    "last_reviewed_at": last.isoformat() if last else None,
                    **estimate,
                },
            )
        )
    due.sort(key=lambda entry: entry[0])
    return [entry for _, entry in due]


def derive_review_history(
    repos: Sequence[str],
    candidates: Sequence[Mapping[str, Any]],
    counts: Mapping[int, int],
    last_reviewed: Mapping[int, datetime],
    done_by_repo: Mapping[str, AbstractSet[int] | None],
    reviews: Sequence[Mapping[str, Any]],
    estimate: Mapping[str, Any],
    unreadable_listings: AbstractSet[str],
    now: datetime,
) -> dict[str, Any]:
    """Combine merge counts, derived done milestone ids, and review records into
    ``review_history``'s due list, in-progress holds, and unreadable repositories."""
    done_ids = {
        milestone_id for ids in done_by_repo.values() if ids is not None for milestone_id in ids
    }
    readable_candidates = [
        candidate
        for candidate in candidates
        if done_by_repo.get(candidate["repo_name"], set()) is not None
    ]
    return {
        "due": due_reviews(readable_candidates, counts, last_reviewed, done_ids, estimate),
        "in_progress": sorted(in_progress_reviews(reviews, now)),
        "unreadable": [
            repo
            for repo in repos
            if repo in unreadable_listings or done_by_repo.get(repo, set()) is None
        ],
    }

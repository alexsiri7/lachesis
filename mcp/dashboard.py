"""Summarise the dashboard's per-repository reads into counts, groups and health reports.

The dashboard reads every registered repository concurrently under a shared
deadline and then hands the collected per-repo state here.  This module decides
what the dashboard reports — totals, unavailable and incomplete counts, failed
repositories, waiting issues on listed repositories, audit attachments and
work-state groups — without performing any I/O itself.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, NamedTuple

import groups

if TYPE_CHECKING:
    import landing


class WaitingOnAuthor(NamedTuple):
    """The questions waiting on the author, and the repos that could not be searched."""

    issues: list[dict[str, Any]]
    unreadable: list[str]


@dataclass
class DashboardRepo:
    """What get_dashboard read from one repository, merged with the others afterwards."""

    repo: str
    # Its pull requests are merged directly, so none is a fault for want of automerge.
    auto_merge_unavailable: bool = False
    entry: dict[str, Any] | None = None
    candidates: list[groups.Candidate] = field(default_factory=list)
    status_counts: Counter[str] = field(default_factory=Counter)
    spec_change_counts: Counter[str] = field(default_factory=Counter)
    spec_gaps: dict[str, int] | None = None
    faults: list[dict[str, Any]] = field(default_factory=list)
    incomplete: bool = False
    failure: dict[str, Any] | None = None
    landing: list[landing.Candidate] = field(default_factory=list)
    # Where the read is, for the log line when the deadline cuts it.
    phase: str = "waiting for a slot"


def _unavailable_summary(listings: Sequence[dict[str, Any]]) -> tuple[int, list[dict[str, Any]]]:
    """Count listed requirements and spec changes whose issues could not be read."""
    unavailable: dict[str, list[str]] = {}
    for listing in listings:
        for unit in (*listing["requirements"], *listing["spec_changes"]):
            if unit["derived"]["source"] == "unavailable":
                unavailable.setdefault(listing["repo"], []).append(
                    unit["derived"]["unavailable_cause"]
                )
    count = sum(len(causes) for causes in unavailable.values())
    repos = [
        {"repo": repo_name, "count": len(causes), "causes": sorted(set(causes))}
        for repo_name, causes in sorted(unavailable.items())
    ]
    return count, repos


def _incomplete_and_failed(
    reads: Sequence[DashboardRepo],
    listed: set[str],
    unreadable_waiting: Sequence[str],
) -> tuple[list[str], list[dict[str, Any]]]:
    """Return sorted incomplete repository names and failed repository entries."""
    incomplete = {read.repo for read in reads if read.incomplete}
    incomplete.update(set(unreadable_waiting) & listed)
    failed = [read.failure for read in reads if read.failure is not None]
    return sorted(incomplete), sorted(failed, key=lambda entry: entry["repo"])


def summarize(
    reads: Sequence[DashboardRepo],
    audits: Mapping[str, dict[str, Any]],
    waiting: WaitingOnAuthor,
    setup_faults: Sequence[dict[str, Any]],
    now: datetime,
    stale_after_days: int = groups.DEFAULT_STALE_AFTER_DAYS,
) -> dict[str, Any]:
    """Combine per-repository reads, audit histories, waiting issues and setup faults."""
    aggregated: list[dict[str, Any]] = []
    all_candidates: list[groups.Candidate] = []
    status_counts: Counter[str] = Counter()
    spec_change_counts: Counter[str] = Counter()
    spec_gaps: dict[str, dict[str, int]] = {}
    lachesis_faults: list[dict[str, Any]] = []
    for read in reads:
        status_counts.update(read.status_counts)
        spec_change_counts.update(read.spec_change_counts)
        all_candidates.extend(read.candidates)
        if read.entry is not None:
            audited = audits.get(read.repo)
            aggregated.append(
                {
                    **read.entry,
                    "audits": audited["audits"] if audited else None,
                    "capabilities": audited["capabilities"] if audited else None,
                }
            )
        if read.spec_gaps is not None:
            spec_gaps[read.repo] = read.spec_gaps
        lachesis_faults.extend(read.faults)
    lachesis_faults.extend(setup_faults)

    total = sum(status_counts.values()) + sum(spec_change_counts.values())
    unlinked_count = sum(
        1
        for repo_entry in aggregated
        for req in repo_entry["requirements"]
        if not req["derived"]["linked_issues"]
    )
    unavailable_count, unavailable_repos = _unavailable_summary(aggregated)
    grouped = groups.group_requirements(all_candidates, now=now, stale_after_days=stale_after_days)
    listed = {listing["repo"] for listing in aggregated}
    waiting_issues = [issue for issue in waiting.issues if issue["repo"] in listed]
    incomplete_repos, failed_repos = _incomplete_and_failed(reads, listed, waiting.unreadable)
    return {
        "repos": aggregated,
        "waiting_on_author": waiting_issues,
        "lachesis_faults": lachesis_faults,
        "groups": grouped,
        "summary": {
            "waiting_on_author_count": len(waiting_issues),
            "lachesis_fault_count": len(lachesis_faults),
            "total": total,
            "by_status": dict(status_counts),
            "spec_changes_by_status": dict(spec_change_counts),
            "spec_gaps": spec_gaps,
            "unlinked_count": unlinked_count,
            "unavailable_count": unavailable_count,
            "unavailable_repos": unavailable_repos,
            "awaiting_merge_count": len(grouped["awaiting_merge"]),
            "groups": {name: len(grouped[name]) for name in groups.GROUP_NAMES},
            "incomplete_repos": incomplete_repos,
            "failed_repos": failed_repos,
            "lower_bound": bool(incomplete_repos or failed_repos),
            "stale_after_days": stale_after_days,
        },
    }

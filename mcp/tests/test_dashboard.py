"""Unit tests for mcp/dashboard.py — pure dashboard summarisation on hand-built reads."""

from __future__ import annotations

import inspect
import subprocess
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import dashboard
from dashboard import DashboardRepo, WaitingOnAuthor, summarize
from groups import Candidate

_NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
_MCP_DIR = Path(__file__).resolve().parent.parent


def _req(
    id: str = "001",
    *,
    status: str = "planned",
    linked_issues: list[int] | None = None,
    source: str = "issues",
    unavailable_cause: str | None = None,
    last_activity: str | None = "2026-11-30T12:00:00+00:00",
) -> dict[str, Any]:
    derived: dict[str, Any] = {
        "status": "idea" if source != "unavailable" else None,
        "source": source,
        "linked_issues": [] if linked_issues is None else linked_issues,
        "last_activity": last_activity,
    }
    if unavailable_cause is not None:
        derived["unavailable_cause"] = unavailable_cause
    return {
        "id": id,
        "title": f"Req {id}",
        "status": status,
        "github_issue": linked_issues[0] if linked_issues else None,
        "pr": None,
        "warning": None,
        "derived": derived,
    }


def _spec_change(
    number: int = 10,
    *,
    source: str = "issues",
    unavailable_cause: str | None = None,
) -> dict[str, Any]:
    derived: dict[str, Any] = {
        "status": "in-progress" if source != "unavailable" else None,
        "source": source,
        "linked_issues": [101],
        "last_activity": "2026-11-30T12:00:00+00:00",
    }
    if unavailable_cause is not None:
        derived["unavailable_cause"] = unavailable_cause
    return {
        "spec_change": number,
        "url": f"https://github.com/owner/repo/pull/{number}",
        "title": f"Spec change #{number}",
        "dropped": False,
        "derived": derived,
    }


def test_summarize_is_synchronous_and_imports_no_io_modules() -> None:
    assert not inspect.iscoroutinefunction(summarize)
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, dashboard; "
            "bad = sorted({'db', 'github', 'httpx'} & set(sys.modules)); "
            "assert not bad, bad",
        ],
        cwd=_MCP_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr


def test_incomplete_repositories_set_lower_bound_and_merge_unreadable_waiting() -> None:
    reads = [
        DashboardRepo(
            "owner/b",
            entry={"repo": "owner/b", "requirements": [], "spec_changes": []},
            incomplete=True,
        ),
        DashboardRepo(
            "owner/a",
            entry={"repo": "owner/a", "requirements": [], "spec_changes": []},
        ),
        DashboardRepo(
            "owner/c",
            entry={"repo": "owner/c", "requirements": [], "spec_changes": []},
            incomplete=True,
        ),
    ]
    waiting = WaitingOnAuthor(issues=[], unreadable=["owner/a", "owner/c", "owner/unlisted"])

    result = summarize(reads, {}, waiting, [], now=_NOW)

    assert result["summary"]["incomplete_repos"] == ["owner/a", "owner/b", "owner/c"]
    assert result["summary"]["failed_repos"] == []
    assert result["summary"]["lower_bound"] is True


def test_failed_repositories_set_lower_bound_and_keep_pre_failure_counts() -> None:
    reads = [
        DashboardRepo(
            "owner/z",
            status_counts=Counter({"planned": 1}),
            failure={"repo": "owner/z", "cause": "transient"},
        ),
        DashboardRepo(
            "owner/a",
            entry={"repo": "owner/a", "requirements": [], "spec_changes": []},
            failure={"repo": "owner/a", "cause": "deadline"},
        ),
    ]

    result = summarize(reads, {}, WaitingOnAuthor([], []), [], now=_NOW)

    assert [repo["repo"] for repo in result["repos"]] == ["owner/a"]
    assert result["summary"]["total"] == 1
    assert result["summary"]["by_status"] == {"planned": 1}
    assert result["summary"]["failed_repos"] == [
        {"repo": "owner/a", "cause": "deadline"},
        {"repo": "owner/z", "cause": "transient"},
    ]
    assert result["summary"]["incomplete_repos"] == []
    assert result["summary"]["lower_bound"] is True


def test_lower_bound_is_false_when_all_listed_repos_completed() -> None:
    reads = [
        DashboardRepo(
            "owner/a",
            entry={"repo": "owner/a", "requirements": [], "spec_changes": []},
        )
    ]

    result = summarize(reads, {}, WaitingOnAuthor([], ["owner/unlisted"]), [], now=_NOW)

    assert result["summary"]["incomplete_repos"] == []
    assert result["summary"]["failed_repos"] == []
    assert result["summary"]["lower_bound"] is False


def test_unavailable_repos_aggregates_requirements_and_spec_changes() -> None:
    req_a1 = _req("001", linked_issues=[1], source="unavailable", unavailable_cause="rate_limited")
    req_a2 = _req("002", linked_issues=[2], source="unavailable", unavailable_cause="transient")
    spec_a = _spec_change(10, source="unavailable", unavailable_cause="rate_limited")
    req_b = _req("003", linked_issues=[3], source="unavailable", unavailable_cause="issue_missing")
    req_ok = _req("004", linked_issues=[4])
    reads = [
        DashboardRepo(
            "owner/b",
            entry={"repo": "owner/b", "requirements": [req_b], "spec_changes": []},
            status_counts=Counter({"planned": 1}),
        ),
        DashboardRepo(
            "owner/a",
            entry={
                "repo": "owner/a",
                "requirements": [req_a1, req_a2, req_ok],
                "spec_changes": [spec_a],
            },
            status_counts=Counter({"planned": 3}),
            spec_change_counts=Counter({"in-progress": 1}),
        ),
    ]

    result = summarize(reads, {}, WaitingOnAuthor([], []), [], now=_NOW)

    assert result["summary"]["unavailable_count"] == 4
    assert result["summary"]["unavailable_repos"] == [
        {"repo": "owner/a", "count": 3, "causes": ["rate_limited", "transient"]},
        {"repo": "owner/b", "count": 1, "causes": ["issue_missing"]},
    ]


def test_waiting_issues_in_an_unlisted_repository_are_excluded() -> None:
    reads = [
        DashboardRepo(
            "owner/listed",
            entry={"repo": "owner/listed", "requirements": [], "spec_changes": []},
        ),
        DashboardRepo(
            "owner/failed",
            failure={"repo": "owner/failed", "cause": "inaccessible"},
        ),
    ]
    waiting = WaitingOnAuthor(
        issues=[
            {"repo": "owner/listed", "number": 1, "waiting_since": "2026-11-01T00:00:00Z"},
            {"repo": "owner/failed", "number": 2, "waiting_since": "2026-11-02T00:00:00Z"},
            {"repo": "owner/other", "number": 3, "waiting_since": "2026-11-03T00:00:00Z"},
        ],
        unreadable=[],
    )

    result = summarize(reads, {}, waiting, [], now=_NOW)

    assert result["waiting_on_author"] == [
        {"repo": "owner/listed", "number": 1, "waiting_since": "2026-11-01T00:00:00Z"}
    ]
    assert result["summary"]["waiting_on_author_count"] == 1


def test_repository_with_no_audit_history_receives_none_fields() -> None:
    reads = [
        DashboardRepo(
            "owner/audited",
            entry={"repo": "owner/audited", "requirements": [], "spec_changes": []},
        ),
        DashboardRepo(
            "owner/unaudited",
            entry={"repo": "owner/unaudited", "requirements": [], "spec_changes": []},
        ),
    ]
    audits = {
        "owner/audited": {
            "repo": "owner/audited",
            "audits": {"security": {"due": False}},
            "capabilities": {"auth": "2026-11-20T00:00:00Z"},
        }
    }

    result = summarize(reads, audits, WaitingOnAuthor([], []), [], now=_NOW)

    audited_entry, unaudited_entry = result["repos"]
    assert audited_entry["audits"] == {"security": {"due": False}}
    assert audited_entry["capabilities"] == {"auth": "2026-11-20T00:00:00Z"}
    assert unaudited_entry["audits"] is None
    assert unaudited_entry["capabilities"] is None
    assert reads[1].entry == {"repo": "owner/unaudited", "requirements": [], "spec_changes": []}


def test_summarize_merges_faults_spec_gaps_unlinked_and_grouping_threshold() -> None:
    stalled_req = _req("001", linked_issues=[10], last_activity="2026-11-20T12:00:00+00:00")
    unlinked_req = _req("002", linked_issues=[])
    reads = [
        DashboardRepo(
            "owner/a",
            entry={
                "repo": "owner/a",
                "requirements": [stalled_req, unlinked_req],
                "spec_changes": [],
            },
            candidates=[
                Candidate("owner/a", stalled_req, [10]),
                Candidate("owner/a", unlinked_req, []),
            ],
            status_counts=Counter({"planned": 2}),
            spec_gaps={"auth": 2},
            faults=[{"repo": "owner/a", "pr": {"number": 5}, "fault": "no automerge"}],
        )
    ]
    setup_faults = [{"repo": "owner/a", "setting": "auto_merge", "fault": "refused"}]

    result = summarize(
        reads,
        {},
        WaitingOnAuthor([], []),
        setup_faults,
        now=_NOW,
        stale_after_days=5,
    )

    assert len(result["lachesis_faults"]) == 2
    assert result["summary"]["lachesis_fault_count"] == 2
    assert result["summary"]["spec_gaps"] == {"owner/a": {"auth": 2}}
    assert result["summary"]["unlinked_count"] == 1
    assert result["summary"]["stale_after_days"] == 5
    assert [entry["id"] for entry in result["groups"]["stalled"]] == ["001"]
    assert dashboard.__name__ == "dashboard"

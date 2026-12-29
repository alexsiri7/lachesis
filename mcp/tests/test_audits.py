"""Unit tests for the audit due rules in tools.audits."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from due_work import (
    audit_due as _due,
)
from due_work import (
    last_audited as _last_audited,
)
from due_work import (
    merged_since as _merged_since,
)
from due_work import (
    next_capability as _next_capability,
)
from due_work import (
    open_findings as _open_findings,
)
from tools.audits import (
    audit_history,
    file_audit_finding,
    next_audit,
    start_audit,
)

NOW = datetime(2026, 10, 9, tzinfo=UTC)


def _run(days_ago: float, *, model: str = "claude", outcome: str = "clean", **extra: Any) -> dict:
    return {
        "finished_at": NOW - timedelta(days=days_ago),
        "model": model,
        "outcome": outcome,
        "capability": None,
        **extra,
    }


def _pull(days_ago: float, *, merged: bool = True) -> dict:
    return {
        "is_pull_request": True,
        "merged": merged,
        "closed_at": (NOW - timedelta(days=days_ago)).isoformat(),
    }


def test_never_run_is_due() -> None:
    assert _due("tests", [], [], "claude", NOW) == (True, 0)


def test_last_run_failed_is_due() -> None:
    assert _due("tests", [_run(1, outcome="failed")], [], "claude", NOW)[0] is True


def test_merges_since_the_last_successful_run_make_it_due() -> None:
    listing = [_pull(5), _pull(1), _pull(0.5, merged=False)]

    assert _due("tests", [_run(2)], listing, "claude", NOW) == (True, 1)


def test_quiet_repository_is_not_due() -> None:
    assert _due("architecture", [_run(2)], [_pull(5)], "claude", NOW) == (False, 0)


def test_a_new_auditor_model_makes_it_due() -> None:
    assert _due("architecture", [_run(2, model="older")], [], "claude", NOW)[0] is True


@pytest.mark.parametrize(
    ("routed", "due"),
    [
        ("claude", False),
        ("claude-opus-5-6", False),
        ("claude-sonnet-5-6", True),
        ("deepseek/deepseek-v4", True),
        ("antigravity/claude-opus-5-6", True),
    ],
)
def test_a_run_on_a_concrete_claude_model_is_due_only_under_another_auditor(
    routed: str, due: bool
) -> None:
    runs = [_run(2, model="claude-opus-5-6")]

    assert _due("architecture", runs, [], routed, NOW)[0] is due


def test_security_falls_due_after_sixty_days_even_when_quiet() -> None:
    assert _due("security", [_run(61)], [], "claude", NOW)[0] is True
    assert _due("security", [_run(59)], [], "claude", NOW)[0] is False
    assert _due("tests", [_run(61)], [], "claude", NOW)[0] is False


def test_merged_since_counts_only_merged_pull_requests_after_the_run() -> None:
    listing = [_pull(3), _pull(1), _pull(1, merged=False), {"is_pull_request": False}]

    assert _merged_since(listing, NOW - timedelta(days=2)) == 1
    assert _merged_since(listing, None) == 2


def test_next_capability_prefers_never_audited_then_least_recent() -> None:
    runs = [_run(9, capability="sprints"), _run(4, capability="fuel")]

    assert _next_capability(["backlog", "fuel", "sprints"], runs) == "backlog"
    assert _next_capability(["fuel", "sprints"], runs) == "sprints"
    assert _next_capability([], runs) is None


def test_open_findings_are_the_last_runs_issues_still_open() -> None:
    listing = [{"number": 40, "state": "open"}, {"number": 41, "state": "closed"}]

    assert _open_findings(_run(3, issues=[40, 41, 42]), listing) == [40]
    assert _open_findings(None, listing) == []


def test_last_audited_is_the_last_successful_run_of_the_capability() -> None:
    runs = [
        _run(9, capability="fuel"),
        _run(4, capability="fuel"),
        _run(1, capability="fuel", outcome="failed"),
    ]

    assert _last_audited("fuel", runs) == (NOW - timedelta(days=4)).isoformat()
    assert _last_audited("backlog", runs) is None


def _due_audit(repo: str, kind: str, estimate: int | None = None) -> dict:
    return {
        "repo": repo,
        "kind": kind,
        "capability": None,
        "estimate_tokens": estimate,
        "confidence": "low",
        "samples": 0,
    }


def _history(due: list[dict], open_audits: dict[str, int | None]) -> dict:
    return {
        "model": "claude",
        "repos": [{"repo": repo, "audits": [], "open_audit": n} for repo, n in open_audits.items()],
        "due": due,
        "unreadable": [],
    }


def _budget(left_tokens: int, *, within_pace: bool | None = True) -> dict:
    return {"left_tokens": left_tokens, "within_pace": within_pace}


async def _next(history: dict, repo: str | None, budget: dict | None) -> dict | None:
    with patch("tools.audits.audit_history", AsyncMock(return_value=history)):
        return await next_audit("test-uid", repo, budget)


async def test_next_audit_skips_a_repository_whose_audit_issue_is_open() -> None:
    history = _history(
        [_due_audit("owner/a", "security"), _due_audit("owner/b", "tests")],
        {"owner/a": 50, "owner/b": None},
    )

    assert await _next(history, None, None) == {**_due_audit("owner/b", "tests"), "model": "claude"}
    assert await _next(history, "owner/a", None) is None


async def test_next_audit_offers_only_the_named_repository() -> None:
    history = _history(
        [_due_audit("owner/a", "security"), _due_audit("owner/b", "tests")],
        {"owner/a": None, "owner/b": None},
    )

    offered = await _next(history, "owner/b", None)

    assert offered is not None and (offered["repo"], offered["kind"]) == ("owner/b", "tests")


async def test_next_audit_passes_over_an_audit_too_big_for_the_budget_left() -> None:
    history = _history(
        [_due_audit("owner/a", "security", 80), _due_audit("owner/a", "tests", 20)],
        {"owner/a": None},
    )

    offered = await _next(history, None, _budget(50))

    assert offered is not None and offered["kind"] == "tests"
    assert await _next(history, None, _budget(0)) is None


async def test_next_audit_waits_while_spending_is_ahead_of_pace() -> None:
    history = _history([_due_audit("owner/a", "security", 10)], {"owner/a": None})
    read_history = AsyncMock(return_value=history)

    with patch("tools.audits.audit_history", read_history):
        assert await next_audit("test-uid", None, _budget(100, within_pace=False)) is None
        assert await next_audit("test-uid", None, _budget(0, within_pace=False)) is None

    read_history.assert_not_called()


async def test_audit_history_reads_every_repository_at_once() -> None:
    """One repository after another, the listings took next_issue past the factory's
    minute. Each starts before any ends; the history keeps registration order, and a
    repository that cannot be read is named, in order, without costing the others."""
    in_flight = 0
    most = 0

    async def list_all_issues(repo: str) -> list[dict]:
        nonlocal in_flight, most
        in_flight += 1
        most = max(most, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        if repo == "owner/b":
            raise RuntimeError("gone")
        return []

    registered = [{"repo_name": f"owner/{name}"} for name in "abcd"]
    with (
        patch("tools.audits.route_run", AsyncMock(return_value={"model": "claude"})),
        patch("tools.audits.db.list_audit_runs", return_value=[]),
        patch("tools.audits.db.list_repos", return_value=registered),
        patch("tools.audits.github.list_all_issues", list_all_issues),
        patch("tools.audits._capabilities", AsyncMock(return_value=[])),
        patch("tools.audits._north_star", AsyncMock(return_value=None)),
    ):
        history = await audit_history("test-uid")

    assert most == 4
    assert [entry["repo"] for entry in history["repos"]] == ["owner/a", "owner/c", "owner/d"]
    assert history["unreadable"] == ["owner/b"]


@pytest.mark.parametrize(
    ("audit_labels", "labels"),
    [
        (["audit", "security-audit"], ["spec-gap", "security"]),
        (["audit"], ["spec-gap"]),
    ],
)
async def test_a_security_audits_finding_ranks_as_security_work(
    audit_labels: list[str], labels: list[str]
) -> None:
    """The backlog's security tier holds spec gaps found by a security audit."""
    create_issue = AsyncMock(return_value={"number": 41, "url": "u"})
    with (
        patch("tools.audits._require_user_id", return_value="test-uid"),
        patch("tools.audits._resolve_repo", AsyncMock(return_value="owner/a")),
        patch("tools.audits._label", AsyncMock()),
        patch(
            "tools.audits.github.get_issue",
            AsyncMock(return_value={"title": "Renamed", "labels": audit_labels}),
        ),
        patch("tools.audits.github.create_issue", create_issue),
    ):
        await file_audit_finding("owner/a", 40, "unmet_requirement", "auth", "Hole", "Body.")

    assert create_issue.await_args.args[3] == labels


@pytest.mark.parametrize(
    ("kind", "labels"),
    [("security", ["audit", "security-audit"]), ("architecture", ["audit"])],
)
async def test_a_security_audit_is_labelled_so_its_findings_are_security_work(
    kind: str, labels: list[str]
) -> None:
    """The label, not the editable title, marks the audit whose findings are security work."""
    history = {
        "model": "claude",
        "repos": [{"repo": "owner/a", "audits": [{"kind": kind, "due": True, "capability": None}]}],
    }
    create_issue = AsyncMock(return_value={"number": 40, "url": "u"})
    with (
        patch("tools.audits._require_user_id", return_value="test-uid"),
        patch("tools.audits._resolve_repo", AsyncMock(return_value="owner/a")),
        patch("tools.audits.github.list_all_issues", AsyncMock(return_value=[])),
        patch("tools.audits.audit_history", AsyncMock(return_value=history)),
        patch("tools.audits._label", AsyncMock()),
        patch("tools.audits.github.create_issue", create_issue),
    ):
        await start_audit("owner/a", kind)

    assert create_issue.await_args.args[3] == labels

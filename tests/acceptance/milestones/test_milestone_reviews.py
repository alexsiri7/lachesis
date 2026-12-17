"""Milestone reviews fall due when a spec change in the milestone merges, and are planned
into the sprint and offered to the factory like due audits (spec change for #211)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from harness import Lachesis, scenario

REPO = "owner/repo"
NOW = datetime.now(UTC)


async def _ok(lachesis: Lachesis, tool: str, arguments: dict[str, Any]) -> Any:
    result = await lachesis.call_tool(tool, arguments)
    assert not result.is_error, result.text
    return result.json()


def _spec_change(number: int, *, merged: bool) -> dict[str, Any]:
    stamp = (NOW - timedelta(days=2)).isoformat()
    pull = {"html_url": f"https://github.com/{REPO}/pull/{number}"}
    if merged:
        pull["merged_at"] = stamp
    return {
        "number": number,
        "id": 1000 + number,
        "node_id": f"I_{number}",
        "title": f"Spec change {number}",
        "body": "",
        "state": "closed" if merged else "open",
        "labels": [{"name": "spec-change"}],
        "assignees": [],
        "html_url": pull["html_url"],
        "created_at": (NOW - timedelta(days=20)).isoformat(),
        "updated_at": stamp,
        "closed_at": stamp if merged else None,
        "state_reason": "completed" if merged else None,
        "pull_request": pull,
    }


async def _milestone(lachesis: Lachesis, *, merged: bool) -> int:
    """An active milestone in a registered repository that uses specs, holding spec change
    170, merged or not, with fuel reported so the sprint has a budget."""
    await _ok(lachesis, "register_repo", {"repo": REPO})
    github = lachesis.github
    github.on(
        "GET",
        f"/repos/{REPO}/contents/openspec/specs",
        json=[{"type": "dir", "name": "widgets", "path": "openspec/specs/widgets"}],
    )
    item = _spec_change(170, merged=merged)
    github.on("GET", f"/repos/{REPO}/issues", json=[item])
    github.on("GET", f"/repos/{REPO}/issues/170", json=item)
    github.on("GET", f"/repos/{REPO}/pulls", json=[])
    github.on("POST", "/graphql", json={"data": {"repository": {}}})
    created = await _ok(
        lachesis,
        "create_milestone",
        {"repo": REPO, "title": "Widgets", "goal": "Widgets ship", "spec_changes": [170]},
    )
    await _ok(lachesis, "start_milestone", {"repo": REPO, "milestone": created["id"]})
    await _ok(
        lachesis, "register_account", {"name": "factory", "share_percent": 100, "primary": True}
    )
    await _ok(
        lachesis,
        "report_fuel",
        {
            "account": "factory",
            "weekly_used_percent": 0,
            "weekly_resets_at": (NOW + timedelta(days=3)).isoformat(),
            "overflow_spent_usd": 0,
            "overflow_cap_usd": 0,
        },
    )
    return int(created["id"])


async def _planned_reviews(lachesis: Lachesis) -> list[int]:
    sprint = await _ok(lachesis, "read_sprint", {})
    return [entry["milestone_review"] for entry in sprint["plan"] if "milestone_review" in entry]


@scenario("milestones", "Review due after a merge")
async def test_review_due_after_a_merge(lachesis: Lachesis) -> None:
    milestone = await _milestone(lachesis, merged=True)

    assert await _planned_reviews(lachesis) == [milestone]


@scenario("milestones", "No merge, no review")
async def test_no_merge_no_review(lachesis: Lachesis) -> None:
    await _milestone(lachesis, merged=False)

    assert await _planned_reviews(lachesis) == []


@scenario("milestones", "Review recorded")
async def test_review_recorded(lachesis: Lachesis) -> None:
    milestone = await _milestone(lachesis, merged=True)
    assert await _planned_reviews(lachesis) == [milestone]

    await _ok(lachesis, "start_milestone_review", {"repo": REPO, "milestone": milestone})
    await _ok(
        lachesis,
        "report_milestone_review",
        {"repo": REPO, "milestone": milestone, "tokens_in": 100, "tokens_out": 50},
    )

    assert await _planned_reviews(lachesis) == []
    assert "milestone_review" not in await _ok(lachesis, "next_issue", {})


@scenario("milestones", "Due review offered")
async def test_due_review_offered(lachesis: Lachesis) -> None:
    milestone = await _milestone(lachesis, merged=True)

    offer = await _ok(lachesis, "next_issue", {})

    assert offer["milestone_review"]["repo"] == REPO
    assert offer["milestone_review"]["milestone"] == milestone


@scenario("milestones", "Review in progress not offered")
async def test_review_in_progress_not_offered(lachesis: Lachesis) -> None:
    milestone = await _milestone(lachesis, merged=True)
    await _ok(lachesis, "start_milestone_review", {"repo": REPO, "milestone": milestone})

    offer = await _ok(lachesis, "next_issue", {})

    assert "milestone_review" not in offer

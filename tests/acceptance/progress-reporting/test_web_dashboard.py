"""The web view's dashboard: a card per area, each leading to a page of its own.

The contract these tests set:

- The dashboard is ``/web/``. Each area's card is a ``<section>`` whose id is the area, with
  an ``<a data-area="AREA">`` leading to its page. A card that reads GitHub names where its
  content comes from in ``data-card``, and the browser fetches that once the page is open.
- Each project is an ``<a data-project="owner/repo">`` leading to the project's page.
- The runs card carries ``data-runs-last-day``; each run on the runs page carries
  ``data-run``, ``data-issue``, ``data-model`` and ``data-tokens``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from harness import Lachesis, elements_in, scenario, section_of, with_attribute

REPO = "owner/repo"
OTHER = "owner/other"
AREAS = {"questions", "backlog", "runs", "fuel", "milestones", "audits", "projects"}


async def _ok(lachesis: Lachesis, tool: str, arguments: dict[str, Any]) -> Any:
    result = await lachesis.call_tool(tool, arguments)
    assert not result.is_error, result.text
    return result.json()


def _issue(repo: str, number: int, title: str) -> dict[str, Any]:
    return {
        "number": number,
        "id": 1000 + number,
        "node_id": f"I_{number}",
        "title": title,
        "body": "",
        "state": "open",
        "labels": [],
        "assignees": [],
        "html_url": f"https://github.com/{repo}/issues/{number}",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
        "closed_at": None,
        "state_reason": None,
    }


@scenario("progress-reporting", "Going into an area")
async def test_going_into_an_area(lachesis: Lachesis) -> None:
    links = with_attribute(elements_in(await lachesis.web_page()), "data-area")

    assert {link["data-area"] for link in links} == AREAS
    for link in links:
        page = await lachesis.web_page(link["href"])
        assert section_of(page, link["data-area"]) is not None
        assert any(e["tag"] == "a" and e.get("href") == "/web/" for e in elements_in(page))


@scenario("progress-reporting", "GitHub is down")
async def test_github_is_down(lachesis: Lachesis) -> None:
    await _ok(lachesis, "register_repo", {"repo": REPO})
    question = {"repo": REPO, "question": "Ship it on Friday?", "kind": "improvement"}
    await _ok(lachesis, "ask_question", {**question, "asker": "agent"})
    await _ok(
        lachesis,
        "report_fuel",
        {
            "weekly_used_percent": 19,
            "weekly_resets_at": (datetime.now(UTC) + timedelta(days=3)).isoformat(),
        },
    )
    for path in ("issues", "contents/requirements", "contents/openspec/specs"):
        lachesis.github.on("GET", f"/repos/{REPO}/{path}", json={"message": "down"}, status=503)

    page = await lachesis.web_page()

    assert "Ship it on Friday?" in section_of(page, "questions")
    assert "19" in section_of(page, "fuel")
    assert REPO in section_of(page, "projects")
    cards = {
        e["data-card"].rsplit("/", 1)[-1]: await lachesis.web_page(e["data-card"])
        for e in with_attribute(elements_in(page), "data-card")
    }
    assert "transient" in cards["projects"]
    for area in ("questions", "backlog", "audits"):
        assert "Could not" in cards[area] or "could not" in cards[area]
    # The question is held by Lachesis, so reading GitHub in vain does not lose it.
    assert "Ship it on Friday?" in cards["questions"]


@scenario("progress-reporting", "One project")
async def test_one_project(lachesis: Lachesis) -> None:
    for repo, issue in (
        (REPO, _issue(REPO, 3, "Sharpen the shears")),
        (OTHER, _issue(OTHER, 4, "Wind the spindle")),
    ):
        await _ok(lachesis, "register_repo", {"repo": repo})
        lachesis.github.on("GET", f"/repos/{repo}/issues", json=[issue])
        lachesis.github.on("GET", f"/repos/{repo}/issues/{issue['number']}", json=issue)

    links = with_attribute(elements_in(await lachesis.web_page()), "data-project")
    hrefs = {link["data-project"]: link["href"] for link in links}
    assert set(hrefs) == {REPO, OTHER}
    page = await lachesis.web_page(hrefs[REPO])

    assert "Sharpen the shears" in section_of(page, "backlog")
    assert "Wind the spindle" not in page
    with pytest.raises(httpx.HTTPStatusError, match="404"):
        await lachesis.web_page("/web/projects/owner/unregistered")


@scenario("progress-reporting", "Latest runs")
async def test_latest_runs(lachesis: Lachesis) -> None:
    await _ok(lachesis, "register_repo", {"repo": REPO})
    for issue, model in ((12, "claude-one"), (15, "claude-two")):
        await _ok(
            lachesis,
            "report_usage",
            {
                "repo": REPO,
                "issue": issue,
                "model": model,
                "kind": "implementation",
                "tokens_in": 1000,
                "tokens_out": issue,
            },
        )

    runs = with_attribute(elements_in(await lachesis.web_page("/web/runs")), "data-run")

    assert [(r["data-issue"], r["data-model"], r["data-tokens"]) for r in runs] == [
        ("15", "claude-two", "1015"),
        ("12", "claude-one", "1012"),
    ]
    [card] = with_attribute(elements_in(await lachesis.web_page()), "data-runs-last-day")
    assert card["data-runs-last-day"] == "2"

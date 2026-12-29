"""What each area of the web view shows, read through the same functions the MCP tools
are, so the pages and the tools agree.

Every reader runs as the signed-in author (``current_db_user_id`` set by the route). The
first group reads only what Lachesis holds itself, which is what lets the dashboard open at
once; the rest read GitHub.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import frontmatter

import db
import github
from backlog_rules import IN_PROGRESS_LABEL, NEEDS_AUTHOR_LABEL
from status import canonical_status
from tools import fuel as fuel_tools
from tools import milestones as milestone_tools
from tools import questions as question_tools
from tools import requirements as requirement_tools
from tools.audits import audit_history
from tools.requirements import waiting_on_author
from tools.routing import ANTIGRAVITY_PREFIX, is_antigravity, is_claude
from tools.scorecard import read_scorecard
from tools.specs import read_spec_progress, spec_change_status, uses_specs
from tools.sprints import current_budget, velocity

logger = logging.getLogger(__name__)

_STARTED_MILESTONES = ("active", "verifying")
_RUN_DAYS = 7
_RUNS_LISTED = 100
# Requirement files and issues read from one repository at once.
_READS_IN_FLIGHT = 8


def _cause(exc: BaseException) -> str:
    return github.failure_from_exception(exc).replace("_", " ")


async def _each[T](
    repos: list[str], read: Callable[[str], Awaitable[T]]
) -> list[tuple[str, T | Exception]]:
    """*read* of every repository at once, a failure standing in for its own result only."""

    async def one(repo: str) -> T | Exception:
        try:
            return await read(repo)
        except Exception as exc:
            logger.warning("web: could not read %s: %r", repo, exc)
            return exc

    return list(zip(repos, await asyncio.gather(*(one(repo) for repo in repos)), strict=True))


# ---------------------------------------------------------------------------
# Held by Lachesis itself
# ---------------------------------------------------------------------------


def read_open_questions(user_id: str) -> dict[str, Any]:
    """The open questions as last settled, without asking GitHub whether any was answered."""
    return {"questions": db.list_open_questions(user_id), "issues": [], "unreadable": []}


async def read_fuel_area(user_id: str) -> dict[str, Any]:
    """Fuel, the current sprint and the velocity. ``factory_groups`` holds the Antigravity
    groups the factory has a registered model in, the ones the dashboard has room for."""
    fuel = await fuel_tools.read_fuel()
    groups = fuel["antigravity"]["groups"]
    used = [
        fuel_tools.antigravity_group(model, groups) for model in db.list_antigravity_models(user_id)
    ]
    return {
        "fuel": fuel,
        "factory_groups": [group for group in groups if group in used],
        "sprint": current_budget(user_id, datetime.now(UTC)),
        "velocity": velocity(user_id),
    }


def read_runs(user_id: str) -> dict[str, Any]:
    """The factory's runs of the last days, newest first, and how many were in the last day."""
    now = datetime.now(UTC)
    runs = db.list_runs(user_id, start=now - timedelta(days=_RUN_DAYS))[::-1]
    for run in runs:
        run["tokens"] = run["tokens_in"] + run["tokens_out"]
    today = [run for run in runs if run["created_at"] > now - timedelta(days=1)]
    models: dict[str, dict[str, int]] = {}
    for run in runs:
        model = models.setdefault(run["model"], {"runs": 0, "tokens": 0})
        model["runs"] += 1
        model["tokens"] += run["tokens"]
    return {
        "days": _RUN_DAYS,
        "count": len(runs),
        "tokens": sum(run["tokens"] for run in runs),
        "listed": runs[:_RUNS_LISTED],
        "last_day": {"count": len(today), "tokens": sum(run["tokens"] for run in today)},
        "models": sorted(models.items(), key=lambda item: -item[1]["tokens"]),
    }


# ---------------------------------------------------------------------------
# Read from GitHub
# ---------------------------------------------------------------------------


async def read_questions(user_id: str, repos: list[str]) -> dict[str, Any]:
    """What waits on the author: the open questions, once settled, then the issues
    labelled needs-author that no open question blocks."""
    await question_tools.settle_open_questions(user_id)
    waiting = await waiting_on_author(repos)
    questions = db.list_open_questions(user_id)
    asked = {(q["repo_name"], number) for q in questions for number in q["blocks"]}
    return {
        "questions": questions,
        "issues": [i for i in waiting.issues if (i["repo"], i["number"]) not in asked],
        "unreadable": waiting.unreadable,
    }


async def read_next() -> dict[str, Any]:
    """The issue next_issue would offer now, or why it would offer none."""
    return await requirement_tools.next_issue()


async def read_backlogs(repos: list[str]) -> list[dict[str, Any]]:
    """Each repository's backlog in its computed order, or the cause it cannot be read."""
    return [
        {"repo": repo, "issues": [], "error": _cause(read)}
        if isinstance(read, Exception)
        else {"repo": repo, "issues": read}
        for repo, read in await _each(repos, requirement_tools.get_backlog)
    ]


async def read_backlog_area(repos: list[str]) -> dict[str, Any]:
    async def next_up() -> dict[str, Any]:
        try:
            return await read_next()
        except Exception as exc:
            logger.warning("web: could not read the next issue: %r", exc)
            return {"issue": None, "explanation": "could not read the next issue"}

    backlogs, offered = await asyncio.gather(read_backlogs(repos), next_up())
    return {"backlogs": backlogs, "next": offered}


async def read_milestones(repos: list[str]) -> dict[str, Any]:
    """The started milestones as reviewing them returns them, the others counted by state."""

    async def review(milestone: dict[str, Any]) -> dict[str, Any]:
        try:
            return await milestone_tools.review_milestone(milestone["repo"], milestone["id"])
        except Exception as exc:
            logger.warning("web: could not review milestone %s: %r", milestone["id"], exc)
            return {**milestone, "error": "could not be reviewed"}

    started: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    unreadable: list[str] = []
    with github.sharing_listings():
        for repo, listed in await _each(repos, milestone_tools.list_milestones):
            if isinstance(listed, Exception):
                unreadable.append(repo)
                continue
            for milestone in listed:
                if milestone["state"] in _STARTED_MILESTONES:
                    started.append(milestone)
                else:
                    counts[milestone["state"]] = counts.get(milestone["state"], 0) + 1
        reviewed = await asyncio.gather(*(review(milestone) for milestone in started))
    for milestone in reviewed:
        work = milestone.get("work") or []
        milestone["issues_done"] = sum(w.get("issues_done", 0) for w in work)
        milestone["issues_total"] = sum(w.get("issues", 0) for w in work)
        milestone["gap_count"] = sum(len(gap) for gap in (milestone.get("gaps") or {}).values())
    return {"started": list(reviewed), "counts": counts, "unreadable": unreadable}


async def read_audits(user_id: str) -> dict[str, Any]:
    """The audit history, with how many audits are due and how many findings are open."""
    history = await audit_history(user_id)
    audits = [audit for repo in history["repos"] for audit in repo["audits"]]
    return {
        **history,
        "due_count": sum(1 for audit in audits if audit["due"]),
        "finding_count": sum(len(audit["open_findings"]) for audit in audits),
    }


def _runs_on(model: str) -> str:
    """What pays for *model*'s runs."""
    if is_antigravity(model):
        return "Google Antigravity"
    return "Claude allowance" if is_claude(model) else "Requesty"


async def read_models(user_id: str) -> dict[str, Any]:
    """Each model's record on the scorecard, the kinds of work it never ran left out: the
    models other than Claude first, with the registered ones that have not run yet."""
    scores = {score["model"]: score["kinds"] for score in (await read_scorecard())["models"]}
    for model in db.list_antigravity_models(user_id):
        scores.setdefault(f"{ANTIGRAVITY_PREFIX}{model}", [])
    models = []
    for model, kinds in scores.items():
        ran = [
            {**kind, "tokens": kind["tokens_in"] + kind["tokens_out"]}
            for kind in kinds
            if kind["runs"]
        ]
        models.append(
            {
                "model": model,
                "name": model.removeprefix(ANTIGRAVITY_PREFIX),
                "runs_on": _runs_on(model),
                "claude": is_claude(model),
                "runs": sum(kind["runs"] for kind in ran),
                "kinds": ran,
            }
        )
    models.sort(key=lambda model: (model["claude"], -model["runs"], model["name"]))
    return {
        "others": [model for model in models if not model["claude"]],
        "claude": [model for model in models if model["claude"]],
    }


def list_projects(repos: list[str]) -> list[dict[str, Any]]:
    """The registered repositories by name, not yet counted."""
    return [
        {"repo": repo, "name": repo.split("/")[-1]}
        for repo in sorted(repos, key=lambda repo: repo.split("/")[-1])
    ]


async def read_projects(repos: list[str]) -> list[dict[str, Any]]:
    """Each registered repository with its open issues counted."""
    listed = dict(await _each(repos, github.list_open_issues))
    projects = list_projects(repos)
    for project in projects:
        issues = listed[project["repo"]]
        if isinstance(issues, Exception):
            project["error"] = _cause(issues)
            continue
        labels = [label for issue in issues for label in issue["labels"]]
        project["counts"] = {
            "open": len(issues),
            "in_progress": labels.count(IN_PROGRESS_LABEL),
            "waiting": labels.count(NEEDS_AUTHOR_LABEL),
        }
    return projects


# ---------------------------------------------------------------------------
# One project
# ---------------------------------------------------------------------------


def _extract_section(body: str, heading: str) -> str:
    """Return the text content of a '## {heading}' section from a markdown body."""
    normalized = (body or "").replace("\r\n", "\n")
    pattern = rf"(?:^|\n)## {re.escape(heading)}\s*\n(.*?)(?=\n## |\Z)"
    m = re.search(pattern, normalized, re.DOTALL)
    if m:
        return m.group(1).strip()
    if normalized:
        logger.debug(
            "_extract_section: section '%s' not found in body (len=%d)", heading, len(normalized)
        )
    return ""


async def _read_requirements(repo: str) -> list[dict[str, Any]]:
    """The requirement files on the default branch, each with the issue it names."""
    limit = asyncio.Semaphore(_READS_IN_FLIGHT)

    async def read(path: str) -> dict[str, Any] | None:
        async with limit:
            try:
                content, _ = await github.get_file(repo, path)
                post = frontmatter.loads(content)
            except Exception as exc:
                logger.warning("web: failed to parse file repo=%s path=%s: %s", repo, path, exc)
                return None
            number = post.get("github_issue")
            issue = None
            if number:
                try:
                    issue = await github.get_issue(repo, number)
                except Exception as exc:
                    logger.warning("web: get_issue failed repo=%s issue=%s: %s", repo, number, exc)
        return {
            "id": post.get("id", ""),
            "title": post.get("title", ""),
            "status": canonical_status(post.get("status", "")),
            "github_issue": number,
            "issue": issue,
            "why": _extract_section(post.content, "Why"),
            "what": _extract_section(post.content, "What"),
        }

    files = await github.list_files(repo, "requirements")
    found = await asyncio.gather(*(read(f["path"]) for f in files if f["name"].endswith(".md")))
    return [requirement for requirement in found if requirement is not None]


async def _read_spec_changes(repo: str) -> dict[str, Any]:
    """The spec changes and open spec gaps, both empty where the repository has no specs."""
    if not await uses_specs(repo):
        return {"changes": [], "gaps": {}}
    progress = await read_spec_progress(repo)
    return {
        "gaps": progress.spec_gaps,
        "changes": [
            {
                "number": change["spec_change"],
                "title": change["title"],
                "url": change["url"],
                "status": "dropped" if change["dropped"] else spec_change_status(change),
                "issue_count": len(change["derived"]["linked_issues"]),
            }
            for change in (candidate.entry for candidate in progress.landing_candidates)
        ],
    }


async def read_project(user_id: str, repo: str) -> dict[str, Any]:
    """One repository: what of it waits on the author, its backlog, its spec changes and
    spec gaps, and its requirement files. A part that cannot be read is ``None``, its cause
    under ``errors``."""

    parts = ("backlog", "specs", "requirements")
    reads = await asyncio.gather(
        requirement_tools.get_backlog(repo),
        _read_spec_changes(repo),
        _read_requirements(repo),
        return_exceptions=True,
    )
    project: dict[str, Any] = {
        "repo": repo,
        "name": repo.split("/")[-1],
        "questions": [q for q in db.list_open_questions(user_id) if q["repo_name"] == repo],
        "errors": {},
    }
    for part, read in zip(parts, reads, strict=True):
        if isinstance(read, Exception):
            logger.warning("web: could not read the %s of %s: %r", part, repo, read)
            project["errors"][part] = _cause(read)
            project[part] = None
        elif isinstance(read, BaseException):
            raise read
        else:
            project[part] = read
    return project

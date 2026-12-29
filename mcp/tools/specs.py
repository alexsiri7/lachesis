"""MCP tool implementations for reading and changing a repository's OpenSpec specs."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal, NamedTuple, TypedDict

import httpx

import github
import landing
from backlog_rules import AUTHOR_REQUEST_LABEL
from derive import (
    ActivityFailure,
    IssueFacts,
    SpecChangeState,
    derive_spec_change,
    hold_in_progress,
    mark_unreadable,
    spec_change_dropped,
)
from spec_reference import SpecReference, append_reference, parse_reference

from .requirements import (
    _MAX_WRITE_ATTEMPTS,
    SPEC_GAP_LABEL,
    _open_pull_request,
    _resolve_repo,
)

logger = logging.getLogger(__name__)

SPECS_DIR = "openspec/specs"
SPEC_CHANGE_LABEL = "spec-change"
ACCEPTANCE_TESTS_LABEL = "acceptance-tests"
ACCEPTANCE_TESTS_COLOR = "0e8a16"

_CAPABILITY_NAME = re.compile(r"\w[\w.-]*")
_PURPOSE = re.compile(r"^## Purpose[ \t]*\n(.*?)(?=^## |\Z)", re.MULTILINE | re.DOTALL)
_REQUIREMENT = re.compile(r"^### Requirement:", re.MULTILINE)
_TITLE = re.compile(r"^# (.*?)[ \t]*$", re.MULTILINE)
_REQUIREMENTS_SECTION = re.compile(
    r"^## Requirements[ \t]*\n(.*?)(?=^## |\Z)", re.MULTILINE | re.DOTALL
)
_REQUIREMENT_BLOCK = re.compile(
    r"^### Requirement:[ \t]*(.*?)[ \t]*$(.*?)(?=^### |\Z)", re.MULTILINE | re.DOTALL
)
_SUBHEADING = re.compile(r"^#### ", re.MULTILINE)
_SCENARIO = re.compile(r"^#### Scenario:", re.MULTILINE)
_NORMATIVE = re.compile(r"\b(?:SHALL|MUST)\b")
_FENCE_OPENING = re.compile(r" {0,3}(?:(`{3,})[^`]*|(~{3,}).*)")
_FENCE_CLOSING = re.compile(r" {0,3}(`{3,}|~{3,})[ \t]*")
_SPEC_PATH = re.compile(rf"{SPECS_DIR}/({_CAPABILITY_NAME.pattern})/spec\.md")
_HEADING_LINE = re.compile(r"#{1,6}[ \t]")
# Scenario titles and results are those CI publishes (ci/acceptance.py, ci/scenario_results.py);
# tests/test_scenario_results_agree.py holds the two sides to each other.
_SCENARIO_HEADING = re.compile(r"#### Scenario:[ \t]*(.*?)[ \t]*")
_HUNK_HEADER = re.compile(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")

RequirementChange = Literal["added", "changed"]

SCENARIO_PASSED = "passed"
SCENARIO_RESULTS = (SCENARIO_PASSED, "xfail", "failed", "untested")


async def uses_specs(repo: str) -> bool:
    """Return whether *repo*'s default branch contains ``openspec/specs/``."""
    return bool(await github.list_files(repo, SPECS_DIR))


def _not_using_specs(repo: str) -> dict[str, Any]:
    return {
        "repo": repo,
        "uses_specs": False,
        "message": (
            f"{repo} does not use specs: its default branch has no {SPECS_DIR}/ directory."
        ),
    }


def _spec_path(capability: str) -> str:
    return f"{SPECS_DIR}/{capability}/spec.md"


def _summarize(capability: str, spec: str) -> dict[str, Any]:
    purpose = _PURPOSE.search(spec)
    return {
        "name": capability,
        "purpose": purpose.group(1).strip() if purpose else "",
        "requirement_count": len(_REQUIREMENT.findall(spec)),
    }


async def list_capabilities(repo: str) -> dict[str, Any]:
    """List the capabilities specified on *repo*'s default branch.

    Returns ``{"repo", "uses_specs": True, "capabilities": [{"name", "purpose",
    "requirement_count"}, ...]}``, or ``{"repo", "uses_specs": False, "message"}``
    when the repository does not use specs.
    """
    repo = await _resolve_repo(repo)
    entries = await github.list_files(repo, SPECS_DIR)
    if not entries:
        return _not_using_specs(repo)
    names = sorted(e["name"] for e in entries if e.get("type") == "dir")
    specs = await asyncio.gather(*(github.get_file(repo, _spec_path(n)) for n in names))
    return {
        "repo": repo,
        "uses_specs": True,
        "capabilities": [
            _summarize(name, content) for name, (content, _sha) in zip(names, specs, strict=True)
        ],
    }


async def _spec_changes_touching(repo: str, path: str) -> list[dict[str, Any]]:
    pulls = await github.list_labelled_prs(repo, SPEC_CHANGE_LABEL)
    changed = await asyncio.gather(
        *(github.list_pull_request_files(repo, pr["number"]) for pr in pulls)
    )
    return [pr for pr, files in zip(pulls, changed, strict=True) if path in files]


async def get_capability(repo: str, capability: str) -> dict[str, Any]:
    """Return one capability's spec as it stands on *repo*'s default branch.

    Returns ``{"repo", "uses_specs": True, "name", "spec", "spec_changes": [{"number",
    "title", "url"}, ...]}``, where ``spec_changes`` are the open pull requests labelled
    ``spec-change`` that touch the capability's file, or ``{"repo", "uses_specs": False,
    "message"}`` when the repository does not use specs.
    """
    if not _CAPABILITY_NAME.fullmatch(capability):
        raise ValueError(f"Invalid capability name {capability!r}")
    repo = await _resolve_repo(repo)
    if not await uses_specs(repo):
        return _not_using_specs(repo)
    path = _spec_path(capability)
    try:
        spec, _sha = await github.get_file(repo, path)
    except FileNotFoundError:
        raise FileNotFoundError(f"Capability {capability!r} not found in {repo!r}") from None
    return {
        "repo": repo,
        "uses_specs": True,
        "name": capability,
        "spec": spec,
        "spec_changes": await _spec_changes_touching(repo, path),
    }


def _outside_code_blocks(spec: str) -> str:
    """Return *spec* with every fenced code block's lines blanked out.

    Fences open and close by CommonMark's rules: at most three spaces of indentation, no
    backtick in a backtick fence's info string, and a closing fence of the same character, at
    least as long, followed only by spaces or tabs. An unclosed fence runs to the end of the
    document.
    """
    lines = spec.split("\n")
    fence = ""
    for i, line in enumerate(lines):
        if fence:
            closing = _FENCE_CLOSING.fullmatch(line)
            if closing and closing.group(1).startswith(fence):
                fence = ""
            lines[i] = ""
        elif opening := _FENCE_OPENING.fullmatch(line):
            fence = opening.group(1) or opening.group(2)
            lines[i] = ""
    return "\n".join(lines)


def spec_problems(capability: str, spec: str) -> list[str]:
    """Return every format problem in *spec*, each naming *capability* and any requirement.

    Mirrors the rules ``openspec validate --strict`` enforces for a title, the Purpose
    and Requirements sections, and each requirement's SHALL/MUST statement and scenarios.
    A requirement's statement is its text before its first ``####`` heading: OpenSpec
    counts neither the requirement heading nor its scenarios.  Fenced code blocks are
    ignored, so an example inside one cannot stand in for a missing element.
    """
    spec = _outside_code_blocks(spec)
    problems: list[str] = []
    title = _TITLE.search(spec)
    if title is None:
        problems.append(f"{capability}: missing a '# Title' heading")
    elif title.group(1) == "Requirements":
        problems.append(
            f"{capability}: the title must not be exactly 'Requirements'; OpenSpec mistakes "
            "it for the Requirements section heading"
        )
    if not _PURPOSE.search(spec):
        problems.append(f"{capability}: missing a '## Purpose' section")
    section = _REQUIREMENTS_SECTION.search(spec)
    if section is None:
        problems.append(f"{capability}: missing a '## Requirements' section")
        return problems
    for requirement in _REQUIREMENT_BLOCK.finditer(section.group(1)):
        name, body = requirement.group(1), requirement.group(2)
        statement = _SUBHEADING.split(body, maxsplit=1)[0]
        if not _NORMATIVE.search(statement):
            problems.append(
                f"{capability}: requirement {name!r} must say SHALL or MUST in its text, "
                "not only in its heading or scenarios"
            )
        if not _SCENARIO.search(body):
            problems.append(f"{capability}: requirement {name!r} has no '#### Scenario:' heading")
    return problems


def requirement_texts(spec: str) -> dict[str, str]:
    """Map each requirement in *spec*'s Requirements section to its text, in document order.

    Trailing whitespace on a line and blank lines around the text are not part of it.  A
    heading inside a fenced code block is part of the text, not a requirement boundary.
    """
    outside = _outside_code_blocks(spec)
    section = _REQUIREMENTS_SECTION.search(outside)
    if section is None:
        return {}
    lines = spec.split("\n")
    texts: dict[str, str] = {}
    for block in _REQUIREMENT_BLOCK.finditer(outside, section.start(1), section.end(1)):
        first = outside.count("\n", 0, block.start(2)) + 1
        last = outside.count("\n", 0, block.end(2))
        if outside[block.end(2) - 1 : block.end(2)] != "\n":
            last += 1
        texts[block.group(1)] = "\n".join(line.rstrip() for line in lines[first:last]).strip()
    return texts


def changed_requirements(
    before: str | None, after: str | None
) -> list[tuple[str, RequirementChange]]:
    """Return the requirements *after* adds to or changes from *before*, in *after*'s order.

    ``None`` is a spec that does not exist.  Removed requirements are not returned, and a
    renamed one is added under its new name.
    """
    old = requirement_texts(before or "")
    changes: list[tuple[str, RequirementChange]] = []
    for name, text in requirement_texts(after or "").items():
        if name not in old:
            changes.append((name, "added"))
        elif old[name] != text:
            changes.append((name, "changed"))
    return changes


async def _spec_at(repo: str, path: str, ref: str) -> str | None:
    try:
        return (await github.get_raw_file(repo, path, ref=ref)).decode("utf-8")
    except FileNotFoundError:
        return None


async def spec_change_requirements(
    repo: str, number: int
) -> list[tuple[str, str, RequirementChange]] | None:
    """Return the requirements spec change *number* adds or changes, or ``None`` if it is gone.

    Each is ``(capability, requirement, change)``, read by comparing every capability's
    spec at the pull request's merge base and head.  A failed GitHub read raises.
    """
    commits = await github.get_merge_base(repo, number)
    if commits is None:
        return None
    base, head = commits
    capabilities = sorted(
        match.group(1)
        for path in set(await github.list_pull_request_files(repo, number))
        if (match := _SPEC_PATH.fullmatch(path))
    )
    changes: list[tuple[str, str, RequirementChange]] = []
    for capability in capabilities:
        path = _spec_path(capability)
        before, after = await asyncio.gather(_spec_at(repo, path, base), _spec_at(repo, path, head))
        changes.extend(
            (capability, name, change) for name, change in changed_requirements(before, after)
        )
    return changes


def _scenario_title(line: str) -> str | None:
    match = _SCENARIO_HEADING.fullmatch(line)
    return match.group(1) if match else None


def scenario_titles(spec: str) -> list[str]:
    """Every scenario title in *spec*, in order, as CI names them in the scenario results.

    A heading without a title names no scenario.
    """
    return [title for line in spec.split("\n") if (title := _scenario_title(line))]


def _scenario_containing(lines: list[str], number: int) -> str | None:
    """Return the scenario that line *number* (from 1) of *lines* falls under, if any."""
    for line in reversed(lines[:number]):
        if _HEADING_LINE.match(line):
            return _scenario_title(line)
    return None


def patch_scenarios(patch: str) -> tuple[list[str], list[int]]:
    """Return the scenarios a spec's unified diff adds or modifies, and the changes it cannot place.

    A scenario is touched when its heading is added or a line under it is added or removed.
    A hunk shows only a few lines around each change, so a change before the hunk's first
    heading is returned instead as its line number in the new spec: a removed line as the
    line before it.
    """
    touched: dict[str, None] = {}
    unplaced: list[int] = []
    number = 0
    current: str | None = None
    placed = False

    def change(at: int) -> None:
        if not placed:
            unplaced.append(at)
        elif current is not None:
            touched[current] = None

    for line in patch.split("\n"):
        hunk = _HUNK_HEADER.match(line)
        if hunk:
            number, current, placed = int(hunk.group(1)), None, False
            continue
        marker, text = line[:1], line[1:]
        if marker == "-":
            change(number - 1)
        elif marker in ("+", " "):
            if _HEADING_LINE.match(text):
                current, placed = _scenario_title(text), True
            if marker == "+":
                change(number)
            number += 1
    return list(touched), unplaced


async def spec_change_scenarios(repo: str, number: int) -> list[tuple[str, str]]:
    """Return the scenarios spec change *number* adds or modifies, as ``(capability, title)``.

    Read from the diff of every capability's spec in its pull request.  Changes the diff
    cannot place, or every scenario when GitHub withholds the diff, are found in the spec
    at the pull request's head.  A scenario a later change removed is still returned.  A
    failed GitHub read raises.
    """
    head: str | None = None

    async def spec_at_head(path: str) -> str:
        nonlocal head
        if head is None:
            commits = await github.get_merge_base(repo, number)
            if commits is None:
                raise FileNotFoundError(f"Pull request #{number} not found in {repo!r}")
            head = commits[1]
        return await _spec_at(repo, path, head) or ""

    scenarios: list[tuple[str, str]] = []
    for file in await github.get_pull_request_files(repo, number):
        match = _SPEC_PATH.fullmatch(file["filename"])
        if match is None or file["status"] == "removed":
            continue
        path = file["filename"]
        found: list[str | None]
        if file["patch"] is None:
            found = list(scenario_titles(await spec_at_head(path)))
        else:
            titles, unplaced = patch_scenarios(file["patch"])
            lines = (await spec_at_head(path)).split("\n") if unplaced else []
            found = [*titles, *(_scenario_containing(lines, at) for at in unplaced)]
        scenarios.extend((match.group(1), title) for title in dict.fromkeys(found) if title)
    return scenarios


def _check_capabilities(
    capabilities: Mapping[str, str | None], refusal: str = "Spec change refused"
) -> None:
    """Refuse with *refusal*, listing every malformed capability name and content at once."""
    problems: list[str] = []
    for name, spec in capabilities.items():
        if not _CAPABILITY_NAME.fullmatch(name):
            problems.append(f"Invalid capability name {name!r}")
        elif spec is not None:
            problems.extend(spec_problems(name, spec))
    if problems:
        raise ValueError(
            f"{refusal}; fix every problem and retry:\n"
            + "\n".join(f"- {problem}" for problem in problems)
        )


async def _write_capability(
    repo: str, branch: str, capability: str, spec: str | None, message: str
) -> None:
    """Make *capability*'s file on *branch* hold *spec*, deleting it when *spec* is ``None``.

    The file's sha is read immediately before each write, and a 409 from a branch
    that moved in between costs a fresh read and another attempt.
    """
    path = _spec_path(capability)
    for attempt in range(1, _MAX_WRITE_ATTEMPTS + 1):
        try:
            current, sha = await github.get_file(repo, path, branch=branch)
        except FileNotFoundError:
            current, sha = None, None
        try:
            if spec is None:
                if sha is not None:
                    await github.delete_file(repo, path, sha, message, branch=branch)
            elif sha is None:
                await github.create_file(repo, path, spec, message, branch=branch)
            elif current != spec:
                await github.update_file(repo, path, spec, sha, message, branch=branch)
            return
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 409:
                raise
            logger.warning(
                "spec write conflicted repo=%s path=%s branch=%s attempt=%d/%d",
                repo,
                path,
                branch,
                attempt,
                _MAX_WRITE_ATTEMPTS,
            )
    raise RuntimeError(
        f"Could not write {path} in {repo!r}: GitHub reported a conflict on "
        f"{_MAX_WRITE_ATTEMPTS} consecutive attempts, each against a freshly read version "
        f"of the file on branch {branch!r}. Something else is changing that file "
        "concurrently; retry once it settles."
    )


async def propose_spec_change(
    repo: str,
    title: str,
    why: str,
    capabilities: dict[str, str | None],
    author_request: bool = False,
) -> dict[str, Any]:
    """Open a pull request labelled ``spec-change`` that edits one or more capabilities.

    *author_request* marks a change the author asked for in conversation: its pull
    request is also labelled ``author-request``, which ranks its work high in the backlog.

    *capabilities* maps each capability name to its complete new ``spec.md`` content,
    or to ``None`` to remove the capability.  *why* becomes the pull request
    description.  Every capability is format-checked before anything is written.

    An issue labelled ``acceptance-tests`` is opened alongside it, for the spec change's
    acceptance tests to be written on its branch.

    Returns ``{"repo", "number", "url"}`` of the pull request, and
    ``"acceptance_tests_issue"``, the number of that issue, with ``"fault"`` when
    automerge could not be enabled on the pull request, saying why.
    """
    if not capabilities:
        raise ValueError("A spec change must add, edit or remove at least one capability")
    _check_capabilities(capabilities)
    repo = await _resolve_repo(repo)
    if not await uses_specs(repo):
        raise ValueError(
            _not_using_specs(repo)["message"] + " Spec changes need a repository that uses specs."
        )
    slug = re.sub(r"[^a-z0-9-]+", "", title.lower().replace(" ", "-")).strip("-")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    branch = f"spec-change/{slug}-{stamp}"

    async def commit() -> None:
        for name, spec in capabilities.items():
            await _write_capability(repo, branch, name, spec, f"spec: {title}")

    _, pr = await _open_pull_request(repo, branch, title=title, body=why, commit=commit)
    labels = [SPEC_CHANGE_LABEL, AUTHOR_REQUEST_LABEL] if author_request else [SPEC_CHANGE_LABEL]
    try:
        await github.add_labels(repo, pr["number"], labels)
    except httpx.HTTPError as exc:
        raise RuntimeError(
            f"Opened spec change #{pr['number']} ({pr['url']}) but could not label it "
            f"{', '.join(labels)} ({exc!r}). Add the labels by hand: until it has "
            f"{SPEC_CHANGE_LABEL!r}, the pull request is not listed against the capabilities "
            "it touches."
        ) from exc
    tests_issue = await _open_acceptance_tests_issue(repo, pr["number"], branch, capabilities)
    return {
        "repo": repo,
        "number": pr["number"],
        "url": pr["url"],
        "acceptance_tests_issue": tests_issue,
        **({"fault": pr["fault"]} if "fault" in pr else {}),
    }


async def _open_acceptance_tests_issue(
    repo: str, spec_change: int, branch: str, capabilities: Mapping[str, str | None]
) -> int:
    """Open the issue that writes spec change *spec_change*'s acceptance tests; return its number.

    Its reference block names every capability, so the issue ranks with its spec change.
    """
    names = ", ".join(capabilities)
    body = (
        f"Write the acceptance tests for spec change #{spec_change}, which touches {names}: "
        "one test per scenario, written from the spec against the public interface only, "
        "each marked expected to fail until the implementation makes it pass.\n\n"
        f"Commit them to the spec change's own branch, `{branch}`, so the spec and its "
        "acceptance tests merge together. The issues implementing the spec change wait for "
        "this one."
    )
    body = append_reference(body, SpecReference(spec_change, tuple(capabilities)))
    try:
        await github.ensure_label(repo, ACCEPTANCE_TESTS_LABEL, ACCEPTANCE_TESTS_COLOR)
    except httpx.HTTPError as exc:
        # GitHub creates a missing label when an issue is created with it.
        logger.warning(
            "could not ensure label %s in %s error=%r", ACCEPTANCE_TESTS_LABEL, repo, exc
        )
    try:
        issue = await github.create_issue(
            repo,
            f"Acceptance tests for spec change #{spec_change}",
            body,
            [ACCEPTANCE_TESTS_LABEL],
        )
    except httpx.HTTPError as exc:
        raise RuntimeError(
            f"Opened spec change #{spec_change} but could not open its acceptance-tests issue "
            f"({exc!r}). Open it by hand, labelled {ACCEPTANCE_TESTS_LABEL!r}, ending with the "
            f"reference block 'Spec change: #{spec_change}' and a 'Capability:' line for each "
            f"of {names}: until it exists, issues implementing the spec change do not wait for "
            "their tests."
        ) from exc
    number: int = issue["number"]
    return number


async def update_spec_change(
    repo: str,
    pr_number: int,
    why: str | None = None,
    capabilities: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    """Edit the open spec change *pr_number*.

    *capabilities* maps each capability name to its complete new ``spec.md`` content,
    or to ``None`` to remove the capability, on the pull request's branch; capabilities
    not named are left as they are.  *why*, when given, replaces the description.
    Refused once the pull request has merged or closed.

    Returns ``{"repo", "number", "url"}`` of the pull request.
    """
    if why is None and not capabilities:
        raise ValueError("Nothing to update: pass a new why, capabilities to change, or both")
    if capabilities:
        _check_capabilities(capabilities)
    repo = await _resolve_repo(repo)
    pull = await github.get_pull_request(repo, pr_number)
    if pull is None:
        raise FileNotFoundError(f"Pull request #{pr_number} not found in {repo!r}")
    if SPEC_CHANGE_LABEL not in pull["labels"]:
        raise ValueError(
            f"Pull request #{pr_number} in {repo!r} is not a spec change: it is not "
            f"labelled {SPEC_CHANGE_LABEL!r}."
        )
    if pull["state"] != "open":
        outcome = "merged" if pull["merged"] else "been closed"
        raise ValueError(
            f"Spec change #{pr_number} has {outcome} and can no longer be edited. "
            "Propose a new spec change instead."
        )
    for name, spec in (capabilities or {}).items():
        await _write_capability(repo, pull["head_ref"], name, spec, f"spec: {pull['title']}")
    if why is not None:
        if await github.update_issue(repo, pr_number, {"body": why}) is None:
            raise FileNotFoundError(f"Pull request #{pr_number} not found in {repo!r}")
    return {"repo": repo, "number": pr_number, "url": pull["url"]}


class SpecProgress(NamedTuple):
    """A spec repository's spec changes, each derived, and its open spec gaps by capability.

    ``landing_candidates`` pairs every spec change's entry with its pull request's
    description, which the entry itself does not carry.  ``references`` holds the
    reference block of every issue naming a spec change, by issue number, and
    ``facts`` the facts read for those issues, partial or empty when the read failed.
    ``scenario_results`` are those published for the default branch, ``None`` when
    there are none or, with ``scenario_results_failure`` naming the cause, when they
    could not be read.
    """

    spec_gaps: dict[str, int]
    landing_candidates: list[landing.SpecChangeCandidate]
    references: dict[int, SpecReference]
    facts: dict[int, IssueFacts]
    scenario_results: github.ScenarioResults | None = None
    scenario_results_failure: ActivityFailure | None = None


class PendingScenario(TypedDict):
    """A scenario a built spec change adds or modifies that does not pass yet."""

    capability: str
    scenario: str
    # failed, xfail or untested; None when no scenario results are published.
    result: str | None


def pending_scenarios(
    scenarios: list[tuple[str, str]], results: github.ScenarioResults | None
) -> list[PendingScenario]:
    """Return the *scenarios* that do not pass on the default branch, according to *results*.

    A scenario the results do not name is no longer specified, so nothing is pending on it.
    """
    pending: list[PendingScenario] = []
    for capability, scenario in scenarios:
        if results is None:
            result = None
        else:
            result = results["capabilities"].get(capability, {}).get(scenario)
            if result is None or result == SCENARIO_PASSED:
                continue
        pending.append({"capability": capability, "scenario": scenario, "result": result})
    return pending


def _all_pass(results: github.ScenarioResults | None) -> bool:
    return results is not None and all(
        result == SCENARIO_PASSED
        for titles in results["capabilities"].values()
        for result in titles.values()
    )


async def _hold_until_scenarios_pass(
    repo: str, entry: dict[str, Any], results: github.ScenarioResults | None
) -> None:
    """Hold built spec change *entry* in progress while a scenario it touches does not pass.

    When GitHub will not say which scenarios it touches, *entry* is unreadable instead.
    """
    try:
        scenarios = await spec_change_scenarios(repo, entry["spec_change"])
    except Exception as exc:
        logger.warning(
            "failed to read the scenarios of spec change repo=%s number=%s error=%r",
            repo,
            entry["spec_change"],
            exc,
        )
        mark_unreadable(entry["derived"], github.failure_from_exception(exc))
        return
    entry["pending_scenarios"] = pending_scenarios(scenarios, results)
    if entry["pending_scenarios"]:
        hold_in_progress(entry["derived"])


def scenario_view(
    results: github.ScenarioResults | None, failure: ActivityFailure | None = None
) -> dict[str, Any]:
    """Every scenario's result by capability, or why there are none.

    Returns ``{"published": True, "commit", "capabilities": {capability: {result:
    [scenario, ...]}}}`` with every result from ``passed``, ``xfail``, ``failed`` and
    ``untested`` present, or ``{"published": False, "message"}``, which also carries
    ``unavailable_cause`` when the results could not be read.
    """
    if failure is not None:
        return {
            "published": False,
            "unavailable_cause": failure,
            "message": (
                f"The {github.SCENARIO_RESULTS_CHECK!r} check run for the latest commit on "
                f"the default branch could not be read ({failure}), so no scenario has a "
                "result here."
            ),
        }
    if results is None:
        return {
            "published": False,
            "message": (
                f"No {github.SCENARIO_RESULTS_CHECK!r} check run is published for the latest "
                "commit on the default branch, so no scenario has a result yet."
            ),
        }
    capabilities: dict[str, dict[str, list[str]]] = {}
    for capability, titles in sorted(results["capabilities"].items()):
        view: dict[str, list[str]] = {result: [] for result in SCENARIO_RESULTS}
        for title, result in titles.items():
            view.setdefault(result, []).append(title)
        capabilities[capability] = view
    return {"published": True, "commit": results["commit"], "capabilities": capabilities}


def _spec_change_entry(
    pull: github.IssueSummary,
    numbers: list[int],
    facts: dict[int, IssueFacts],
    failure: ActivityFailure | None,
) -> dict[str, Any]:
    state: SpecChangeState = "merged" if pull["merged"] else pull["state"]
    pr = (
        {
            "number": pull["number"],
            "state": "open",
            "merged": False,
            "url": pull["url"],
            "created_at": pull["created_at"],
        }
        if state == "open"
        else None
    )
    reason = spec_change_dropped(state, numbers, facts)
    if pr is not None:
        warning: str | None = f"awaiting merge of PR #{pull['number']}"
    else:
        warning = None if numbers or reason else "no issues name this spec change"
    entry: dict[str, Any] = {
        "spec_change": pull["number"],
        "title": pull["title"],
        "url": pull["url"],
        "state": state,
        "pr": pr,
        "warning": warning,
        "dropped": reason is not None,
        "derived": derive_spec_change(state, pull["updated_at"], numbers, facts, failure=failure),
        "pending_scenarios": [],
    }
    if reason is not None:
        entry["reason"] = reason
    return entry


SPEC_CHANGE_ONLY_STATUSES: frozenset[str] = frozenset({"none", "unreadable"})


def spec_change_status(change: dict[str, Any]) -> str:
    """The status a spec change is counted under: its derived status, or why it has none.

    ``none`` is a spec change no issue names; ``unreadable`` one whose issues could
    not be read.
    """
    derived = change["derived"]
    if derived["status"] is not None:
        return str(derived["status"])
    return "unreadable" if derived["source"] == "unavailable" else "none"


async def read_spec_progress(repo: str) -> SpecProgress:
    """Derive every spec change in *repo* and count its open spec gaps by capability.

    One listing of the repository's issues and pull requests supplies the pull
    requests labelled ``spec-change``, the issues whose reference block names
    each one, and the open issues labelled ``spec-gap``; the named issues' facts
    then come in one batch.  A spec-gap issue without a reference block names no
    capability and is not counted.  Nothing is written.

    A spec change whose issues are all done is held in progress while a scenario
    it adds or modifies does not pass in the scenario results published for the
    default branch, or no results are published; its ``pending_scenarios`` name
    each.  A spec change is only diffed when some scenario does not pass, and one
    GitHub will not diff is unreadable.  When the scenario results themselves
    cannot be read, every spec change whose issues are all done is unreadable:
    the rest are derived and counted all the same.
    """
    items = await github.list_all_issues(repo)
    naming: dict[int, list[int]] = {}
    references: dict[int, SpecReference] = {}
    spec_gaps: dict[str, int] = {}
    for item in items:
        if item["is_pull_request"]:
            continue
        ref = parse_reference(item["body"])
        if ref is None:
            continue
        if ref.spec_change is not None:
            references[item["number"]] = ref
            naming.setdefault(ref.spec_change, []).append(item["number"])
        elif item["state"] == "open" and SPEC_GAP_LABEL in item["labels"]:
            for name in ref.capabilities:
                spec_gaps[name] = spec_gaps.get(name, 0) + 1

    pulls = sorted(
        (item for item in items if item["is_pull_request"] and SPEC_CHANGE_LABEL in item["labels"]),
        key=lambda item: item["number"],
    )
    numbers = sorted({n for pull in pulls for n in naming.get(pull["number"], [])})
    facts: dict[int, IssueFacts] = {}
    failure: ActivityFailure | None = None
    try:
        activity = await github.get_issue_activity(repo, numbers)
        facts, failure = activity["facts"], activity["failure"]
    except Exception as exc:
        logger.warning(
            "failed to fetch issue activity for repo=%s error=%r; spec changes not derived",
            repo,
            exc,
        )
        failure = "transient"
    candidates = [
        landing.SpecChangeCandidate(
            pull["body"],
            _spec_change_entry(pull, sorted(naming.get(pull["number"], [])), facts, failure),
        )
        for pull in pulls
    ]
    try:
        results = await github.get_scenario_results(repo)
    except Exception as exc:
        # A token without the Checks permission is refused this read on a private
        # repository alone; that must not cost the spec changes it does not decide.
        logger.warning(
            "failed to read the scenario results repo=%s error=%r; built spec changes unreadable",
            repo,
            exc,
        )
        cause = github.failure_from_exception(exc)
        for candidate in candidates:
            if candidate.entry["derived"]["status"] == "done":
                mark_unreadable(candidate.entry["derived"], cause)
        return SpecProgress(
            dict(sorted(spec_gaps.items())), candidates, references, facts, None, cause
        )
    if not _all_pass(results):
        await asyncio.gather(
            *(
                _hold_until_scenarios_pass(repo, candidate.entry, results)
                for candidate in candidates
                if candidate.entry["derived"]["status"] == "done"
            )
        )
    return SpecProgress(dict(sorted(spec_gaps.items())), candidates, references, facts, results)


async def list_spec_changes(repo: str, include_inactive: bool = False) -> list[dict[str, Any]]:
    """Return every spec change in *repo* with its ``derived`` block, oldest first.

    Each entry carries ``spec_change`` (its pull request number), ``title``, ``url``,
    ``state`` (``open``, ``merged`` or ``closed``), ``pr`` (the open pull request the
    change awaits, ``None`` once it has merged or closed), ``warning``, ``dropped``,
    ``pending_scenarios`` (those holding a built change in progress, see
    :func:`read_spec_progress`) and, when dropped, its ``reason``.  Its issues are
    those whose reference block names it.  Dropped spec changes are excluded unless
    ``include_inactive`` is true.
    """
    repo = await _resolve_repo(repo)
    if not await uses_specs(repo):
        raise ValueError(
            _not_using_specs(repo)["message"]
            + " Its work is tracked in requirement files: use list_requirements."
        )
    progress = await read_spec_progress(repo)
    await landing.notify_landed(repo, progress.landing_candidates)
    return [
        candidate.entry
        for candidate in progress.landing_candidates
        if include_inactive or not candidate.entry["dropped"]
    ]

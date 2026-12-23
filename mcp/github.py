"""GitHub API client — module-level async functions using server-side PAT."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import functools
import json
import logging
import re
import ssl
import weakref
from collections.abc import Callable, Iterator
from typing import Any, Literal, TypedDict, cast
from urllib.parse import quote

import httpx

from derive import ActivityFailure, BlockerFacts, CheckFacts, IssueFacts, PullFacts, landed
from settings import settings

logger = logging.getLogger(__name__)

_BASE_URL = "https://api.github.com"
_ERROR_BODY_CHARS = 500

# Lachesis posts with the author's token, so its comments come from the author's
# account; this hidden marker tells them apart from the author's own.
AUTOMATED_MARKER = "<!-- lachesis:automated -->"


@functools.cache
def _tls() -> ssl.SSLContext:
    """The SSL context every client shares: building one per client cost most of a
    dashboard read's CPU.
    """
    return httpx.create_ssl_context()


def _client(timeout: float = 10.0) -> httpx.AsyncClient:
    """A client for the GitHub API. GitHub answers a moved or renamed repository's old
    name with a redirect to its new one, so redirects are followed.
    """
    return httpx.AsyncClient(timeout=timeout, verify=_tls(), follow_redirects=True)


def _headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.github_pat}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2026-03-10",
    }


async def list_files(repo: str, path: str, *, branch: str | None = None) -> list[dict[str, Any]]:
    """List files at *path* in *repo*. Returns ``[]`` on 404.

    Pass *branch* to target a specific branch; defaults to the repo's default branch.
    If *path* resolves to a single file rather than a directory, returns a
    one-element list (GitHub Contents API returns a dict in that case).
    """
    params = {"ref": branch} if branch else {}
    async with _client() as http:
        resp = await http.get(
            f"{_BASE_URL}/repos/{repo}/contents/{path}",
            headers=_headers(),
            params=params,
        )
    if resp.status_code == 404:
        logger.warning("github.list_files 404 repo=%s path=%s", repo, path)
        return []
    if not resp.is_success:
        logger.warning(
            "github.list_files failed repo=%s path=%s status=%s",
            repo,
            path,
            resp.status_code,
        )
    resp.raise_for_status()
    data = resp.json()
    return data if isinstance(data, list) else [data]


async def get_file(repo: str, path: str, *, branch: str | None = None) -> tuple[str, str]:
    """Return ``(decoded_content, sha)`` for *path*. Raises :class:`FileNotFoundError` on 404.

    Pass *branch* to target a specific branch; defaults to the repo's default branch.
    """
    params = {"ref": branch} if branch else {}
    async with _client() as http:
        resp = await http.get(
            f"{_BASE_URL}/repos/{repo}/contents/{path}",
            headers=_headers(),
            params=params,
        )
    if resp.status_code == 404:
        raise FileNotFoundError(f"{path!r} not found in {repo!r}")
    if not resp.is_success:
        logger.warning(
            "github.get_file failed repo=%s path=%s status=%s",
            repo,
            path,
            resp.status_code,
        )
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, list):
        raise ValueError(f"{path!r} is a directory in {repo!r}, not a file")
    raw = data.get("content")
    if raw is None:
        raise ValueError(
            f"{path!r} in {repo!r} has no inline content "
            "(may be a submodule, symlink, or file >1 MB)"
        )
    content = base64.b64decode(raw).decode("utf-8")
    return content, data["sha"]


async def get_contents(
    repo: str, path: str, *, ref: str | None = None
) -> dict[str, Any] | list[dict[str, Any]] | None:
    """Return the Contents API response for *path* at *ref*, or ``None`` on 404.

    A directory yields a list of entries, a file a dict whose ``content`` is only
    inline up to 1 MB. An empty *path* is the repository root.
    """
    params = {"ref": ref} if ref else {}
    async with _client() as http:
        resp = await http.get(
            f"{_BASE_URL}/repos/{repo}/contents/{quote(path)}",
            headers=_headers(),
            params=params,
        )
    if resp.status_code == 404:
        return None
    if not resp.is_success:
        logger.warning(
            "github.get_contents failed repo=%s path=%s status=%s",
            repo,
            path,
            resp.status_code,
        )
    resp.raise_for_status()
    return resp.json()  # type: ignore[no-any-return]


async def get_raw_file(repo: str, path: str, *, ref: str | None = None) -> bytes:
    """Return the bytes of the file at *path*, including files too large to inline."""
    params = {"ref": ref} if ref else {}
    async with _client(timeout=30.0) as http:
        resp = await http.get(
            f"{_BASE_URL}/repos/{repo}/contents/{quote(path)}",
            headers={**_headers(), "Accept": "application/vnd.github.raw+json"},
            params=params,
        )
    if resp.status_code == 404:
        raise FileNotFoundError(f"{path!r} not found in {repo!r}")
    if not resp.is_success:
        logger.warning(
            "github.get_raw_file failed repo=%s path=%s status=%s",
            repo,
            path,
            resp.status_code,
        )
    resp.raise_for_status()
    return resp.content


async def create_file(
    repo: str, path: str, content: str, message: str, *, branch: str | None = None
) -> dict[str, Any]:
    """Create a new file at *path* in *repo*. Returns the raw GitHub Contents API response.

    Pass *branch* to target a specific branch; defaults to the repo's default branch.
    """
    encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
    payload: dict[str, Any] = {"message": message, "content": encoded}
    if branch:
        payload["branch"] = branch
    async with _client() as http:
        resp = await http.put(
            f"{_BASE_URL}/repos/{repo}/contents/{path}",
            headers=_headers(),
            json=payload,
        )
    # 409 is handled by the caller (branch-protection fallback); skip the warning
    if not resp.is_success and resp.status_code != 409:
        logger.warning(
            "github.create_file failed repo=%s path=%s status=%s",
            repo,
            path,
            resp.status_code,
        )
    resp.raise_for_status()  # propagates 409 to caller as HTTPStatusError
    return resp.json()  # type: ignore[no-any-return]


async def get_branch_sha(repo: str, branch: str) -> str:
    """Return the HEAD SHA of *branch*. Raises :class:`FileNotFoundError` on 404."""
    async with _client() as http:
        resp = await http.get(
            f"{_BASE_URL}/repos/{repo}/git/ref/heads/{branch}",
            headers=_headers(),
        )
    if resp.status_code == 404:
        raise FileNotFoundError(f"Branch {branch!r} not found in {repo!r}")
    if not resp.is_success:
        logger.warning(
            "github.get_branch_sha failed repo=%s branch=%s status=%s",
            repo,
            branch,
            resp.status_code,
        )
    resp.raise_for_status()
    data = resp.json()
    return data["object"]["sha"]  # type: ignore[no-any-return]


async def create_branch(repo: str, branch_name: str, sha: str) -> None:
    """Create a new branch pointing at *sha*."""
    async with _client() as http:
        resp = await http.post(
            f"{_BASE_URL}/repos/{repo}/git/refs",
            headers=_headers(),
            json={"ref": f"refs/heads/{branch_name}", "sha": sha},
        )
    if not resp.is_success:
        logger.warning(
            "github.create_branch failed repo=%s branch=%s status=%s",
            repo,
            branch_name,
            resp.status_code,
        )
    resp.raise_for_status()


async def create_pull_request(
    repo: str, title: str, body: str, head: str, base: str
) -> dict[str, Any]:
    """Create a pull request and return ``{number, url, node_id, created_at}``."""
    async with _client() as http:
        resp = await http.post(
            f"{_BASE_URL}/repos/{repo}/pulls",
            headers=_headers(),
            json={"title": title, "body": body, "head": head, "base": base},
        )
    if not resp.is_success:
        logger.warning(
            "github.create_pull_request failed repo=%s head=%s status=%s",
            repo,
            head,
            resp.status_code,
        )
    resp.raise_for_status()
    data = resp.json()
    return {
        "number": data["number"],
        "url": data["html_url"],
        "node_id": data["node_id"],
        "created_at": data.get("created_at"),
    }


async def get_pull_request(repo: str, pr_number: int) -> dict[str, Any] | None:
    """Return pull request fields for *pr_number*, or ``None`` on 404.

    Returned keys: ``number``, ``title``, ``url``, ``state`` (``"open"``/``"closed"``),
    ``merged``, ``merged_at``, ``mergeable``, ``mergeable_state``, ``head_ref``,
    ``base_ref``, ``draft``, ``labels`` (list of names).

    ``mergeable`` and ``mergeable_state`` are null until GitHub finishes computing
    mergeability in the background, so a null there means "not known yet", not "blocked".
    """
    async with _client() as http:
        resp = await http.get(
            f"{_BASE_URL}/repos/{repo}/pulls/{pr_number}",
            headers=_headers(),
        )
    if resp.status_code == 404:
        logger.debug("github.get_pull_request 404 repo=%s pr=%s", repo, pr_number)
        return None
    if not resp.is_success:
        logger.warning(
            "github.get_pull_request failed repo=%s pr=%s status=%s",
            repo,
            pr_number,
            resp.status_code,
        )
    resp.raise_for_status()
    data = resp.json()
    return {
        "number": data["number"],
        "title": data["title"],
        "url": data["html_url"],
        "state": data["state"],  # "open" | "closed"
        "merged": data["merged"],
        "merged_at": data.get("merged_at"),
        "mergeable": data.get("mergeable"),
        "mergeable_state": data.get("mergeable_state"),
        "head_ref": data["head"]["ref"],
        "base_ref": data["base"]["ref"],
        "draft": data["draft"],
        "labels": [lb["name"] for lb in data.get("labels", [])],
    }


async def _list_open_prs(repo: str) -> list[dict[str, Any]]:
    """Return raw PR objects for all open PRs in *repo* (up to 100)."""
    async with _client() as http:
        resp = await http.get(
            f"{_BASE_URL}/repos/{repo}/pulls",
            headers=_headers(),
            params={"state": "open", "per_page": 100},
        )
    if not resp.is_success:
        logger.warning("github._list_open_prs failed repo=%s status=%s", repo, resp.status_code)
        resp.raise_for_status()
    return resp.json()  # type: ignore[no-any-return]


async def list_open_issues(repo: str) -> list[dict[str, Any]]:
    """Return the open issues ascending by number.

    Each is ``{"number": int, "title": str, "labels": [str], "body": str,
    "created_at": str}``, ``created_at`` being GitHub's ISO 8601 timestamp.

    The /issues endpoint also returns pull requests; those are filtered out, as is
    anything not open whatever the query asked for.
    """
    async with _client() as http:
        resp = await http.get(
            f"{_BASE_URL}/repos/{repo}/issues",
            headers=_headers(),
            params={"state": "open", "per_page": 100},
        )
    if not resp.is_success:
        logger.warning("github.list_open_issues failed repo=%s status=%s", repo, resp.status_code)
        resp.raise_for_status()
    issues = [
        item for item in resp.json() if "pull_request" not in item and item["state"] == "open"
    ]
    return sorted(
        (
            {
                "number": i["number"],
                "title": i["title"],
                "labels": [lb["name"] for lb in i.get("labels", [])],
                "body": i.get("body") or "",
                "created_at": i["created_at"],
            }
            for i in issues
        ),
        key=lambda i: int(i["number"]),
    )


class IssueSummary(TypedDict):
    """One issue or pull request as the /issues listing reports it."""

    number: int
    title: str
    url: str
    body: str
    state: Literal["open", "closed"]
    labels: list[str]
    is_pull_request: bool
    merged: bool
    created_at: str | None
    updated_at: str | None
    closed_at: str | None
    state_reason: str | None


_ISSUES_PAGE_SIZE = 100

# A repository's whole history runs to tens of pages, and fetched one after another each
# costs a round trip: listing every registered repository that way took next_issue past a
# minute. GitHub pages this listing by cursor, so its Link header never names the last
# page; the newest item's number bounds how many there are, as issues and pull requests
# share one sequence. At most this many listing requests are in flight at once, across
# every listing, well inside GitHub's limit on concurrent requests.
_ISSUES_REQUESTS_IN_FLIGHT = 16
# A bound past this many pages is not trusted; the rest are followed one by one.
_ISSUES_MAX_SPECULATIVE_PAGES = 50

_listing_gates: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


def _listing_gate() -> asyncio.Semaphore:
    """The running loop's cap on listing requests in flight."""
    loop = asyncio.get_running_loop()
    gate = _listing_gates.get(loop)
    if gate is None:
        gate = _listing_gates[loop] = asyncio.Semaphore(_ISSUES_REQUESTS_IN_FLIGHT)
    return gate


def _listed(item: dict[str, Any]) -> dict[str, Any]:
    """The fields of one listing item that :class:`IssueSummary` reports."""
    return {
        "number": item["number"],
        "title": item["title"],
        "url": item["html_url"],
        "body": item.get("body") or "",
        "state": item["state"],
        "labels": [lb["name"] for lb in item.get("labels", [])],
        "is_pull_request": "pull_request" in item,
        "merged": bool((item.get("pull_request") or {}).get("merged_at")),
        "created_at": item.get("created_at"),
        "updated_at": item.get("updated_at"),
        "closed_at": item.get("closed_at"),
        "state_reason": item.get("state_reason"),
    }


def _page_bound(batch: list[dict[str, Any]]) -> int:
    """How many pages the listing whose first page is *batch* can run to: the highest
    number on it, a page per hundred. It only overshoots, by the numbers of deleted issues
    and discussions; an issue transferred in can make it short, which the caller follows."""
    highest = max((int(item.get("number") or 0) for item in batch), default=0)
    return min(-(-highest // _ISSUES_PAGE_SIZE), _ISSUES_MAX_SPECULATIVE_PAGES)


# The last answer to each listing page, sent back to GitHub as If-None-Match. A 304 does
# not count against the hourly request limit, so re-reading a whole history costs only the
# pages that changed. Only what a listing reports is kept; a restart reads afresh.
_listing_pages: dict[tuple[str, int], tuple[str, list[dict[str, Any]]]] = {}

# What GitHub says about a refusal, to tell the hourly limit from the concurrency one.
_LIMIT_HEADERS = tuple(f"x-ratelimit-{name}" for name in ("resource", "remaining", "reset")) + (
    "retry-after",
)

_shared_listings: contextvars.ContextVar[dict[str, asyncio.Task[list[IssueSummary]]] | None] = (
    contextvars.ContextVar("_shared_listings", default=None)
)


@contextlib.contextmanager
def sharing_listings() -> Iterator[None]:
    """Within the block, and the tasks it starts, list each repository once.

    A tool that reads several things derived from whole listings (next_issue reads the
    route's closed issues and the audits' merges) otherwise lists every repository more
    than once in one call. Each caller still gets a copy of its own. A listing still
    running when the block ends, its callers cut short, is cancelled: nobody can await it
    any more, and it would hold the listing gate against the next call.
    """
    shared: dict[str, asyncio.Task[list[IssueSummary]]] = {}
    token = _shared_listings.set(shared)
    try:
        yield
    finally:
        for task in shared.values():
            if not task.done():
                task.cancel()
        _shared_listings.reset(token)


async def list_all_issues(repo: str) -> list[IssueSummary]:
    """Return every issue and pull request in *repo*, open or closed, following every page.

    Inside :func:`sharing_listings`, one listing serves every caller asking for *repo*.
    """
    shared = _shared_listings.get()
    if shared is None:
        return await _list_all_issues(repo)
    task = shared.get(repo.lower())
    if task is None:
        task = shared[repo.lower()] = asyncio.ensure_future(_list_all_issues(repo))
    listing = await asyncio.shield(task)
    return [{**item, "labels": list(item["labels"])} for item in listing]


async def _list_all_issues(repo: str) -> list[IssueSummary]:
    """Return every issue and pull request in *repo*, open or closed, following every page.

    One listing answers questions about a whole repository that would otherwise cost a
    request per issue.  ``merged`` is only ever true for a pull request.

    After the first page, the pages up to the bound its newest number gives are fetched
    together and read in page order up to the first short one, as a walk page by page
    would read them; when the last of them is still full, the rest are followed one by
    one until a short page.
    """
    items: list[dict[str, Any]] = []
    gate = _listing_gate()
    async with _client() as http:

        async def fetch(page: int) -> list[dict[str, Any]]:
            key = (repo.lower(), page)
            cached = _listing_pages.get(key)
            headers = _headers()
            if cached:
                headers["If-None-Match"] = cached[0]
            async with gate:
                resp = await http.get(
                    f"{_BASE_URL}/repos/{repo}/issues",
                    headers=headers,
                    params={"state": "all", "per_page": _ISSUES_PAGE_SIZE, "page": page},
                )
            if cached and resp.status_code == 304:
                return cached[1]
            if not resp.is_success:
                logger.warning(
                    "github.list_all_issues failed repo=%s page=%s status=%s %s body=%s",
                    repo,
                    page,
                    resp.status_code,
                    " ".join(f"{h}={resp.headers.get(h)}" for h in _LIMIT_HEADERS),
                    resp.text[:_ERROR_BODY_CHARS],
                )
                resp.raise_for_status()
            batch = [_listed(item) for item in resp.json()]
            if etag := resp.headers.get("etag"):
                _listing_pages[key] = (etag, batch)
            return batch

        batch = await fetch(1)
        items.extend(batch)
        page = 1
        bound = _page_bound(batch) if len(batch) >= _ISSUES_PAGE_SIZE else 1
        if bound > 1:
            # Every page settles before the client closes. They are read as a walk would
            # read them: a failure raises, and nothing past the first short page counts.
            pages = await asyncio.gather(
                *(fetch(n) for n in range(2, bound + 1)), return_exceptions=True
            )
            for result in pages:
                if isinstance(result, BaseException):
                    raise result
                page += 1
                batch = result
                items.extend(batch)
                if len(batch) < _ISSUES_PAGE_SIZE:
                    break
        while len(batch) >= _ISSUES_PAGE_SIZE:
            page += 1
            batch = await fetch(page)
            items.extend(batch)
    # Copies: a caller may change what it gets, and the cached pages must not change.
    return [cast(IssueSummary, {**item, "labels": list(item["labels"])}) for item in items]


async def find_open_pr(repo: str, head_prefix: str) -> dict[str, Any] | None:
    """Return the first open PR whose head branch starts with *head_prefix*.

    Returns ``{"branch": str, "pr_number": int, "pr_url": str, "created_at": str | None}``,
    or ``None`` when no open PR matches.  An HTTP failure propagates rather than reading
    as ``None``: a lookup that could not run is not the same fact as a requirement that
    has no PR.
    """
    try:
        for pr in await _list_open_prs(repo):
            if pr["head"]["ref"].startswith(head_prefix):
                return {
                    "branch": pr["head"]["ref"],
                    "pr_url": pr["html_url"],
                    "pr_number": pr["number"],
                    "created_at": pr.get("created_at"),
                }
    except (KeyError, TypeError) as exc:
        logger.warning("github.find_open_pr unexpected response shape repo=%s error=%r", repo, exc)
    return None


async def list_lachesis_prs(repo: str) -> list[dict[str, Any]]:
    """Return all open PRs whose head branch starts with 'lachesis/'.

    Returns list of {"branch": str, "pr_number": int, "pr_url": str, "created_at": str | None,
    "automerge_enabled": bool}.

    ``created_at`` is read leniently: a payload that omits it still reports its PR,
    since the surrounding ``except KeyError`` would otherwise discard every PR in the
    repo over one missing timestamp.  An HTTP failure, by contrast, propagates rather
    than reading as an empty list: a lookup that could not run is not the same fact as
    a repo with no Lachesis pull requests.
    """
    result: list[dict[str, Any]] = []
    try:
        for pr in await _list_open_prs(repo):
            ref = pr["head"]["ref"]
            if ref.startswith("lachesis/"):
                result.append(
                    {
                        "branch": ref,
                        "pr_url": pr["html_url"],
                        "pr_number": pr["number"],
                        "created_at": pr.get("created_at"),
                        "automerge_enabled": pr.get("auto_merge") is not None,
                    }
                )
    except (KeyError, TypeError) as exc:
        logger.warning(
            "github.list_lachesis_prs unexpected response shape repo=%s error=%r", repo, exc
        )
    return result


async def list_labelled_prs(repo: str, label: str) -> list[dict[str, Any]]:
    """Return ``[{"number": int, "title": str, "url": str}, ...]`` for open PRs labelled *label*."""
    return [
        {"number": pr["number"], "title": pr["title"], "url": pr["html_url"]}
        for pr in await _list_open_prs(repo)
        if any(lb["name"] == label for lb in pr.get("labels", []))
    ]


class PullRequestFile(TypedDict):
    """One file a pull request changes, as its "Files changed" tab shows it."""

    filename: str
    previous_filename: str | None
    status: str
    # None when GitHub withholds the diff, as it does for a very large one.
    patch: str | None


async def get_pull_request_files(repo: str, pr_number: int) -> list[PullRequestFile]:
    """Return the files changed by *pr_number* (up to 100)."""
    async with _client() as http:
        resp = await http.get(
            f"{_BASE_URL}/repos/{repo}/pulls/{pr_number}/files",
            headers=_headers(),
            params={"per_page": 100},
        )
    if not resp.is_success:
        logger.warning(
            "github.get_pull_request_files failed repo=%s pr=%s status=%s",
            repo,
            pr_number,
            resp.status_code,
        )
        resp.raise_for_status()
    return [
        {
            "filename": f["filename"],
            "previous_filename": f.get("previous_filename"),
            "status": f.get("status", "modified"),
            "patch": f.get("patch"),
        }
        for f in resp.json()
    ]


async def list_pull_request_files(repo: str, pr_number: int) -> list[str]:
    """Return the paths of the files changed by *pr_number* (up to 100).

    A renamed file contributes both its old and new path.
    """
    return [
        path
        for f in await get_pull_request_files(repo, pr_number)
        for path in (f["filename"], f["previous_filename"])
        if path is not None
    ]


async def get_merge_base(repo: str, pr_number: int) -> tuple[str, str] | None:
    """Return *pr_number*'s merge base and head commits, or ``None`` on 404.

    The pair spans the pull request's own change, as its "Files changed" tab shows
    it, whether it is open or merged and however it was merged.
    """
    async with _client() as http:
        resp = await http.get(f"{_BASE_URL}/repos/{repo}/pulls/{pr_number}", headers=_headers())
        if resp.status_code == 404:
            logger.debug("github.get_merge_base 404 repo=%s pr=%s", repo, pr_number)
            return None
        _raise_for_merge_base(resp, repo, pr_number)
        pull = resp.json()
        head = str(pull["head"]["sha"])
        resp = await http.get(
            f"{_BASE_URL}/repos/{repo}/compare/{pull['base']['sha']}...{head}",
            headers=_headers(),
        )
        _raise_for_merge_base(resp, repo, pr_number)
    return str(resp.json()["merge_base_commit"]["sha"]), head


def _raise_for_merge_base(resp: httpx.Response, repo: str, pr_number: int) -> None:
    if not resp.is_success:
        logger.warning(
            "github.get_merge_base failed repo=%s pr=%s status=%s",
            repo,
            pr_number,
            resp.status_code,
        )
        resp.raise_for_status()


async def update_file(
    repo: str, path: str, content: str, sha: str, message: str, *, branch: str | None = None
) -> dict[str, Any]:
    """Update an existing file at *path* (requires current *sha*).

    Pass *branch* to target a specific branch; defaults to the repo's default branch.
    Returns the raw GitHub Contents API response.
    """
    encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
    payload: dict[str, Any] = {"message": message, "content": encoded, "sha": sha}
    if branch:
        payload["branch"] = branch
    async with _client() as http:
        resp = await http.put(
            f"{_BASE_URL}/repos/{repo}/contents/{path}",
            headers=_headers(),
            json=payload,
        )
    if not resp.is_success:
        logger.warning(
            "github.update_file failed repo=%s path=%s status=%s body=%s",
            repo,
            path,
            resp.status_code,
            resp.text[:_ERROR_BODY_CHARS],
        )
    resp.raise_for_status()
    return resp.json()  # type: ignore[no-any-return]


async def delete_file(
    repo: str, path: str, sha: str, message: str, *, branch: str | None = None
) -> None:
    """Delete the file at *path* (requires current *sha*).

    Pass *branch* to target a specific branch; defaults to the repo's default branch.
    """
    payload: dict[str, Any] = {"message": message, "sha": sha}
    if branch:
        payload["branch"] = branch
    async with _client() as http:
        resp = await http.request(
            "DELETE",
            f"{_BASE_URL}/repos/{repo}/contents/{path}",
            headers=_headers(),
            json=payload,
        )
    if not resp.is_success:
        logger.warning(
            "github.delete_file failed repo=%s path=%s status=%s body=%s",
            repo,
            path,
            resp.status_code,
            resp.text[:_ERROR_BODY_CHARS],
        )
    resp.raise_for_status()


async def create_issue(
    repo: str, title: str, body: str, labels: list[str] | None = None
) -> dict[str, Any]:
    """Create an issue and return ``{number, title, url}``."""
    payload: dict[str, Any] = {"title": title, "body": body}
    if labels:
        payload["labels"] = labels
    async with _client() as http:
        resp = await http.post(
            f"{_BASE_URL}/repos/{repo}/issues",
            headers=_headers(),
            json=payload,
        )
    if not resp.is_success:
        logger.warning(
            "github.create_issue failed repo=%s status=%s",
            repo,
            resp.status_code,
        )
    resp.raise_for_status()
    data = resp.json()
    return {
        "number": data["number"],
        "id": data["id"],
        "title": data["title"],
        "url": data["html_url"],
        "node_id": data["node_id"],
    }


async def get_token_login() -> str:
    """Return the login of the account the server's token belongs to: the author's."""
    async with _client() as http:
        resp = await http.get(f"{_BASE_URL}/user", headers=_headers())
    if not resp.is_success:
        logger.warning("github.get_token_login failed status=%s", resp.status_code)
    resp.raise_for_status()
    return resp.json()["login"]


async def get_issue(repo: str, issue_number: int) -> dict[str, Any] | None:
    """Return issue fields for *issue_number*, or ``None`` on 404.

    Returned keys: ``number``, ``id``, ``title``, ``state`` (``"open"``/``"closed"``),
    ``body``, ``assignees`` (list of logins), ``labels`` (list of names),
    ``linked_pr`` (html_url of the linked PR or ``None``), ``url``.
    """
    async with _client() as http:
        resp = await http.get(
            f"{_BASE_URL}/repos/{repo}/issues/{issue_number}",
            headers=_headers(),
        )
    if resp.status_code == 404:
        return None
    if not resp.is_success:
        logger.warning(
            "github.get_issue failed repo=%s issue=%s status=%s",
            repo,
            issue_number,
            resp.status_code,
        )
    resp.raise_for_status()
    data = resp.json()
    return {
        "number": data["number"],
        "id": data["id"],
        "title": data["title"],
        "state": data["state"],  # "open" | "closed"
        "body": data.get("body") or "",
        "assignees": [a["login"] for a in data.get("assignees", [])],
        "labels": [lb["name"] for lb in data.get("labels", [])],
        "linked_pr": data.get("pull_request", {}).get("html_url"),
        "url": data["html_url"],
    }


async def update_issue(
    repo: str, issue_number: int, fields: dict[str, Any]
) -> dict[str, Any] | None:
    """PATCH an issue's title, body, and/or state. Returns None on 404.

    Accepted keys in *fields*: ``title``, ``body``, ``state`` (``"open"`` or ``"closed"``).
    Returned keys: ``number``, ``title``, ``url``.
    """
    async with _client() as http:
        resp = await http.patch(
            f"{_BASE_URL}/repos/{repo}/issues/{issue_number}",
            headers=_headers(),
            json=fields,
        )
    if resp.status_code == 404:
        return None
    if not resp.is_success:
        logger.warning(
            "github.update_issue failed repo=%s issue=%s status=%s",
            repo,
            issue_number,
            resp.status_code,
        )
    resp.raise_for_status()
    data = resp.json()
    return {
        "number": data["number"],
        "title": data["title"],
        "url": data["html_url"],
    }


async def list_issue_comments(repo: str, issue_number: int) -> list[dict[str, Any]] | None:
    """Return the comments on an issue or pull request oldest first, or ``None`` on 404.

    Each comment has ``author`` (login), ``created_at``, ``body`` and ``url``.
    """
    items: list[dict[str, Any]] = []
    async with _client() as http:
        page = 1
        while True:
            resp = await http.get(
                f"{_BASE_URL}/repos/{repo}/issues/{issue_number}/comments",
                headers=_headers(),
                params={"per_page": _ISSUES_PAGE_SIZE, "page": page},
            )
            if resp.status_code == 404:
                return None
            if not resp.is_success:
                logger.warning(
                    "github.list_issue_comments failed repo=%s issue=%s page=%s status=%s",
                    repo,
                    issue_number,
                    page,
                    resp.status_code,
                )
                resp.raise_for_status()
            batch = resp.json()
            items.extend(batch)
            if len(batch) < _ISSUES_PAGE_SIZE:
                break
            page += 1
    return [
        {
            "author": (item.get("user") or {}).get("login"),
            "created_at": item["created_at"],
            "body": item.get("body") or "",
            "url": item["html_url"],
        }
        for item in items
    ]


async def create_issue_comment(
    repo: str, issue_number: int, body: str, *, automated: bool = True
) -> str | None:
    """Post *body* as a comment on an issue or pull request; return its URL, or ``None`` on 404.

    An *automated* comment ends with ``AUTOMATED_MARKER``; only the author's own
    words, posted for them as written, are not.
    """
    if automated:
        body = f"{body}\n\n{AUTOMATED_MARKER}"
    async with _client() as http:
        resp = await http.post(
            f"{_BASE_URL}/repos/{repo}/issues/{issue_number}/comments",
            headers=_headers(),
            json={"body": body},
        )
    if resp.status_code == 404:
        return None
    if not resp.is_success:
        logger.warning(
            "github.create_issue_comment failed repo=%s issue=%s status=%s",
            repo,
            issue_number,
            resp.status_code,
        )
    resp.raise_for_status()
    return resp.json()["html_url"]


async def add_labels(repo: str, issue_number: int, labels: list[str]) -> None:
    """Add *labels* to an issue or pull request, keeping the labels it already has."""
    async with _client() as http:
        resp = await http.post(
            f"{_BASE_URL}/repos/{repo}/issues/{issue_number}/labels",
            headers=_headers(),
            json={"labels": labels},
        )
    if not resp.is_success:
        logger.warning(
            "github.add_labels failed repo=%s issue=%s status=%s",
            repo,
            issue_number,
            resp.status_code,
        )
    resp.raise_for_status()


async def remove_label(repo: str, issue_number: int, name: str) -> None:
    """Remove the label *name* from an issue or pull request; a label already gone is fine."""
    async with _client() as http:
        resp = await http.delete(
            f"{_BASE_URL}/repos/{repo}/issues/{issue_number}/labels/{quote(name, safe='')}",
            headers=_headers(),
        )
    if resp.status_code == 404:
        return
    if not resp.is_success:
        logger.warning(
            "github.remove_label failed repo=%s issue=%s label=%s status=%s",
            repo,
            issue_number,
            name,
            resp.status_code,
        )
    resp.raise_for_status()


async def ensure_label(repo: str, name: str, color: str) -> None:
    """Create the label *name* in *repo* unless it already exists.

    *color* is a hex code without the leading ``#``.
    """
    async with _client() as http:
        resp = await http.post(
            f"{_BASE_URL}/repos/{repo}/labels",
            headers=_headers(),
            json={"name": name, "color": color},
        )
    if resp.status_code == 422 and any(
        error.get("code") == "already_exists" for error in resp.json().get("errors", [])
    ):
        return
    if not resp.is_success:
        logger.warning(
            "github.ensure_label failed repo=%s label=%s status=%s",
            repo,
            name,
            resp.status_code,
        )
    resp.raise_for_status()


async def add_to_project(project_id: str, issue_node_id: str) -> None:
    """Add an issue to a GitHub Projects v2 board."""
    query = """
    mutation($projectId: ID!, $contentId: ID!) {
      addProjectV2ItemById(input: {projectId: $projectId, contentId: $contentId}) {
        item { id }
      }
    }
    """
    async with _client() as http:
        resp = await http.post(
            "https://api.github.com/graphql",
            headers=_headers(),
            json={
                "query": query,
                "variables": {"projectId": project_id, "contentId": issue_node_id},
            },
        )
    if not resp.is_success:
        logger.warning(
            "github.add_to_project failed project=%s status=%s",
            project_id,
            resp.status_code,
        )
    resp.raise_for_status()
    data = resp.json()
    if "errors" in data:
        logger.warning("github.add_to_project graphql errors: %s", data["errors"])


async def add_issue_dependency(repo: str, issue_number: int, blocked_by_id: int) -> None:
    """Mark issue_number as blocked by the issue with database id blocked_by_id."""
    async with _client() as http:
        resp = await http.post(
            f"{_BASE_URL}/repos/{repo}/issues/{issue_number}/dependencies/blocked_by",
            headers=_headers(),
            json={"issue_id": blocked_by_id},
        )
    if not resp.is_success:
        logger.warning(
            "github.add_issue_dependency failed repo=%s issue=%s status=%s",
            repo,
            issue_number,
            resp.status_code,
        )
    resp.raise_for_status()


async def get_issue_dependencies(repo: str, issue_number: int) -> dict[str, Any] | None:
    """Return blocked_by and blocking issue numbers for *issue_number*, or ``None`` on 404.

    Returned keys: ``blocked_by`` (list of ints), ``blocking`` (list of ints).
    """
    base = f"{_BASE_URL}/repos/{repo}/issues/{issue_number}/dependencies"
    async with _client() as http:
        blocked_by_resp, blocking_resp = await asyncio.gather(
            http.get(f"{base}/blocked_by", headers=_headers()),
            http.get(f"{base}/blocking", headers=_headers()),
        )
    for resp in (blocked_by_resp, blocking_resp):
        if resp.status_code == 404:
            logger.debug(
                "github.get_issue_dependencies repo=%s issue=%s: 404 (not found)",
                repo,
                issue_number,
            )
            return None
        if not resp.is_success:
            logger.warning(
                "github.get_issue_dependencies failed repo=%s issue=%s status=%s",
                repo,
                issue_number,
                resp.status_code,
            )
        resp.raise_for_status()
    try:
        return {
            "blocked_by": [item["number"] for item in blocked_by_resp.json()],
            "blocking": [item["number"] for item in blocking_resp.json()],
        }
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning(
            "github.get_issue_dependencies unexpected response shape repo=%s issue=%s error=%r",
            repo,
            issue_number,
            exc,
        )
        raise


async def list_blocked_by_numbers(repo: str, issue_number: int) -> list[int] | None:
    """Return the issue numbers blocking *issue_number*, or ``None`` on 404.

    Half the requests of :func:`get_issue_dependencies` for callers that only need
    the blocking direction.
    """
    async with _client() as http:
        resp = await http.get(
            f"{_BASE_URL}/repos/{repo}/issues/{issue_number}/dependencies/blocked_by",
            headers=_headers(),
        )
    if resp.status_code == 404:
        return None
    if not resp.is_success:
        logger.warning(
            "github.list_blocked_by_numbers failed repo=%s issue=%s status=%s",
            repo,
            issue_number,
            resp.status_code,
        )
    resp.raise_for_status()
    return [item["number"] for item in resp.json()]


async def list_blockers(repo: str, issue_number: int) -> list[dict[str, Any]] | None:
    """Return ``[{"number", "state", "closed_at"}]`` for *issue_number*'s blockers, or
    ``None`` on 404. ``closed_at`` is ``None`` for an open blocker.
    """
    async with _client() as http:
        resp = await http.get(
            f"{_BASE_URL}/repos/{repo}/issues/{issue_number}/dependencies/blocked_by",
            headers=_headers(),
        )
    if resp.status_code == 404:
        return None
    if not resp.is_success:
        logger.warning(
            "github.list_blockers failed repo=%s issue=%s status=%s",
            repo,
            issue_number,
            resp.status_code,
        )
    resp.raise_for_status()
    return [
        {"number": item["number"], "state": item.get("state"), "closed_at": item.get("closed_at")}
        for item in resp.json()
    ]


async def create_repo(name: str, *, description: str, private: bool) -> dict[str, Any]:
    """Create *name* under the PAT owner's account, initialised with a README.

    Returns the raw GitHub repository response.  Raises :class:`FileExistsError`
    when the account already has a repository of that name, which GitHub refuses
    before creating anything.
    """
    async with _client(timeout=30.0) as http:
        resp = await http.post(
            f"{_BASE_URL}/user/repos",
            headers=_headers(),
            json={
                "name": name,
                "description": description,
                "private": private,
                "auto_init": True,
            },
        )
    if resp.status_code == 422 and any(
        error.get("field") == "name" and "already exists" in error.get("message", "")
        for error in resp.json().get("errors", [])
    ):
        raise FileExistsError(f"A repository named {name!r} already exists in the account")
    if not resp.is_success:
        logger.warning(
            "github.create_repo failed name=%s status=%s body=%s",
            name,
            resp.status_code,
            resp.text[:_ERROR_BODY_CHARS],
        )
    resp.raise_for_status()
    return resp.json()  # type: ignore[no-any-return]


async def delete_repo(repo: str) -> None:
    """Delete *repo*. The PAT needs the ``delete_repo`` scope."""
    async with _client(timeout=30.0) as http:
        resp = await http.delete(f"{_BASE_URL}/repos/{repo}", headers=_headers())
    if not resp.is_success:
        logger.warning(
            "github.delete_repo failed repo=%s status=%s body=%s",
            repo,
            resp.status_code,
            resp.text[:_ERROR_BODY_CHARS],
        )
    resp.raise_for_status()


async def get_repo_settings(repo: str) -> dict[str, Any]:
    """Return merge/automerge settings for *repo*.

    Returned keys: ``allow_auto_merge`` (bool), ``allow_squash_merge`` (bool),
    ``allow_merge_commit`` (bool), ``allow_rebase_merge`` (bool),
    ``delete_branch_on_merge`` (bool), ``default_branch`` (str).
    """
    async with _client() as http:
        resp = await http.get(
            f"{_BASE_URL}/repos/{repo}",
            headers=_headers(),
        )
    if not resp.is_success:
        logger.warning(
            "github.get_repo_settings failed repo=%s status=%s",
            repo,
            resp.status_code,
        )
    resp.raise_for_status()
    data = resp.json()
    return {
        "allow_auto_merge": data.get("allow_auto_merge", False),
        "allow_squash_merge": data.get("allow_squash_merge", True),
        "allow_merge_commit": data.get("allow_merge_commit", True),
        "allow_rebase_merge": data.get("allow_rebase_merge", True),
        "delete_branch_on_merge": data.get("delete_branch_on_merge", False),
        "default_branch": data.get("default_branch", "main"),
    }


def _raise_logged(resp: httpx.Response, action: str, repo: str) -> None:
    if not resp.is_success:
        logger.warning(
            "github.%s failed repo=%s status=%s body=%s",
            action,
            repo,
            resp.status_code,
            resp.text[:_ERROR_BODY_CHARS],
        )
    resp.raise_for_status()


async def update_repo_settings(repo: str, changes: dict[str, bool]) -> dict[str, Any]:
    """Change the repository settings named in *changes*, such as ``allow_auto_merge``.

    Returns the repository as GitHub has it afterwards: GitHub accepts a setting the
    repository's plan lacks without applying it.
    """
    async with _client() as http:
        resp = await http.patch(f"{_BASE_URL}/repos/{repo}", headers=_headers(), json=changes)
    _raise_logged(resp, "update_repo_settings", repo)
    return resp.json()  # type: ignore[no-any-return]


async def get_branch_protection(repo: str, branch: str) -> dict[str, Any] | None:
    """Return *branch*'s classic branch protection, or ``None`` when it has none."""
    async with _client() as http:
        resp = await http.get(
            f"{_BASE_URL}/repos/{repo}/branches/{quote(branch, safe='')}/protection",
            headers=_headers(),
        )
    if resp.status_code == 404:
        return None
    _raise_logged(resp, "get_branch_protection", repo)
    return resp.json()  # type: ignore[no-any-return]


async def update_required_reviews(repo: str, branch: str, reviews: dict[str, Any]) -> None:
    """Change the pull request reviews *branch*'s classic branch protection requires."""
    async with _client() as http:
        resp = await http.patch(
            f"{_BASE_URL}/repos/{repo}/branches/{quote(branch, safe='')}"
            "/protection/required_pull_request_reviews",
            headers=_headers(),
            json=reviews,
        )
    _raise_logged(resp, "update_required_reviews", repo)


async def list_branch_rules(repo: str, branch: str) -> list[dict[str, Any]]:
    """Return every ruleset rule in force on *branch*, each naming the ruleset it is from."""
    async with _client() as http:
        resp = await http.get(
            f"{_BASE_URL}/repos/{repo}/rules/branches/{quote(branch, safe='')}",
            headers=_headers(),
            params={"per_page": 100},
        )
    if resp.status_code == 404:
        return []
    _raise_logged(resp, "list_branch_rules", repo)
    return resp.json()  # type: ignore[no-any-return]


async def get_ruleset(repo: str, ruleset_id: int) -> dict[str, Any]:
    async with _client() as http:
        resp = await http.get(f"{_BASE_URL}/repos/{repo}/rulesets/{ruleset_id}", headers=_headers())
    _raise_logged(resp, "get_ruleset", repo)
    return resp.json()  # type: ignore[no-any-return]


async def update_ruleset_rules(repo: str, ruleset_id: int, rules: list[dict[str, Any]]) -> None:
    """Replace the rules of the repository's ruleset *ruleset_id*, leaving the rest of it."""
    async with _client() as http:
        resp = await http.put(
            f"{_BASE_URL}/repos/{repo}/rulesets/{ruleset_id}",
            headers=_headers(),
            json={"rules": rules},
        )
    _raise_logged(resp, "update_ruleset_rules", repo)


async def enable_automerge(pr_node_id: str, merge_method: str = "SQUASH") -> None:
    """Enable automerge on a pull request via GraphQL.

    *merge_method* must be ``"SQUASH"``, ``"MERGE"``, or ``"REBASE"``.

    Raises :class:`httpx.HTTPStatusError` on HTTP-level failure (non-2xx response).
    Raises :class:`RuntimeError` on GraphQL-level errors (HTTP 200 but
    ``data["errors"]`` is present, e.g. insufficient permissions or ineligible PR),
    its message GitHub's own messages joined.
    """
    query = """
    mutation($pullRequestId: ID!, $mergeMethod: PullRequestMergeMethod!) {
      enablePullRequestAutoMerge(input: {
        pullRequestId: $pullRequestId,
        mergeMethod: $mergeMethod
      }) {
        pullRequest {
          autoMergeRequest {
            enabledAt
          }
        }
      }
    }
    """
    async with _client() as http:
        resp = await http.post(
            "https://api.github.com/graphql",
            headers=_headers(),
            json={
                "query": query,
                "variables": {
                    "pullRequestId": pr_node_id,
                    "mergeMethod": merge_method,
                },
            },
        )
    if not resp.is_success:
        logger.warning(
            "github.enable_automerge failed pr_node_id=%s status=%s",
            pr_node_id,
            resp.status_code,
        )
    resp.raise_for_status()
    data = resp.json()
    if "errors" in data:
        logger.warning("github.enable_automerge graphql errors: %s", data["errors"])
        messages = "; ".join(str(error.get("message", error)) for error in data["errors"])
        raise RuntimeError(f"GraphQL errors enabling automerge: {messages}")


_ISSUE_ACTIVITY_CHUNK = 25

_PULL_FRAGMENT = """
fragment pull on PullRequest {
  number
  state
  merged
  updatedAt
  mergedAt
  mergeCommit { oid }
  isDraft
  commits(last: 1) {
    nodes {
      commit {
        statusCheckRollup {
          contexts(first: 20) {
            nodes {
              __typename
              ... on CheckRun { conclusion completedAt }
              ... on StatusContext { state createdAt }
            }
          }
        }
      }
    }
  }
}
"""

_ISSUE_ACTIVITY_FRAGMENT = """
fragment activity on Issue {
  number
  state
  updatedAt
  closedAt
  labels(first: 20) { nodes { name } }
  blockedBy(first: 10) {
    nodes { number state updatedAt repository { nameWithOwner } }
  }
  timelineItems(last: 1, itemTypes: [CLOSED_EVENT]) {
    nodes { ... on ClosedEvent { closer { __typename } } }
  }
  closedByPullRequestsReferences(first: 10, includeClosedPrs: true) {
    nodes { ...pull }
  }
}
"""


def _aliased_query(aliases: str) -> str:
    return (
        "query($owner: String!, $name: String!) {\n"
        "  repository(owner: $owner, name: $name) {\n"
        f"{aliases}\n"
        "  }\n"
        "}\n"
    )


def _issue_activity_query(numbers: list[int]) -> str:
    aliases = "\n".join(f"    i{n}: issue(number: {n}) {{ ...activity }}" for n in numbers)
    return _aliased_query(aliases) + _ISSUE_ACTIVITY_FRAGMENT + _PULL_FRAGMENT


def _issue_comments_query(numbers: list[int]) -> str:
    aliases = "\n".join(
        f"    c{n}: issue(number: {n}) {{ number comments(last: 20) "
        "{ nodes { body authorAssociation } } }"
        for n in numbers
    )
    return _aliased_query(aliases)


def _pull_lookup_query(numbers: list[int]) -> str:
    aliases = "\n".join(f"    p{n}: pullRequest(number: {n}) {{ ...pull }}" for n in numbers)
    return _aliased_query(aliases) + _PULL_FRAGMENT


def _nodes(parent: dict[str, Any] | None, field: str) -> list[dict[str, Any]]:
    """Return the nodes of *parent*'s connection *field*, skipping null ones.

    GitHub nulls a list item whose non-null field the token may not read (a
    StatusContext without commit-status access, say), so a node may be None.
    """
    return [node for node in ((parent or {}).get(field) or {}).get("nodes") or [] if node]


def _normalize_checks(pull: dict[str, Any]) -> list[CheckFacts]:
    commits = _nodes(pull, "commits")
    if not commits:
        return []
    rollup = (commits[0].get("commit") or {}).get("statusCheckRollup")
    if not rollup:
        return []
    checks: list[CheckFacts] = []
    for node in _nodes(rollup, "contexts"):
        if node.get("__typename") == "CheckRun":
            checks.append({"conclusion": node.get("conclusion"), "at": node.get("completedAt")})
        elif node.get("__typename") == "StatusContext":
            checks.append({"conclusion": node.get("state"), "at": node.get("createdAt")})
    return checks


def _normalize_pull(pull: dict[str, Any]) -> PullFacts:
    return {
        "number": pull["number"],
        "state": pull["state"],
        "merged": bool(pull.get("merged")),
        "updated_at": pull.get("updatedAt"),
        "merged_at": pull.get("mergedAt"),
        "merge_commit": (pull.get("mergeCommit") or {}).get("oid"),
        "is_draft": bool(pull.get("isDraft")),
        "checks": _normalize_checks(pull),
    }


def _normalize_blockers(issue: dict[str, Any]) -> list[BlockerFacts]:
    """Return the still-open issues this one declares itself blocked by.

    Issue dependencies cross repositories, so a blocker is identified by its
    repo as well as its number.  A closed blocker constrains nothing and is
    dropped here rather than at every call site.
    """
    return [
        {
            "repo": (node.get("repository") or {}).get("nameWithOwner", ""),
            "number": node["number"],
            "last_activity": node.get("updatedAt"),
        }
        for node in _nodes(issue, "blockedBy")
        if node.get("state") == "OPEN"
    ]


def _normalize_issue(issue: dict[str, Any]) -> IssueFacts:
    closed_events = _nodes(issue, "timelineItems")
    closer = (closed_events[-1].get("closer") or {}) if closed_events else {}
    pulls = _nodes(issue, "closedByPullRequestsReferences")
    return {
        "number": issue["number"],
        "state": issue["state"],
        "updated_at": issue.get("updatedAt"),
        "labels": [label["name"] for label in _nodes(issue, "labels")],
        "closed_by_commit": closer.get("__typename") == "Commit",
        "closed_at": issue.get("closedAt"),
        "blocked_by": _normalize_blockers(issue),
        "pulls": [_normalize_pull(pull) for pull in pulls],
    }


_TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})

_PULL_MENTION = re.compile(r"(?<![\w/])#(\d+)\b")


def _named_pulls(node: dict[str, Any]) -> list[int]:
    """Return the numbers an issue's trusted comments name, other than its own.

    Only people with write access are trusted: they could close the issue or
    mark its requirement done by hand anyway, whereas anyone can comment.
    """
    named = {
        int(match)
        for comment in _nodes(node, "comments")
        if comment.get("authorAssociation") in _TRUSTED_ASSOCIATIONS
        for match in _PULL_MENTION.findall(comment.get("body") or "")
    }
    named.discard(node["number"])
    return sorted(named)


def _issue_from_pull(pull: PullFacts) -> IssueFacts:
    """Stand *pull* in for an issue: a requirement that recorded a pull request's
    number in place of an issue's is tracking that pull request."""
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


_NODE_ALIAS = re.compile(r"[icp]\d+")

_FAILURE_RANK: dict[ActivityFailure, int] = {"rate_limited": 0, "inaccessible": 1, "transient": 2}


class IssueActivity(TypedDict):
    """One repo's issue facts, and the worst thing that stopped the rest being read."""

    facts: dict[int, IssueFacts]
    failure: ActivityFailure | None


def _worse(current: ActivityFailure | None, candidate: ActivityFailure) -> ActivityFailure:
    """The failure worth reporting of two, so the answer does not depend on chunk order."""
    if current is None:
        return candidate
    return min(current, candidate, key=_FAILURE_RANK.__getitem__)


def _missing_node(error: dict[str, Any]) -> bool:
    """True when an error means only "nothing of that kind here", which the null node says.

    GitHub reports a number that is not an issue (``i``, or ``c`` for an issue's
    comments) or not a pull request (``p``) as a ``NOT_FOUND`` under that
    number's own alias.  A repo it cannot see is a ``NOT_FOUND`` at
    ``["repository"]``, which this leaves alone.
    """
    path = error.get("path") or []
    return (
        error.get("type") == "NOT_FOUND"
        and len(path) == 2
        and path[0] == "repository"
        and bool(_NODE_ALIAS.fullmatch(str(path[1])))
    )


def _field_refused(error: dict[str, Any]) -> bool:
    """True when an error refuses only one field inside an issue or pull request.

    A token without read access to, say, commit statuses gets a ``FORBIDDEN`` at
    ``["repository", "i151", "closedByPullRequestsReferences", ..., "statusCheckRollup"]``
    while the rest of the node reads, and GitHub returns that field as null. Only the
    field is unknown; the repo is not inaccessible.
    """
    path = error.get("path") or []
    return (
        error.get("type") == "FORBIDDEN"
        and len(path) > 2
        and path[0] == "repository"
        and bool(_NODE_ALIAS.fullmatch(str(path[1])))
    )


def _graphql_failure(errors: list[dict[str, Any]]) -> ActivityFailure | None:
    """Classify what is left of *errors* once the merely-missing issues and the
    refusals of single fields are dropped.

    Dropping those first is load-bearing: classified the other way round, one
    linked number that is a pull request, or one check status the token may not
    read, marks its whole repo unreadable.
    """
    remaining = [
        error for error in errors if not _missing_node(error) and not _field_refused(error)
    ]
    if not remaining:
        return None
    types = {error.get("type") for error in remaining}
    if "RATE_LIMITED" in types:
        return "rate_limited"
    if types & {"NOT_FOUND", "FORBIDDEN"}:
        return "inaccessible"
    return "transient"


def _response_failure(resp: httpx.Response) -> ActivityFailure:
    """Classify an unsuccessful response, separating spent quota from refusal."""
    if resp.status_code == 429 or (
        resp.status_code == 403
        and ("retry-after" in resp.headers or resp.headers.get("x-ratelimit-remaining") == "0")
    ):
        return "rate_limited"
    if resp.status_code in (401, 403, 404):
        return "inaccessible"
    return "transient"


def failure_from_exception(exc: BaseException) -> ActivityFailure:
    """Classify what stopped a read when the exception is all that is left to go on.

    Anything this cannot name is ``transient`` deliberately: an unrecognised
    failure must not read as a permanent verdict about the repo.  That covers
    :class:`FileNotFoundError`, which :func:`get_file` raises instead of an HTTP
    error when a file listed a moment earlier is already gone.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return _response_failure(exc.response)
    return "transient"


async def _read_chunk(
    http: httpx.AsyncClient, repo: str, query: str
) -> tuple[dict[str, Any] | None, ActivityFailure | None]:
    """Run one aliased query, returning its alias-to-node mapping and what went wrong."""
    owner, _, name = repo.partition("/")
    try:
        resp = await http.post(
            "https://api.github.com/graphql",
            headers=_headers(),
            json={"query": query, "variables": {"owner": owner, "name": name}},
        )
    except httpx.RequestError as exc:
        logger.warning("github.issue_activity unreachable repo=%s error=%r", repo, exc)
        return None, "transient"
    if not resp.is_success:
        refused = _response_failure(resp)
        logger.warning(
            "github.issue_activity failed repo=%s status=%s cause=%s",
            repo,
            resp.status_code,
            refused,
        )
        return None, refused
    data = resp.json()
    errors = data.get("errors") or []
    failure = _graphql_failure(errors)
    if failure is not None:
        logger.warning(
            "github.issue_activity graphql errors repo=%s cause=%s: %s", repo, failure, errors
        )
    repository = (data.get("data") or {}).get("repository")
    if repository is None:
        logger.warning("github.issue_activity: no repository for repo=%s", repo)
        return None, _worse(failure, "inaccessible")
    return repository, failure


async def _read_numbers(
    http: httpx.AsyncClient,
    repo: str,
    numbers: list[int],
    build_query: Callable[[list[int]], str],
) -> tuple[dict[int, dict[str, Any]], list[int], ActivityFailure | None]:
    """Read *numbers* in aliased batches: the nodes found, the numbers that are
    certainly absent, and the worst failure.

    Only a batch that read cleanly can say a number is absent; one that failed
    says nothing about its numbers.
    """
    nodes: dict[int, dict[str, Any]] = {}
    absent: list[int] = []
    failure: ActivityFailure | None = None
    for start in range(0, len(numbers), _ISSUE_ACTIVITY_CHUNK):
        chunk = numbers[start : start + _ISSUE_ACTIVITY_CHUNK]
        repository, chunk_failure = await _read_chunk(http, repo, build_query(chunk))
        for alias, node in (repository or {}).items():
            if node:
                nodes[node["number"]] = node
            elif chunk_failure is None:
                absent.append(int(alias[1:]))
        if chunk_failure is not None:
            failure = _worse(failure, chunk_failure)
            if chunk_failure != "transient":
                break
    return nodes, absent, failure


async def get_issue_activity(repo: str, numbers: list[int]) -> IssueActivity:
    """Return activity facts for *numbers* keyed by issue number, and what failed.

    Issues are fetched in aliased batches, so a whole repo's requirements cost a
    request or two instead of one per requirement, and an empty *numbers* costs
    none.  Numbers that are neither an issue nor a pull request are absent from
    ``facts``.

    Two kinds of landing GitHub does not link are looked up too, each costing a
    request only when it applies: a closed issue with nothing merged has its
    trusted comments read for a named pull request that merged, and a number
    that is a pull request rather than an issue stands for that pull request.
    A closed issue whose comments or named pull requests could not be read is
    left out of ``facts`` like any unread issue: kept, it would read as closed
    with nothing merged.

    Unlike the rest of this module this never raises when GitHub cannot be read:
    a caller reporting derived status degrades to saying so rather than failing
    the listing it was really asked for.  So ``facts`` keeps whatever the
    readable batches yielded and ``failure`` names the worst cause seen — and a
    cause no retry can improve stops the remaining batches instead of spending
    quota to fail identically.
    """
    if not numbers:
        return {"facts": {}, "failure": None}
    async with _client() as http:
        issues, absent, failure = await _read_numbers(http, repo, numbers, _issue_activity_query)
        facts = {number: _normalize_issue(node) for number, node in issues.items()}
        unlanded = [
            n for n, issue in facts.items() if issue["state"] == "CLOSED" and not landed(issue)
        ]
        commented: dict[int, dict[str, Any]] = {}
        if unlanded and failure in (None, "transient"):
            commented, _, comments_failure = await _read_numbers(
                http, repo, unlanded, _issue_comments_query
            )
            if comments_failure is not None:
                failure = _worse(failure, comments_failure)
        named = {n: mentions for n, node in commented.items() if (mentions := _named_pulls(node))}

        lookup = sorted((set(absent) | {m for ms in named.values() for m in ms}) - set(facts))
        found: dict[int, dict[str, Any]] = {}
        unread = set(lookup)
        if lookup and failure in (None, "transient"):
            found, not_pulls, pulls_failure = await _read_numbers(
                http, repo, lookup, _pull_lookup_query
            )
            unread -= set(found) | set(not_pulls)
            if pulls_failure is not None:
                failure = _worse(failure, pulls_failure)

    pulls = {number: _normalize_pull(node) for number, node in found.items()}
    for number in absent:
        if number in pulls:
            facts[number] = _issue_from_pull(pulls[number])
    for number, mentions in named.items():
        linked = {pull["number"] for pull in facts[number]["pulls"]}
        facts[number]["pulls"].extend(
            pulls[m] for m in mentions if m in pulls and pulls[m]["merged"] and m not in linked
        )
    unsettled = [n for n in unlanded if n not in commented] + [
        n for n, mentions in named.items() if not landed(facts[n]) and unread.intersection(mentions)
    ]
    for number in unsettled:
        del facts[number]
    return {"facts": facts, "failure": failure}


_WAITING_QUERY = """
query($owner: String!, $name: String!, $label: String!) {
  repository(owner: $owner, name: $name) {
    issues(first: 100, states: OPEN, labels: [$label]) {
      nodes {
        number
        title
        url
        createdAt
        timelineItems(last: 20, itemTypes: [LABELED_EVENT]) {
          nodes { ... on LabeledEvent { createdAt label { name } } }
        }
        comments(last: 50) { nodes { body createdAt } }
      }
    }
  }
}
"""


class WaitingIssue(TypedDict):
    """An open issue carrying a waiting label, with the question it waits on."""

    number: int
    title: str
    url: str
    question: str | None
    waiting_since: str


def _waiting_issue(issue: dict[str, Any], label: str) -> WaitingIssue:
    """Pair *issue* with the comment posted when *label* was last added to it.

    That is the latest comment at or before the labelling — ``ask_author`` posts the
    question first — or, when none precedes it, the latest comment of all.
    """
    labelled = [
        event["createdAt"]
        for event in _nodes(issue, "timelineItems")
        if (event.get("label") or {}).get("name") == label
    ]
    waiting_since = max(labelled) if labelled else issue["createdAt"]
    comments = _nodes(issue, "comments")
    before = [comment for comment in comments if comment["createdAt"] <= waiting_since]
    question = (before or comments)[-1]["body"] if comments else None
    return {
        "number": issue["number"],
        "title": issue["title"],
        "url": issue["url"],
        "question": question,
        "waiting_since": waiting_since,
    }


async def list_waiting_issues(repo: str, label: str) -> list[WaitingIssue]:
    """Return the open issues in *repo* labelled *label*, each with its question.

    One query covers the whole repository, however many issues are waiting.
    """
    owner, _, name = repo.partition("/")
    async with _client() as http:
        resp = await http.post(
            "https://api.github.com/graphql",
            headers=_headers(),
            json={
                "query": _WAITING_QUERY,
                "variables": {"owner": owner, "name": name, "label": label},
            },
        )
    if not resp.is_success:
        logger.warning(
            "github.list_waiting_issues failed repo=%s status=%s", repo, resp.status_code
        )
        resp.raise_for_status()
    data = resp.json()
    repository = (data.get("data") or {}).get("repository")
    if data.get("errors") or repository is None:
        logger.warning("github.list_waiting_issues graphql errors repo=%s: %s", repo, data)
        raise RuntimeError(f"Could not list issues labelled {label!r} in {repo!r}")
    return [_waiting_issue(issue, label) for issue in _nodes(repository, "issues")]


_DEPLOYMENT_PAGE_SIZE = 100
_DEPLOYMENT_SCAN_LIMIT = 5
_STATUS_SCAN_LIMIT = 10
_TERMINAL_STATES = frozenset({"success", "failure", "error"})

DeploymentState = Literal["success", "failure", "pending"]


class DeploymentVerdict(TypedDict):
    """What the production deployments for one commit currently say."""

    state: DeploymentState
    url: str | None


async def get_production_deployment(repo: str, sha: str) -> DeploymentVerdict | None:
    """Return what production says about *sha*, or ``None`` when it says nothing yet.

    Only deployments GitHub marks ``production_environment`` and whose task is a
    deploy are considered, so a pull request preview is never announced as
    production.  A success anywhere among them wins over a sibling failure:
    burning a requirement's single notification on a deployment that was retried
    successfully is the worse mistake, and a state that is still moving reports
    ``pending`` so the next read can decide instead.

    ``inactive`` statuses are skipped rather than read as an outcome.  GitHub
    appends one to a deployment whenever a later deployment supersedes it, so
    the newest status of a deployment that succeeded hours ago is routinely
    ``inactive`` — reading it as "still moving" would leave a landed
    requirement owed a notification indefinitely.

    Like :func:`get_issue_activity` this degrades rather than raises: a caller
    here is deciding whether to make a claim, and an unreadable GitHub means it
    must make none.  That extends to a sibling deployment whose statuses could
    not be read: a ``failure`` computed without it could be contradicted by the
    retry it was hiding, so the whole answer is withheld instead.
    """
    try:
        async with _client() as http:
            resp = await http.get(
                f"{_BASE_URL}/repos/{repo}/deployments",
                headers=_headers(),
                params={"sha": sha, "per_page": _DEPLOYMENT_PAGE_SIZE},
            )
            if not resp.is_success:
                logger.warning(
                    "github.get_production_deployment failed repo=%s sha=%s status=%s",
                    repo,
                    sha,
                    resp.status_code,
                )
                return None
            deployments = resp.json()
            production = [
                d
                for d in deployments
                if d.get("production_environment") and d.get("task") == "deploy"
            ]
            if not production:
                if deployments:
                    logger.info(
                        "github.get_production_deployment: repo=%s sha=%s has only "
                        "non-production deployments in environments %s",
                        repo,
                        sha,
                        sorted({str(d.get("environment")) for d in deployments}),
                    )
                return None

            verdict: DeploymentVerdict | None = None
            unreadable = False
            for deployment in production[:_DEPLOYMENT_SCAN_LIMIT]:
                status_resp = await http.get(
                    f"{_BASE_URL}/repos/{repo}/deployments/{deployment['id']}/statuses",
                    headers=_headers(),
                    params={"per_page": _STATUS_SCAN_LIMIT},
                )
                if not status_resp.is_success:
                    logger.warning(
                        "github.get_production_deployment statuses failed repo=%s id=%s status=%s",
                        repo,
                        deployment["id"],
                        status_resp.status_code,
                    )
                    unreadable = True
                    continue
                outcome = next(
                    (s for s in status_resp.json() if s.get("state") in _TERMINAL_STATES),
                    None,
                )
                if outcome is None:
                    if verdict is None:
                        verdict = {"state": "pending", "url": None}
                    continue
                url = outcome.get("log_url") or outcome.get("target_url")
                if outcome["state"] == "success":
                    return {"state": "success", "url": url}
                verdict = {"state": "failure", "url": url}
            if unreadable:
                return None
    except Exception:
        logger.warning(
            "github.get_production_deployment could not read repo=%s sha=%s",
            repo,
            sha,
            exc_info=True,
        )
        return None

    return verdict


SCENARIO_RESULTS_CHECK = "scenario-results"


class ScenarioResults(TypedDict):
    """The ``scenario-results`` check run CI published for one default-branch commit."""

    commit: str
    # capability -> scenario title -> passed, failed, xfail or untested
    capabilities: dict[str, dict[str, str]]


async def get_scenario_results(repo: str) -> ScenarioResults | None:
    """Return the scenario results published for the latest commit on ``main``.

    ``None`` when there are none to read: the branch is missing, CI has published
    no completed ``scenario-results`` check run for its latest commit, or the one
    it published is not the JSON CI writes.  Any other failed read raises.
    """
    async with _client() as http:
        resp = await http.get(
            f"{_BASE_URL}/repos/{repo}/commits/main/check-runs",
            headers=_headers(),
            params={"check_name": SCENARIO_RESULTS_CHECK, "per_page": 100},
        )
    if resp.status_code in (404, 422):
        return None
    if not resp.is_success:
        logger.warning(
            "github.get_scenario_results failed repo=%s status=%s", repo, resp.status_code
        )
        resp.raise_for_status()
    runs = [
        run
        for run in resp.json().get("check_runs", [])
        if run.get("name") == SCENARIO_RESULTS_CHECK and run.get("status") == "completed"
    ]
    if not runs:
        return None
    latest = max(runs, key=lambda run: run.get("completed_at") or "")
    try:
        capabilities = json.loads((latest.get("output") or {}).get("text") or "")
        if not isinstance(capabilities, dict) or not all(
            isinstance(titles, dict) and all(isinstance(o, str) for o in titles.values())
            for titles in capabilities.values()
        ):
            raise ValueError("not capability -> scenario -> outcome")
    except ValueError as exc:
        logger.warning("github.get_scenario_results unreadable output repo=%s error=%r", repo, exc)
        return None
    return {"commit": str(latest["head_sha"]), "capabilities": capabilities}

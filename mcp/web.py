"""Browser-facing web dashboard routes with cookie-based Google OAuth session."""

from __future__ import annotations

import logging
import os
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

import db
import web_areas
from auth import (
    WEB_AUDIENCE,
    current_db_user_id,
    decode_jwt_ignoring_expiry,
    log_id,
    resolve_user_id_from_jwt,
    session_id_of,
)
from oauth import JWT_EXPIRY_SECONDS, create_jwt, exchange_google_code, google_authorize_url
from settings import settings
from tools.repos import normalize_repo

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Jinja2 setup
# ---------------------------------------------------------------------------

_TEMPLATES_DIR = os.path.join(os.path.dirname(__file__), "templates")
_jinja_env = Environment(
    loader=FileSystemLoader(_TEMPLATES_DIR),
    autoescape=select_autoescape(["html"]),
)


def _ago(when: datetime | str) -> str:
    """How long ago *when* was, in its largest whole unit."""
    if isinstance(when, str):
        when = datetime.fromisoformat(when)
    minutes = max(0, int((datetime.now(UTC) - when).total_seconds() // 60))
    if minutes < 60:
        return f"{minutes}m ago"
    return f"{minutes // 60}h ago" if minutes < 24 * 60 else f"{minutes // (24 * 60)}d ago"


def _until(when: datetime | str) -> str:
    """How long until *when*, in days, or in hours on the last day."""
    if isinstance(when, str):
        when = datetime.fromisoformat(when)
    hours = max(0, int((when - datetime.now(UTC)).total_seconds() // 3600))
    return f"{hours // 24}d" if hours >= 24 else f"{hours}h"


def _short(number: int) -> str:
    """*number* in thousands, millions or billions, with one decimal below ten."""
    for size, unit in ((10**9, "B"), (10**6, "M"), (10**3, "K")):
        if number >= size:
            value = number / size
            return f"{value:.1f}{unit}" if value < 10 else f"{value:.0f}{unit}"
    return str(number)


_jinja_env.filters.update(ago=_ago, until=_until, short=_short)

_COOKIE_NAME = "lachesis_web_session"
_COOKIE_MAX_AGE = JWT_EXPIRY_SECONDS
_OAUTH_STATE_COOKIE = "lachesis_oauth_state"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _render(template_name: str, **ctx: Any) -> HTMLResponse:
    tmpl = _jinja_env.get_template(template_name)
    return HTMLResponse(tmpl.render(**ctx))


def _get_web_user_status(
    request: Request,
) -> tuple[str, dict[str, Any] | None]:
    """Decode and verify the web session cookie.

    Returns:
        ("ok", payload)      — valid session (payload includes sub, email, lachesis_uid, sid)
        ("expired", None)    — JWT exists but has expired
        ("missing", None)    — no cookie, invalid token, wrong email, or revoked session
    """
    token = request.cookies.get(_COOKIE_NAME)
    if not token or not settings.secret_key:
        return ("missing", None)
    if decode_jwt_ignoring_expiry(token, WEB_AUDIENCE) is None:
        return ("missing", None)
    resolved = resolve_user_id_from_jwt(token, WEB_AUDIENCE)
    if resolved is None:
        return ("expired", None)
    sub, email, lachesis_uid = resolved
    sid = session_id_of(token, WEB_AUDIENCE)
    if sid and db.get_refresh_token_by_sid(sub, sid) is None:
        return ("missing", None)
    return ("ok", {"sub": sub, "email": email, "lachesis_uid": lachesis_uid, "sid": sid})


def _waited(since: str, now: datetime) -> str:
    """How long since the ISO timestamp *since*, in whole days once past a day, else hours."""
    hours = int((now - datetime.fromisoformat(since)).total_seconds() // 3600)
    return f"{hours // 24}d" if hours >= 24 else f"{hours}h"


# claude.ai/new carries its pre-filled message in the query string; past about 6000
# characters the link stops opening reliably.
_DISCUSS_URL_LIMIT = 6000


def _discuss_url(question: dict[str, Any]) -> str:
    """A claude.ai link pre-filled with *question* and how to record its answer.

    When the link is too long the context is cut first, then the options; the id, the
    repository and the question are never cut.
    """
    repo = question["repo_name"]
    qid = question["id"]
    issues = "\n".join(f"- #{n}: https://github.com/{repo}/issues/{n}" for n in question["blocks"])
    instruction = (
        "Discuss this with me. Once I decide, record the answer with the Lachesis "
        f"answer_question tool (repo {repo}, id {qid}, answerer claude-ai)."
    )

    def url(context: str, options: str) -> str:
        parts = [f"Open question {qid} in {repo}:\n\n{question['question']}"]
        if context:
            parts.append(f"Context:\n{context}")
        if options:
            parts.append(f"Options:\n{options}")
        if issues:
            parts.append(f"Blocks:\n{issues}")
        parts.append(instruction)
        return "https://claude.ai/new?" + urlencode({"q": "\n\n".join(parts)})

    context = question["context"] or ""
    options = "\n".join(f"- {option}" for option in question["options"] or [])
    context = _cut_to_fit(context, lambda c: url(c, options))
    options = _cut_to_fit(options, lambda o: url(context, o))
    return url(context, options)


def _cut_to_fit(text: str, build: Callable[[str], str]) -> str:
    """The longest prefix of *text*, marked as cut, whose ``build`` fits the link limit."""
    if len(build(text)) <= _DISCUSS_URL_LIMIT:
        return text
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if len(build(text[:middle] + "…")) <= _DISCUSS_URL_LIMIT:
            low = middle
        else:
            high = middle - 1
    return text[:low] + "…" if low else ""


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Author:
    """The signed-in author and their registered repositories."""

    email: str
    user_id: str
    repos: list[str]


def _author(request: Request) -> _Author | Response:
    """The signed-in author, or where to send a visitor who is not signed in."""
    status, user = _get_web_user_status(request)
    if status == "expired":
        resp = RedirectResponse(url="/web/login?reason=expired", status_code=302)
        resp.delete_cookie(_COOKIE_NAME)
        return resp
    if user is None:
        return RedirectResponse(url="/web/login", status_code=302)
    if not user["lachesis_uid"]:
        logger.warning("web: JWT has no lachesis_uid for account=%s", log_id(user["sub"]))
        resp = RedirectResponse(url="/web/login", status_code=302)
        resp.delete_cookie(_COOKIE_NAME)
        return resp
    repos = [normalize_repo(row["repo_name"]) for row in db.list_repos(user["lachesis_uid"])]
    return _Author(user["email"], user["lachesis_uid"], repos)


def _with_waits(waiting: dict[str, Any]) -> dict[str, Any]:
    """What waits on the author, each saying how long and each question how to discuss it."""
    now = datetime.now(UTC)
    questions = [
        {**q, "waited": _waited(q["created_at"].isoformat(), now), "discuss_url": _discuss_url(q)}
        for q in waiting["questions"]
    ]
    issues = [{**i, "waited": _waited(i["waiting_since"], now)} for i in waiting["issues"]]
    return {**waiting, "questions": questions, "issues": issues}


async def _questions(author: _Author) -> dict[str, Any]:
    return _with_waits(await web_areas.read_questions(author.user_id, author.repos))


async def _known_questions(author: _Author) -> dict[str, Any]:
    return {**_with_waits(web_areas.read_open_questions(author.user_id)), "partial": True}


async def _fuel(author: _Author) -> dict[str, Any]:
    return await web_areas.read_fuel_area(author.user_id)


async def _runs(author: _Author) -> dict[str, Any]:
    return web_areas.read_runs(author.user_id)


async def _models(author: _Author) -> dict[str, Any]:
    return await web_areas.read_models(author.user_id)


async def _next(author: _Author) -> dict[str, Any]:
    return {"next": await web_areas.read_next()}


async def _backlog(author: _Author) -> dict[str, Any]:
    return await web_areas.read_backlog_area(author.repos)


async def _milestones(author: _Author) -> dict[str, Any]:
    return await web_areas.read_milestones(author.repos)


async def _audits(author: _Author) -> dict[str, Any]:
    return await web_areas.read_audits(author.user_id)


async def _projects(author: _Author) -> dict[str, Any]:
    return {"projects": await web_areas.read_projects(author.repos)}


async def _known_projects(author: _Author) -> dict[str, Any]:
    return {"projects": web_areas.list_projects(author.repos)}


_Read = Callable[[_Author], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class _Area:
    """One area of the web view: a card on the dashboard leading to a page of its own.

    ``known`` reads what Lachesis holds itself, which the dashboard opens with. ``card``
    reads GitHub too, and fills the card in afterwards; without it the card is complete.
    """

    title: str
    page: _Read
    known: _Read | None = None
    card: _Read | None = None


# In the order the dashboard shows them.
AREAS = {
    "questions": _Area("Waiting on you", _questions, known=_known_questions, card=_questions),
    "backlog": _Area("Next up", _backlog, card=_next),
    "runs": _Area("Factory runs", _runs, known=_runs),
    "fuel": _Area("Fuel and sprint", _fuel, known=_fuel),
    "models": _Area("Models", _models, card=_models),
    "milestones": _Area("Milestones", _milestones, card=_milestones),
    "audits": _Area("Audits", _audits, card=_audits),
    "projects": _Area("Projects", _projects, known=_known_projects, card=_projects),
}


async def _read(area: str, read: _Read, author: _Author) -> dict[str, Any]:
    """What *read* returns for *area*, or its error: one area never costs another."""
    token = current_db_user_id.set(author.user_id)
    try:
        return await read(author)
    except Exception as exc:
        logger.warning("web: could not read %s: %r", area, exc, exc_info=True)
        return {"error": True}
    finally:
        current_db_user_id.reset(token)


async def web_index(request: Request) -> Response:
    """GET /web/ -- the dashboard: a card per area, opened without waiting for GitHub."""
    author = _author(request)
    if isinstance(author, Response):
        return author
    cards = [
        {
            "area": key,
            "title": area.title,
            "content": await _read(key, area.known, author) if area.known else None,
            "fills_in": area.card is not None,
        }
        for key, area in AREAS.items()
    ]
    return _render("home.html", user_email=author.email, cards=cards)


async def web_card(request: Request) -> Response:
    """GET /web/cards/{area} -- the inside of a dashboard card, once GitHub has been read."""
    key = request.path_params["area"]
    area = AREAS.get(key)
    if area is None or area.card is None:
        return HTMLResponse("No such card.", status_code=404)
    author = _author(request)
    if isinstance(author, Response):
        # The dashboard's script asks for this, and goes to the sign-in page itself.
        return HTMLResponse("Not signed in.", status_code=401)
    return _render(f"cards/{key}.html", c=await _read(key, area.card, author))


async def web_area(request: Request) -> Response:
    """GET /web/{area} -- one area in full."""
    key = request.path_params["area"]
    area = AREAS.get(key)
    if area is None:
        return HTMLResponse("No such page.", status_code=404)
    author = _author(request)
    if isinstance(author, Response):
        return author
    return _render(
        f"{key}.html",
        user_email=author.email,
        title=area.title,
        c=await _read(key, area.page, author),
    )


async def web_project(request: Request) -> Response:
    """GET /web/projects/{owner}/{name} -- one registered repository."""
    author = _author(request)
    if isinstance(author, Response):
        return author
    asked = f"{request.path_params['owner']}/{request.path_params['name']}".lower()
    repo = next((repo for repo in author.repos if repo.lower() == asked), None)
    if repo is None:
        return HTMLResponse("No such project.", status_code=404)

    async def read(author: _Author) -> dict[str, Any]:
        project = await web_areas.read_project(author.user_id, repo)
        waiting = {"questions": project["questions"], "issues": [], "unreadable": []}
        return {**project, "questions": _with_waits(waiting)["questions"]}

    return _render(
        "project.html",
        user_email=author.email,
        title=repo.split("/")[-1],
        c=await _read(repo, read, author),
        repo=repo,
    )


async def web_login(request: Request) -> Response:
    """GET /web/login -- show login page with Google sign-in button."""
    status, user = _get_web_user_status(request)
    if status == "ok":
        return RedirectResponse(url="/web/", status_code=302)

    reason = request.query_params.get("reason")
    expired = reason == "expired"
    sign_out_everywhere_failed = reason == "sign-out-everywhere"
    state = secrets.token_urlsafe(16)
    base = settings.mcp_base_url.rstrip("/")
    redirect_uri = f"{base}/web/callback"
    login_url = google_authorize_url(redirect_uri, state, offline=False)

    response = _render(
        "login.html",
        user_email=None,
        login_url=login_url,
        expired=expired,
        sign_out_everywhere_failed=sign_out_everywhere_failed,
    )
    # Store state in short-lived cookie (10 min) to verify in callback
    response.set_cookie(
        _OAUTH_STATE_COOKIE,
        state,
        max_age=600,
        httponly=True,
        samesite="lax",
        secure=settings.mcp_base_url.startswith("https"),
    )
    return response


async def web_callback(request: Request) -> Response:
    """GET /web/callback -- Google OAuth callback; sets session cookie."""
    qp = request.query_params
    code = qp.get("code", "")
    state = qp.get("state", "")
    error = qp.get("error", "")

    if error:
        logger.warning("web_callback: Google returned error=%r", error[:100])
        return RedirectResponse(url="/web/login", status_code=302)

    stored_state = request.cookies.get(_OAUTH_STATE_COOKIE, "")
    if not code or not state or state != stored_state:
        logger.warning("web_callback: state mismatch or missing code")
        return RedirectResponse(url="/web/login", status_code=302)

    base = settings.mcp_base_url.rstrip("/")
    redirect_uri = f"{base}/web/callback"
    user_data = await exchange_google_code(code, redirect_uri)
    if user_data is None:
        logger.warning("web_callback: Google exchange failed")
        return RedirectResponse(url="/web/login", status_code=302)

    google_id = user_data["id"]
    email = user_data["email"]

    sid = secrets.token_urlsafe(16)
    try:
        db_user = db.upsert_user(google_id, email)
        lachesis_uid = str(db_user["id"])
        # The row's token must be random and discarded, never derived from sid:
        # sid is readable in the cookie and /oauth/token redeems row tokens, so a
        # derived value would turn a stolen cookie into MCP access.
        db.upsert_refresh_token(
            secrets.token_urlsafe(32),
            {
                "user_id": google_id,
                "email": email,
                "lachesis_uid": lachesis_uid,
                "client_id": db.WEB_CLIENT_ID,
                "scope": "web",
                "sid": sid,
            },
            datetime.now(UTC) + timedelta(seconds=_COOKIE_MAX_AGE),
        )
    except Exception as exc:
        logger.warning(
            "web_callback: storing session failed for account=%s: %s", log_id(google_id), exc
        )
        return RedirectResponse(url="/web/login", status_code=302)

    token = create_jwt(google_id, email, lachesis_uid, sid=sid, audience=WEB_AUDIENCE)

    response = RedirectResponse(url="/web/", status_code=302)
    response.set_cookie(
        _COOKIE_NAME,
        token,
        max_age=_COOKIE_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=settings.mcp_base_url.startswith("https"),
    )
    # Clear the state cookie
    response.delete_cookie(_OAUTH_STATE_COOKIE)
    logger.info(
        "web_callback: session established for account=%s lachesis_uid=%s",
        log_id(email),
        lachesis_uid,
    )
    return response


async def web_logout(request: Request) -> Response:
    """GET /web/logout -- revoke web session(s) and clear session cookie."""
    _, user = _get_web_user_status(request)
    everywhere = "everywhere" in request.query_params
    if user:
        if everywhere:
            db.delete_web_sessions(user["sub"])
        elif user["sid"]:
            db.delete_web_sessions(user["sub"], user["sid"])
        location = "/web/login"
    else:
        location = "/web/login?reason=sign-out-everywhere" if everywhere else "/web/login"
    response = RedirectResponse(url=location, status_code=302)
    response.delete_cookie(_COOKIE_NAME)
    return response

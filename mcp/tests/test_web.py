"""Unit tests for mcp/web.py — _extract_section helper and session auth."""

from __future__ import annotations

import logging
import os
import sys
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from httpx import ASGITransport

# Ensure mcp/ is on the path so we can import web directly
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from auth import WEB_AUDIENCE
from web import (
    _COOKIE_NAME,
    _DISCUSS_URL_LIMIT,
    _OAUTH_STATE_COOKIE,
    _discuss_url,
    _get_web_user_status,
    _render,
    _short,
    _until,
)
from web_areas import _extract_section

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_TEST_SECRET = "test-secret"
_TEST_EMAIL = "user@example.com"


def _make_jwt(
    email: str,
    exp_delta_seconds: int = 3600,
    sid: str | None = None,
    audience: str | None = None,
    lachesis_uid: str | None = None,
) -> str:
    """Build a real signed JWT suitable for testing."""
    exp = int(time.time()) + exp_delta_seconds
    payload: dict[str, object] = {"sub": "google-sub", "email": email, "exp": exp}
    if sid is not None:
        payload["sid"] = sid
    if audience is not None:
        payload["aud"] = audience
    if lachesis_uid is not None:
        payload["lachesis_uid"] = lachesis_uid
    return str(jwt.encode(payload, _TEST_SECRET, algorithm="HS256"))


def _make_request(cookie_value: str | None) -> object:
    """Build a minimal fake request with the session cookie set."""
    req = MagicMock()
    req.cookies = {_COOKIE_NAME: cookie_value} if cookie_value else {}
    return req


# ---------------------------------------------------------------------------
# _get_web_user_status unit tests
# ---------------------------------------------------------------------------


def test_get_web_user_status_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("web.settings.secret_key", _TEST_SECRET)
    monkeypatch.setattr("web.settings.allowed_email", _TEST_EMAIL)
    token = _make_jwt(_TEST_EMAIL)
    status, payload = _get_web_user_status(_make_request(token))
    assert status == "ok"
    assert payload is not None
    assert payload["email"] == _TEST_EMAIL


def test_get_web_user_status_expired(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("web.settings.secret_key", _TEST_SECRET)
    monkeypatch.setattr("web.settings.allowed_email", _TEST_EMAIL)
    token = _make_jwt(_TEST_EMAIL, exp_delta_seconds=-1)
    status, payload = _get_web_user_status(_make_request(token))
    assert status == "expired"
    assert payload is None


def test_get_web_user_status_missing_no_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("web.settings.secret_key", _TEST_SECRET)
    monkeypatch.setattr("web.settings.allowed_email", _TEST_EMAIL)
    status, payload = _get_web_user_status(_make_request(None))
    assert status == "missing"
    assert payload is None


def test_get_web_user_status_missing_invalid_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("web.settings.secret_key", _TEST_SECRET)
    monkeypatch.setattr("web.settings.allowed_email", _TEST_EMAIL)
    status, payload = _get_web_user_status(_make_request("not.a.valid.jwt"))
    assert status == "missing"
    assert payload is None


def test_get_web_user_status_missing_wrong_email(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("web.settings.secret_key", _TEST_SECRET)
    monkeypatch.setattr("web.settings.allowed_email", "other@example.com")
    token = _make_jwt(_TEST_EMAIL)
    status, payload = _get_web_user_status(_make_request(token))
    assert status == "missing"
    assert payload is None


# ---------------------------------------------------------------------------
# web_index expired-session route tests
# ---------------------------------------------------------------------------


@pytest.fixture()
def app() -> object:
    from main import app as _app

    return _app


@pytest.mark.asyncio
async def test_web_index_expired_session_redirects_and_clears_cookie(
    app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Expired session on GET /web/ must redirect to login?reason=expired and clear the cookie."""
    monkeypatch.setattr("web.settings.secret_key", _TEST_SECRET)
    monkeypatch.setattr("web.settings.allowed_email", _TEST_EMAIL)
    expired_token = _make_jwt(_TEST_EMAIL, exp_delta_seconds=-1)

    async with httpx.AsyncClient(
        transport=ASGITransport(app=app),  # type: ignore[arg-type]
        base_url="http://test",
        follow_redirects=False,
    ) as client:
        client.cookies.set(_COOKIE_NAME, expired_token)
        resp = await client.get("/web/")

    assert resp.status_code == 302
    assert resp.headers["location"] == "/web/login?reason=expired"
    # Cookie should be cleared (Set-Cookie with max-age=0 or past expiry date)
    set_cookie = resp.headers.get("set-cookie", "")
    assert _COOKIE_NAME in set_cookie
    assert "max-age=0" in set_cookie.lower() or "expires=" in set_cookie.lower()


# ---------------------------------------------------------------------------
# web_login anti-loop guard and expired banner tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_web_login_expired_session_shows_login_page_not_redirect(
    app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Expired session must NOT redirect from login page — that would cause an infinite loop."""
    monkeypatch.setattr("web.settings.secret_key", _TEST_SECRET)
    monkeypatch.setattr("web.settings.allowed_email", _TEST_EMAIL)
    monkeypatch.setattr("web.settings.mcp_base_url", "http://test")
    expired_token = _make_jwt(_TEST_EMAIL, exp_delta_seconds=-1)

    async with httpx.AsyncClient(
        transport=ASGITransport(app=app),  # type: ignore[arg-type]
        base_url="http://test",
        follow_redirects=False,
    ) as client:
        client.cookies.set(_COOKIE_NAME, expired_token)
        resp = await client.get("/web/login?reason=expired")

    assert resp.status_code == 200
    assert "Reconnect with Google" in resp.text
    assert "session has expired" in resp.text.lower()


@pytest.mark.asyncio
async def test_web_login_no_session_shows_default_sign_in(
    app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No session renders the login page with the default 'Sign in with Google' button."""
    monkeypatch.setattr("web.settings.secret_key", _TEST_SECRET)
    monkeypatch.setattr("web.settings.allowed_email", _TEST_EMAIL)
    monkeypatch.setattr("web.settings.mcp_base_url", "http://test")

    async with httpx.AsyncClient(
        transport=ASGITransport(app=app),  # type: ignore[arg-type]
        base_url="http://test",
        follow_redirects=False,
    ) as client:
        resp = await client.get("/web/login")

    assert resp.status_code == 200
    assert "Sign in with Google" in resp.text
    assert "session has expired" not in resp.text.lower()


def test_extracts_section_in_middle():
    body = "## Why\nBecause users need it.\n## What\nA button."
    assert _extract_section(body, "Why") == "Because users need it."


def test_extracts_last_section():
    body = "## Why\nFirst reason.\n## What\nThe deliverable."
    assert _extract_section(body, "What") == "The deliverable."


def test_returns_empty_string_when_section_missing():
    body = "## Why\nSome reason."
    assert _extract_section(body, "What") == ""


def test_returns_empty_string_for_empty_body():
    assert _extract_section("", "Why") == ""


def test_returns_empty_string_for_none_body():
    """post.content can be None when a .md file has no body."""
    assert _extract_section(None, "Why") == ""  # type: ignore[arg-type]


def test_strips_trailing_whitespace():
    body = "## Why\n  Leading and trailing.  \n## What\nX."
    assert _extract_section(body, "Why") == "Leading and trailing."


def test_multiline_section_content():
    body = "## Why\nLine one.\nLine two.\n## What\nX."
    result = _extract_section(body, "Why")
    assert "Line one." in result
    assert "Line two." in result


def test_section_at_start_of_body():
    """No preceding content before first ## — ^ anchor must fire."""
    body = "## Why\nReason here."
    assert _extract_section(body, "Why") == "Reason here."


def test_special_regex_chars_in_heading():
    """re.escape must handle headings containing special regex characters."""
    body = "## Why (v2)\nReason."
    assert _extract_section(body, "Why (v2)") == "Reason."


def test_crlf_line_endings_are_normalized():
    """GitHub files pushed from Windows may have CRLF line endings."""
    body = "## Why\r\nReason with CRLF.\r\n## What\r\nDeliverable."
    assert _extract_section(body, "Why") == "Reason with CRLF."


def test_crlf_last_section():
    body = "## Why\r\nFirst reason.\r\n## What\r\nThe deliverable."
    assert _extract_section(body, "What") == "The deliverable."


# ---------------------------------------------------------------------------
# Audits page
# ---------------------------------------------------------------------------


def _page(area: str, content: dict) -> str:
    response = _render(f"{area}.html", user_email=_TEST_EMAIL, title=area, c=content)
    return bytes(response.body).decode()


def test_dashboard_shows_each_audit_kind_and_capability() -> None:
    audit = {"kind": "security", "due": False, "open_findings": [40]}
    run = {"finished_at": "2026-10-13T09:30:00+00:00", "outcome": "findings"}
    html = _page(
        "audits",
        {
            "repos": [
                {
                    "repo": "owner/filmduel",
                    "audits": [
                        {**audit, "last_run": run},
                        {"kind": "tests", "due": True, "open_findings": [], "last_run": None},
                    ],
                    "capabilities": [{"capability": "backlog", "last_audited": None}],
                }
            ],
            "unreadable": ["owner/gone"],
        },
    )

    assert 'data-kind="security"' in html
    assert 'data-last-run="2026-10-13T09:30:00+00:00"' in html
    assert 'data-open-findings="40"' in html
    assert "findings" in html
    assert 'data-capability="backlog" data-last-audited=""' in html
    assert "never audited" in html
    assert "Could not read the audits of owner/gone." in html


def test_dashboard_says_when_the_audit_history_cannot_be_read() -> None:
    assert "This could not be read." in _page("audits", {"error": True})


# ---------------------------------------------------------------------------
# Discuss in Claude link
# ---------------------------------------------------------------------------


def _question(**overrides: object) -> dict:
    return {
        "id": 7,
        "repo_name": "owner/repo",
        "question": "Which format should the export use?",
        "context": "The importer reads both.",
        "options": ["CSV", "JSON"],
        "blocks": [160],
        **overrides,
    }


def _message(url: str) -> str:
    [message] = parse_qs(urlsplit(url).query)["q"]
    return message


def test_discuss_url_cuts_the_context_before_the_options() -> None:
    url = _discuss_url(_question(context="x" * 10_000))

    assert len(url) <= _DISCUSS_URL_LIMIT
    message = _message(url)
    assert "x…" in message
    assert "- CSV\n- JSON" in message
    assert "answer_question tool (repo owner/repo, id 7" in message


def test_discuss_url_never_cuts_the_question() -> None:
    question = "Which? " * 2_000

    message = _message(_discuss_url(_question(question=question, options=["y" * 5_000])))

    assert question in message
    assert "Context:" not in message
    assert "Options:" not in message
    assert "owner/repo" in message


def test_discuss_link_opens_in_a_new_tab() -> None:
    question = _question(kind="clarification", waited="2h")
    html = _page(
        "questions",
        {"questions": [{**question, "discuss_url": "u"}], "issues": [], "unreadable": []},
    )

    assert 'data-discuss="7" href="u" target="_blank" rel="noopener"' in html


# ---------------------------------------------------------------------------
# Dashboard cards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("number", "shown"),
    [(0, "0"), (999, "999"), (1_500, "1.5K"), (42_000_000, "42M"), (2_340_000_000, "2.3B")],
)
def test_short_numbers(number: int, shown: str) -> None:
    assert _short(number) == shown


def test_until_counts_days_then_hours() -> None:
    now = datetime.now(UTC)
    assert _until(now + timedelta(days=5, minutes=1)) == "5d"
    assert _until((now + timedelta(hours=3, minutes=1)).isoformat()) == "3h"


@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("/web/cards/projects", 401),
        ("/web/cards/unknown", 404),
        ("/web/unknown", 404),
        ("/web/fuel", 302),
        ("/web/projects/owner/repo", 302),
    ],
)
async def test_signed_out_requests_get_no_data(app: object, path: str, status: int) -> None:
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app),  # type: ignore[arg-type]
        base_url="http://test",
        follow_redirects=False,
    ) as client:
        resp = await client.get(path)

    assert resp.status_code == status


# ---------------------------------------------------------------------------
# Web sign-in callback
# ---------------------------------------------------------------------------


@pytest.fixture()
def web_sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("web.settings.secret_key", _TEST_SECRET)
    monkeypatch.setattr("web.settings.mcp_base_url", "https://lachesis.example.com")


@pytest.mark.parametrize(
    ("query", "state_cookie", "exchanged"),
    [
        ("code=gc&state=other", "st", False),
        ("code=gc&state=st", None, False),
        ("code=gc&state=st&error=access_denied", "st", False),
        ("state=st", "st", False),
        ("code=gc&state=st", "st", True),
    ],
    ids=["state_differs", "no_state_cookie", "google_error", "no_code", "exchange_refused"],
)
async def test_web_callback_refuses_an_unverified_sign_in(
    app: object, web_sign_in: None, query: str, state_cookie: str | None, exchanged: bool
) -> None:
    cookies = {_OAUTH_STATE_COOKIE: state_cookie} if state_cookie else {}

    with patch("web.exchange_google_code", new=AsyncMock(return_value=None)) as exchange:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
            cookies=cookies,
            follow_redirects=False,
        ) as client:
            resp = await client.get(f"/web/callback?{query}")

    assert resp.status_code == 302
    assert resp.headers["location"] == "/web/login"
    assert not any(_COOKIE_NAME in cookie for cookie in resp.headers.get_list("set-cookie"))
    assert exchange.called is exchanged


@pytest.mark.parametrize(
    "raw_error",
    ["access_denied\r\nWARNING: forged", "a" * 150],
    ids=["crlf_forging", "too_long"],
)
async def test_web_callback_does_not_log_raw_google_error(
    app: object,
    web_sign_in: None,
    caplog: pytest.LogCaptureFixture,
    raw_error: str,
) -> None:
    with caplog.at_level(logging.WARNING, logger="web"):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
            cookies={_OAUTH_STATE_COOKIE: "st"},
            follow_redirects=False,
        ) as client:
            resp = await client.get(
                "/web/callback", params={"code": "gc", "state": "st", "error": raw_error}
            )

    assert resp.status_code == 302
    assert resp.headers["location"] == "/web/login"
    assert not any(_COOKIE_NAME in cookie for cookie in resp.headers.get_list("set-cookie"))
    assert caplog.records
    for record in caplog.records:
        message = record.getMessage()
        assert "\n" not in message
        assert "\r" not in message
        assert "a" * 101 not in message


async def test_web_callback_starts_a_secure_session(app: object, web_sign_in: None) -> None:
    user = {"id": "g", "email": _TEST_EMAIL}

    with (
        patch("web.exchange_google_code", new=AsyncMock(return_value=user)),
        patch("web.db.upsert_user", return_value={"id": "db-uuid"}),
        patch("web.db.create_web_session"),
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
            cookies={_OAUTH_STATE_COOKIE: "st"},
            follow_redirects=False,
        ) as client:
            resp = await client.get("/web/callback?code=gc&state=st")

    assert resp.status_code == 302
    assert resp.headers["location"] == "/web/"
    cookies = {c.split("=", 1)[0]: c for c in resp.headers.get_list("set-cookie")}
    session = cookies[_COOKIE_NAME]
    attributes = {part.strip().lower() for part in session.split(";")[1:]}
    assert {"httponly", "secure", "samesite=lax"} <= attributes
    token = session.split(";")[0].split("=", 1)[1]
    claims = jwt.decode(token, _TEST_SECRET, algorithms=["HS256"], audience=WEB_AUDIENCE)
    assert claims["email"] == _TEST_EMAIL
    assert claims["lachesis_uid"] == "db-uuid"
    assert "max-age=0" in cookies[_OAUTH_STATE_COOKIE].lower()


@pytest.mark.parametrize(("path", "status"), [("/web/fuel", 302), ("/web/cards/projects", 401)])
async def test_the_web_view_refuses_a_factory_token(
    app: object, monkeypatch: pytest.MonkeyPatch, path: str, status: int
) -> None:
    monkeypatch.setattr("web.settings.secret_key", _TEST_SECRET)
    monkeypatch.setattr("web.settings.allowed_email", _TEST_EMAIL)
    author = {"lachesis_uid": "db-uuid", "google_id": "g", "email": _TEST_EMAIL}

    with patch("db.resolve_factory_token", return_value=author):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
            cookies={_COOKIE_NAME: "lft_valid"},
            follow_redirects=False,
        ) as client:
            resp = await client.get(path)

    assert resp.status_code == status
    if status == 302:
        assert resp.headers["location"] == "/web/login"


# ---------------------------------------------------------------------------
# Web session persistence and revocation tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_web_callback_stores_web_session_and_mints_scoped_cookie(
    app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("web.settings.secret_key", _TEST_SECRET)
    monkeypatch.setattr("web.settings.allowed_email", _TEST_EMAIL)
    monkeypatch.setattr("web.settings.mcp_base_url", "http://test")

    before = datetime.now(UTC)
    with (
        patch(
            "web.exchange_google_code",
            new=AsyncMock(return_value={"id": "google-sub", "email": _TEST_EMAIL}),
        ),
        patch("web.db.upsert_user", return_value={"id": "db-uid-1"}),
        patch("web.db.create_web_session") as mock_create_session,
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            client.cookies.set(_OAUTH_STATE_COOKIE, "state-1")
            resp = await client.get("/web/callback?code=code-1&state=state-1")
    after = datetime.now(UTC)

    assert resp.status_code == 302
    assert resp.headers["location"] == "/web/"
    cookie_token = resp.cookies.get(_COOKIE_NAME)
    assert cookie_token is not None

    claims = jwt.decode(cookie_token, options={"verify_signature": False})
    assert claims["aud"] == WEB_AUDIENCE
    assert claims["sid"]

    mock_create_session.assert_called_once()
    user_id, email, lachesis_uid, sid, expires = mock_create_session.call_args[0]
    assert (user_id, email, lachesis_uid, sid) == (
        "google-sub",
        _TEST_EMAIL,
        "db-uid-1",
        claims["sid"],
    )
    assert before + timedelta(days=7) <= expires <= after + timedelta(days=7)


@pytest.mark.asyncio
@pytest.mark.parametrize("failing_fn", ["web.db.upsert_user", "web.db.create_web_session"])
async def test_web_callback_sets_no_cookie_when_db_fails(
    app: object, monkeypatch: pytest.MonkeyPatch, failing_fn: str
) -> None:
    monkeypatch.setattr("web.settings.secret_key", _TEST_SECRET)
    monkeypatch.setattr("web.settings.allowed_email", _TEST_EMAIL)
    monkeypatch.setattr("web.settings.mcp_base_url", "http://test")

    with (
        patch(
            "web.exchange_google_code",
            new=AsyncMock(return_value={"id": "google-sub", "email": _TEST_EMAIL}),
        ),
        patch("web.db.upsert_user", return_value={"id": "db-uid-1"}),
        patch("web.db.create_web_session"),
        patch(failing_fn, side_effect=RuntimeError("db down")),
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            client.cookies.set(_OAUTH_STATE_COOKIE, "state-1")
            resp = await client.get("/web/callback?code=code-1&state=state-1")

    assert resp.status_code == 302
    assert resp.headers["location"] == "/web/login"
    assert _COOKIE_NAME not in resp.cookies


@pytest.mark.asyncio
async def test_revoked_web_session_cookie_is_redirected_to_login(
    app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("web.settings.secret_key", _TEST_SECRET)
    monkeypatch.setattr("web.settings.allowed_email", _TEST_EMAIL)
    token = _make_jwt(
        _TEST_EMAIL, sid="revoked-sid", audience=WEB_AUDIENCE, lachesis_uid="db-uid-1"
    )

    with patch("web.db.get_refresh_token_by_sid", return_value=None) as lookup:
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            client.cookies.set(_COOKIE_NAME, token)
            resp = await client.get("/web/")

    lookup.assert_called_once_with("google-sub", "revoked-sid")
    assert resp.status_code == 302
    assert resp.headers["location"] == "/web/login"


def test_get_web_user_status_propagates_db_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("web.settings.secret_key", _TEST_SECRET)
    monkeypatch.setattr("web.settings.allowed_email", _TEST_EMAIL)
    token = _make_jwt(_TEST_EMAIL, sid="sid-1", audience=WEB_AUDIENCE)

    with (
        patch("web.db.get_refresh_token_by_sid", side_effect=RuntimeError("db down")),
        pytest.raises(RuntimeError, match="db down"),
    ):
        _get_web_user_status(_make_request(token))


@pytest.mark.asyncio
async def test_web_logout_revokes_only_current_sid(
    app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("web.settings.secret_key", _TEST_SECRET)
    monkeypatch.setattr("web.settings.allowed_email", _TEST_EMAIL)
    token = _make_jwt(_TEST_EMAIL, sid="sid-1", audience=WEB_AUDIENCE)

    with (
        patch("web.db.get_refresh_token_by_sid", return_value={"sid": "sid-1"}),
        patch("web.db.delete_web_sessions") as mock_delete,
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            client.cookies.set(_COOKIE_NAME, token)
            resp = await client.get("/web/logout")

    assert resp.status_code == 302
    assert resp.headers["location"] == "/web/login"
    mock_delete.assert_called_once_with("google-sub", "sid-1")


@pytest.mark.asyncio
async def test_web_logout_everywhere_revokes_all_web_sessions(
    app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("web.settings.secret_key", _TEST_SECRET)
    monkeypatch.setattr("web.settings.allowed_email", _TEST_EMAIL)
    token = _make_jwt(_TEST_EMAIL, sid="sid-1", audience=WEB_AUDIENCE)

    with (
        patch("web.db.get_refresh_token_by_sid", return_value={"sid": "sid-1"}),
        patch("web.db.delete_web_sessions") as mock_delete,
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            client.cookies.set(_COOKIE_NAME, token)
            resp = await client.get("/web/logout?everywhere=1")

    assert resp.status_code == 302
    assert resp.headers["location"] == "/web/login"
    mock_delete.assert_called_once_with("google-sub")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token", "rt_row"),
    [
        (_make_jwt(_TEST_EMAIL), None),
        (_make_jwt(_TEST_EMAIL, sid="gone-sid", audience=WEB_AUDIENCE), None),
        ("not.a.jwt", None),
        (None, None),
    ],
)
async def test_web_logout_deletes_nothing_without_live_sid(
    app: object,
    monkeypatch: pytest.MonkeyPatch,
    token: str | None,
    rt_row: dict | None,
) -> None:
    monkeypatch.setattr("web.settings.secret_key", _TEST_SECRET)
    monkeypatch.setattr("web.settings.allowed_email", _TEST_EMAIL)

    with (
        patch("web.db.get_refresh_token_by_sid", return_value=rt_row),
        patch("web.db.delete_web_sessions") as mock_delete,
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            if token is not None:
                client.cookies.set(_COOKIE_NAME, token)
            resp = await client.get("/web/logout")

    assert resp.status_code == 302
    mock_delete.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token",
    [
        _make_jwt(_TEST_EMAIL, exp_delta_seconds=-1, sid="expired-sid", audience=WEB_AUDIENCE),
        _make_jwt(_TEST_EMAIL, sid="gone-sid", audience=WEB_AUDIENCE),
        "not.a.jwt",
        None,
    ],
)
async def test_web_logout_everywhere_without_live_session_warns_and_deletes_nothing(
    app: object,
    monkeypatch: pytest.MonkeyPatch,
    token: str | None,
) -> None:
    monkeypatch.setattr("web.settings.secret_key", _TEST_SECRET)
    monkeypatch.setattr("web.settings.allowed_email", _TEST_EMAIL)

    with (
        patch("web.db.get_refresh_token_by_sid", return_value=None),
        patch("web.db.delete_web_sessions") as mock_delete,
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            if token is not None:
                client.cookies.set(_COOKIE_NAME, token)
            resp = await client.get("/web/logout?everywhere=1")

    assert resp.status_code == 302
    assert resp.headers["location"] == "/web/login?reason=sign-out-everywhere"
    set_cookie = resp.headers.get("set-cookie", "")
    assert _COOKIE_NAME in set_cookie
    assert "max-age=0" in set_cookie.lower() or "expires=" in set_cookie.lower()
    mock_delete.assert_not_called()


@pytest.mark.asyncio
async def test_web_login_sign_out_everywhere_reason_explains_click_signed_out_nothing(
    app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("web.settings.secret_key", _TEST_SECRET)
    monkeypatch.setattr("web.settings.allowed_email", _TEST_EMAIL)
    monkeypatch.setattr("web.settings.mcp_base_url", "http://test")

    async with httpx.AsyncClient(
        transport=ASGITransport(app=app),  # type: ignore[arg-type]
        base_url="http://test",
        follow_redirects=False,
    ) as client:
        resp = await client.get("/web/login?reason=sign-out-everywhere")

    assert resp.status_code == 200
    assert "already signed out here" in resp.text.lower()
    assert "this click signed out no other sessions" in resp.text.lower()
    assert "other sessions were not signed out" not in resp.text.lower()
    assert "sign out everywhere" in resp.text.lower()
    assert "session has expired" not in resp.text.lower()
    assert "Sign in with Google" in resp.text


def test_base_template_renders_sign_out_everywhere_link_when_signed_in() -> None:
    signed_in = _page("audits", {"error": True})
    assert 'href="/web/logout"' in signed_in
    assert 'href="/web/logout?everywhere=1"' in signed_in

    signed_out = bytes(
        _render("login.html", user_email=None, login_url="/g", expired=False).body
    ).decode()
    assert "/web/logout" not in signed_out


@pytest.mark.parametrize("upsert_fails", [False, True])
async def test_web_callback_never_logs_email_or_google_id(
    app: object,
    web_sign_in: None,
    caplog: pytest.LogCaptureFixture,
    upsert_fails: bool,
) -> None:
    google_id = "google-sub-987654321"
    user = {"id": google_id, "email": _TEST_EMAIL}
    upsert_patch = (
        patch("web.db.upsert_user", side_effect=RuntimeError("db down"))
        if upsert_fails
        else patch("web.db.upsert_user", return_value={"id": "db-uuid"})
    )

    with (
        patch("web.exchange_google_code", new=AsyncMock(return_value=user)),
        upsert_patch,
        patch("web.db.create_web_session"),
        caplog.at_level(logging.INFO, logger="web"),
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
            cookies={_OAUTH_STATE_COOKIE: "st"},
            follow_redirects=False,
        ) as client:
            resp = await client.get("/web/callback?code=gc&state=st")

    assert resp.status_code == 302
    assert caplog.records
    assert _TEST_EMAIL not in caplog.text
    assert google_id not in caplog.text


async def test_web_route_never_logs_sub_when_lachesis_uid_missing(
    app: object,
    web_sign_in: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr("web.settings.allowed_email", _TEST_EMAIL)
    monkeypatch.setattr("auth.settings.secret_key", _TEST_SECRET)
    monkeypatch.setattr("auth.settings.allowed_email", _TEST_EMAIL)
    google_sub = "google-sub-987654321"
    token = str(
        jwt.encode(
            {
                "sub": google_sub,
                "email": _TEST_EMAIL,
                "exp": int(time.time()) + 3600,
                "aud": WEB_AUDIENCE,
                "sid": "sid-1",
            },
            _TEST_SECRET,
            algorithm="HS256",
        )
    )

    with (
        patch("web.db.get_refresh_token_by_sid", return_value={"sid": "sid-1"}),
        caplog.at_level(logging.WARNING, logger="web"),
    ):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app),  # type: ignore[arg-type]
            base_url="http://test",
            cookies={_COOKIE_NAME: token},
            follow_redirects=False,
        ) as client:
            resp = await client.get("/web/")

    assert resp.status_code == 302
    assert "no lachesis_uid" in caplog.text
    assert google_sub not in caplog.text
    assert _TEST_EMAIL not in caplog.text

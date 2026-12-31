"""Sessions: surviving restarts, rotating refresh tokens, and ending web sessions."""

from __future__ import annotations

import base64
import hashlib
import html
import re
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx

from harness import Lachesis, issuing_as_of, scenario

REDIRECT_URI = "http://localhost:9/cb"
VERIFIER = "v" * 50
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
)


def _query(url: str) -> dict[str, str]:
    return {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}


async def _sign_in_oauth_client(lachesis: Lachesis) -> str:
    """Complete an OAuth client sign-in and return its initial refresh token."""
    async with httpx.AsyncClient(
        base_url=lachesis.base_url, timeout=30, follow_redirects=False
    ) as browser:
        client = (
            await browser.post(
                "/oauth/register",
                json={"client_name": "Session Client", "redirect_uris": [REDIRECT_URI]},
            )
        ).json()
        authorize = await browser.get(
            "/oauth/authorize",
            params={
                "client_id": client["client_id"],
                "redirect_uri": REDIRECT_URI,
                "code_challenge": CHALLENGE,
                "code_challenge_method": "S256",
                "state": "s",
                "response_type": "code",
            },
        )
        consent = await browser.get(authorize.headers["location"])
        fields = dict(re.findall(r'name="(flow_key|csrf)" value="([^"]+)"', consent.text))
        approved = await browser.post(
            "/oauth/authorize/approve", data={**fields, "decision": "approve"}
        )
        state = _query(approved.headers["location"])["state"]
        callback = await browser.get("/oauth/callback", params={"code": "g", "state": state})
        code = _query(callback.headers["location"])["code"]
        token = await browser.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "client_id": client["client_id"],
                "code_verifier": VERIFIER,
            },
        )
        assert token.status_code == 200, token.text
        return token.json()["refresh_token"]


async def _refresh(lachesis: Lachesis, refresh_token: str) -> httpx.Response:
    async with httpx.AsyncClient(base_url=lachesis.base_url, timeout=30) as http:
        return await http.post(
            "/oauth/token",
            data={"grant_type": "refresh_token", "refresh_token": refresh_token},
        )


async def _web_sign_in(browser: httpx.AsyncClient) -> None:
    login = await browser.get("/web/login")
    match = re.search(r'href="(https://accounts\.google\.com[^"]+)"', login.text)
    assert match is not None, login.text
    state = _query(html.unescape(match.group(1)))["state"]
    callback = await browser.get("/web/callback", params={"code": "g", "state": state})
    assert callback.status_code == 302, callback.text


@scenario("access", "Deploy overnight")
async def test_deploy_overnight(lachesis: Lachesis) -> None:
    before = await lachesis.call_tool("read_fuel", {})
    assert not before.is_error, before.text

    await lachesis.restart()

    after = await lachesis.call_tool("read_fuel", {})
    assert not after.is_error, after.text
    assert "reserve_percent" in after.text


@scenario("access", "Retry straight after a refresh")
async def test_retry_straight_after_a_refresh(lachesis: Lachesis) -> None:
    first = await _sign_in_oauth_client(lachesis)
    rotated = await _refresh(lachesis, first)
    assert rotated.status_code == 200, rotated.text
    second = rotated.json()["refresh_token"]

    retry = await _refresh(lachesis, first)
    continued = await _refresh(lachesis, second)

    assert retry.status_code == 400
    assert continued.status_code == 200, continued.text


@scenario("access", "Replaced token reused later")
async def test_replaced_token_reused_later(lachesis: Lachesis) -> None:
    assert lachesis.database is not None
    first = await _sign_in_oauth_client(lachesis)
    rotated = await _refresh(lachesis, first)
    assert rotated.status_code == 200, rotated.text
    second = rotated.json()["refresh_token"]
    lachesis.database.age_refresh_tokens(timedelta(seconds=61))

    reused = await _refresh(lachesis, first)
    revoked = await _refresh(lachesis, second)

    assert reused.status_code == 400
    assert revoked.status_code == 400


@scenario("access", "Signing out")
async def test_signing_out(lachesis: Lachesis) -> None:
    async with httpx.AsyncClient(
        base_url=lachesis.base_url, timeout=30, follow_redirects=False
    ) as browser:
        await _web_sign_in(browser)
        while_signed_in = await browser.get("/web/")
        await browser.get("/web/logout")
        after_sign_out = await browser.get("/web/")

    assert while_signed_in.status_code == 200
    assert after_sign_out.status_code == 302
    assert after_sign_out.headers["location"].startswith("/web/login")


@scenario("access", "Session a week old")
async def test_session_a_week_old(lachesis: Lachesis) -> None:
    async with httpx.AsyncClient(
        base_url=lachesis.base_url, timeout=30, follow_redirects=False
    ) as fresh_browser:
        with issuing_as_of(timedelta(days=6, hours=23)):
            await _web_sign_in(fresh_browser)
        almost_week = await fresh_browser.get("/web/")

    async with httpx.AsyncClient(
        base_url=lachesis.base_url, timeout=30, follow_redirects=False
    ) as expired_browser:
        with issuing_as_of(timedelta(days=7, seconds=1)):
            await _web_sign_in(expired_browser)
        past_week = await expired_browser.get("/web/")

    assert almost_week.status_code == 200
    assert past_week.status_code == 302
    assert past_week.headers["location"].startswith("/web/login")

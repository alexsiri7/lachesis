"""Sessions: surviving restarts, rotating refresh tokens, and ending web sessions."""

from __future__ import annotations

import html
import re
from datetime import timedelta

import httpx

from harness import Lachesis, issuing_as_of, scenario
from harness.signin import query_params, sign_in_oauth_client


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
    state = query_params(html.unescape(match.group(1)))["state"]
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
    first = await sign_in_oauth_client(lachesis)
    rotated = await _refresh(lachesis, first)
    assert rotated.status_code == 200, rotated.text
    second = rotated.json()["refresh_token"]

    retry = await _refresh(lachesis, first)
    continued = await _refresh(lachesis, second)

    assert retry.status_code == 400
    assert continued.status_code == 200, continued.text


@scenario("access", "Replaced token reused later")
async def test_replaced_token_reused_later(lachesis: Lachesis) -> None:
    first = await sign_in_oauth_client(lachesis)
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

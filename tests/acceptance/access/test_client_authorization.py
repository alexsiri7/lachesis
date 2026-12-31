"""Client authorization: single-account allowlist, consent, redirects, PKCE and codes."""

from __future__ import annotations

import base64
import hashlib
import re
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

from harness import Lachesis, issuing_as_of, scenario, second_app

REDIRECT_URI = "http://localhost:9/cb"
VERIFIER = "v" * 50
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
)


def _query(url: str) -> dict[str, str]:
    return {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}


def _browser(lachesis: Lachesis) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=lachesis.base_url, timeout=30, follow_redirects=False)


async def _register(
    browser: httpx.AsyncClient,
    *,
    client_name: str = "Widget",
    redirect_uri: str = REDIRECT_URI,
) -> dict[str, Any]:
    response = await browser.post(
        "/oauth/register",
        json={"client_name": client_name, "redirect_uris": [redirect_uri]},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _consent_page(
    browser: httpx.AsyncClient,
    client_id: str,
    *,
    redirect_uri: str = REDIRECT_URI,
) -> httpx.Response:
    authorize = await browser.get(
        "/oauth/authorize",
        params={
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
            "state": "client-state",
            "response_type": "code",
        },
    )
    assert authorize.status_code == 302, authorize.text
    return await browser.get(authorize.headers["location"])


async def _decide(
    browser: httpx.AsyncClient, consent: httpx.Response, decision: str
) -> httpx.Response:
    fields = dict(re.findall(r'name="(flow_key|csrf)" value="([^"]+)"', consent.text))
    return await browser.post("/oauth/authorize/approve", data={**fields, "decision": decision})


async def _callback(browser: httpx.AsyncClient, google_redirect: httpx.Response) -> httpx.Response:
    state = _query(google_redirect.headers["location"])["state"]
    return await browser.get("/oauth/callback", params={"code": "google-code", "state": state})


async def _issue_code(lachesis: Lachesis, browser: httpx.AsyncClient) -> tuple[dict[str, Any], str]:
    client = await _register(browser)
    consent = await _consent_page(browser, client["client_id"])
    approved = await _decide(browser, consent, "approve")
    callback = await _callback(browser, approved)
    assert callback.status_code == 302, callback.text
    return client, _query(callback.headers["location"])["code"]


async def _exchange(
    browser: httpx.AsyncClient, client: dict[str, Any], code: str, *, verifier: str = VERIFIER
) -> httpx.Response:
    return await browser.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "client_id": client["client_id"],
            "code_verifier": verifier,
        },
    )


@scenario("access", "Another Google account")
async def test_another_google_account(lachesis: Lachesis) -> None:
    assert lachesis.google is not None
    lachesis.google.email = "stranger@example.com"

    async with _browser(lachesis) as browser:
        client = await _register(browser)
        consent = await _consent_page(browser, client["client_id"])
        approved = await _decide(browser, consent, "approve")
        callback = await _callback(browser, approved)

    assert callback.status_code == 403
    assert "location" not in callback.headers


@scenario("access", "No author account configured")
def test_no_author_account_configured(lachesis: Lachesis, tmp_path: Path) -> None:
    headers = {
        "Authorization": f"Bearer {lachesis.token}",
        "Accept": "application/json, text/event-stream",
    }
    initialize = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    }

    with second_app(tmp_path / "configured", {}) as configured_url:
        accepted = httpx.post(f"{configured_url}/mcp", json=initialize, headers=headers)
    with second_app(tmp_path / "unconfigured", {"ALLOWED_EMAIL": ""}) as unconfigured_url:
        refused = httpx.post(f"{unconfigured_url}/mcp", json=initialize, headers=headers)

    assert accepted.status_code == 200, accepted.text
    assert refused.status_code == 401, refused.text


@scenario("access", "Client approved")
async def test_client_approved(lachesis: Lachesis) -> None:
    async with _browser(lachesis) as browser:
        client = await _register(browser, client_name="Widget <b>")
        consent = await _consent_page(browser, client["client_id"])
        approved = await _decide(browser, consent, "approve")

    assert consent.status_code == 200
    assert "Widget &lt;b&gt;" in consent.text
    assert "Widget <b>" not in consent.text
    assert "localhost" in consent.text
    assert approved.status_code == 302
    assert urlsplit(approved.headers["location"]).netloc == "accounts.google.com"


@scenario("access", "Another browser finishes the sign-in")
async def test_another_browser_finishes_the_sign_in(lachesis: Lachesis) -> None:
    async with _browser(lachesis) as browser, _browser(lachesis) as other_browser:
        client = await _register(browser)
        consent = await _consent_page(browser, client["client_id"])
        approved = await _decide(browser, consent, "approve")
        callback = await _callback(other_browser, approved)

    assert callback.status_code == 400
    assert "location" not in callback.headers


@scenario("access", "Client denied")
async def test_client_denied(lachesis: Lachesis) -> None:
    async with _browser(lachesis) as browser:
        client = await _register(browser)
        consent = await _consent_page(browser, client["client_id"])
        denied = await _decide(browser, consent, "deny")

    assert denied.status_code == 302
    location = denied.headers["location"]
    assert location.startswith(REDIRECT_URI)
    assert _query(location)["error"] == "access_denied"
    assert "code" not in _query(location)


@scenario("access", "Unregistered redirect address")
async def test_unregistered_redirect_address(lachesis: Lachesis) -> None:
    async with _browser(lachesis) as browser:
        client = await _register(browser)
        response = await browser.get(
            "/oauth/authorize",
            params={
                "client_id": client["client_id"],
                "redirect_uri": "https://evil.example/cb",
                "code_challenge": CHALLENGE,
            },
        )

    assert response.status_code == 400


@scenario("access", "Redirect address without https")
async def test_redirect_address_without_https(lachesis: Lachesis) -> None:
    remote_http = "http://other.example/cb"
    async with _browser(lachesis) as browser:
        client = await _register(browser, redirect_uri=remote_http)
        consent = await _consent_page(browser, client["client_id"], redirect_uri=remote_http)

    assert consent.status_code == 400
    assert "Approve" not in consent.text


@scenario("access", "Oversized registration")
async def test_oversized_registration(lachesis: Lachesis) -> None:
    oversized = b'{"client_name":"' + b"x" * 17_000 + b'"}'
    async with _browser(lachesis) as browser:
        response = await browser.post("/oauth/register", content=oversized)

    assert response.status_code == 413


@scenario("access", "Code exchanged twice")
async def test_code_exchanged_twice(lachesis: Lachesis) -> None:
    async with _browser(lachesis) as browser:
        client, code = await _issue_code(lachesis, browser)
        first = await _exchange(browser, client, code)
        second = await _exchange(browser, client, code)

    assert first.status_code == 200, first.text
    assert second.status_code == 400


@scenario("access", "Wrong PKCE verifier")
async def test_wrong_pkce_verifier(lachesis: Lachesis) -> None:
    async with _browser(lachesis) as browser:
        client, code = await _issue_code(lachesis, browser)
        wrong = await _exchange(browser, client, code, verifier="w" * 50)
        right = await _exchange(browser, client, code, verifier=VERIFIER)

    assert wrong.status_code == 400
    assert right.status_code == 400


@scenario("access", "Code left too long")
async def test_code_left_too_long(lachesis: Lachesis) -> None:
    async with _browser(lachesis) as browser:
        client = await _register(browser)
        consent = await _consent_page(browser, client["client_id"])
        approved = await _decide(browser, consent, "approve")
        with issuing_as_of(timedelta(minutes=10, seconds=1)):
            callback = await _callback(browser, approved)
        code = _query(callback.headers["location"])["code"]
        exchanged = await _exchange(browser, client, code)

    assert exchanged.status_code == 400

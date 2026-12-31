"""Client authorization: single-account allowlist, consent, redirects, PKCE and codes."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from harness import Lachesis, issuing_as_of, scenario, second_app
from harness.signin import (
    OAUTH_REDIRECT_URI,
    PKCE_CHALLENGE,
    PKCE_VERIFIER,
    exchange_oauth_code,
    issue_oauth_code,
    oauth_browser,
    oauth_callback,
    oauth_consent_page,
    oauth_decide,
    query_params,
    register_oauth_client,
)


@scenario("access", "Another Google account")
async def test_another_google_account(lachesis: Lachesis) -> None:
    lachesis.google.email = "stranger@example.com"

    async with oauth_browser(lachesis) as browser:
        client = await register_oauth_client(browser)
        consent = await oauth_consent_page(browser, client["client_id"])
        approved = await oauth_decide(browser, consent, "approve")
        callback = await oauth_callback(browser, approved)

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
    async with oauth_browser(lachesis) as browser:
        client = await register_oauth_client(browser, client_name="Widget <b>")
        consent = await oauth_consent_page(browser, client["client_id"])
        approved = await oauth_decide(browser, consent, "approve")

    assert consent.status_code == 200
    assert "Widget &lt;b&gt;" in consent.text
    assert "Widget <b>" not in consent.text
    assert "localhost" in consent.text
    assert approved.status_code == 302
    assert urlsplit(approved.headers["location"]).netloc == "accounts.google.com"


@scenario("access", "Another browser finishes the sign-in")
async def test_another_browser_finishes_the_sign_in(lachesis: Lachesis) -> None:
    async with oauth_browser(lachesis) as browser, oauth_browser(lachesis) as other_browser:
        client = await register_oauth_client(browser)
        consent = await oauth_consent_page(browser, client["client_id"])
        approved = await oauth_decide(browser, consent, "approve")
        callback = await oauth_callback(other_browser, approved)

    assert callback.status_code == 400
    assert "location" not in callback.headers


@scenario("access", "Client denied")
async def test_client_denied(lachesis: Lachesis) -> None:
    async with oauth_browser(lachesis) as browser:
        client = await register_oauth_client(browser)
        consent = await oauth_consent_page(browser, client["client_id"])
        denied = await oauth_decide(browser, consent, "deny")

    assert denied.status_code == 302
    location = denied.headers["location"]
    assert location.startswith(OAUTH_REDIRECT_URI)
    assert query_params(location)["error"] == "access_denied"
    assert "code" not in query_params(location)


@scenario("access", "Unregistered redirect address")
async def test_unregistered_redirect_address(lachesis: Lachesis) -> None:
    async with oauth_browser(lachesis) as browser:
        client = await register_oauth_client(browser)
        response = await browser.get(
            "/oauth/authorize",
            params={
                "client_id": client["client_id"],
                "redirect_uri": "https://evil.example/cb",
                "code_challenge": PKCE_CHALLENGE,
            },
        )

    assert response.status_code == 400


@scenario("access", "Redirect address without https")
async def test_redirect_address_without_https(lachesis: Lachesis) -> None:
    remote_http = "http://other.example/cb"
    async with oauth_browser(lachesis) as browser:
        client = await register_oauth_client(browser, redirect_uri=remote_http)
        consent = await oauth_consent_page(browser, client["client_id"], redirect_uri=remote_http)

    assert consent.status_code == 400
    assert "Approve" not in consent.text


@scenario("access", "Oversized registration")
async def test_oversized_registration(lachesis: Lachesis) -> None:
    oversized = b'{"client_name":"' + b"x" * 17_000 + b'"}'
    async with oauth_browser(lachesis) as browser:
        response = await browser.post("/oauth/register", content=oversized)

    assert response.status_code == 413


@scenario("access", "Code exchanged twice")
async def test_code_exchanged_twice(lachesis: Lachesis) -> None:
    async with oauth_browser(lachesis) as browser:
        client, code = await issue_oauth_code(browser)
        first = await exchange_oauth_code(browser, client, code)
        second = await exchange_oauth_code(browser, client, code)

    assert first.status_code == 200, first.text
    assert second.status_code == 400


@scenario("access", "Wrong PKCE verifier")
async def test_wrong_pkce_verifier(lachesis: Lachesis) -> None:
    async with oauth_browser(lachesis) as browser:
        client, code = await issue_oauth_code(browser)
        wrong = await exchange_oauth_code(browser, client, code, verifier="w" * 50)
        right = await exchange_oauth_code(browser, client, code, verifier=PKCE_VERIFIER)

    assert wrong.status_code == 400
    assert right.status_code == 400


@scenario("access", "Code left too long")
async def test_code_left_too_long(lachesis: Lachesis) -> None:
    async with oauth_browser(lachesis) as browser:
        client = await register_oauth_client(browser)
        consent = await oauth_consent_page(browser, client["client_id"])
        approved = await oauth_decide(browser, consent, "approve")
        with issuing_as_of(timedelta(minutes=10, seconds=1)):
            callback = await oauth_callback(browser, approved)
        code = query_params(callback.headers["location"])["code"]
        exchanged = await exchange_oauth_code(browser, client, code)

    assert exchanged.status_code == 400

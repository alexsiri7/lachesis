"""Shared OAuth client authorization and PKCE sign-in helpers for acceptance tests."""

from __future__ import annotations

import base64
import hashlib
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

from harness.client import Lachesis

OAUTH_REDIRECT_URI = "http://localhost:9/cb"
PKCE_VERIFIER = "v" * 50
PKCE_CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(PKCE_VERIFIER.encode()).digest()).rstrip(b"=").decode()
)


def query_params(url: str) -> dict[str, str]:
    """Return single-valued query parameters from *url*."""
    return {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}


def oauth_browser(lachesis: Lachesis) -> httpx.AsyncClient:
    """Return an HTTP client acting as a browser without automatic redirects."""
    return httpx.AsyncClient(base_url=lachesis.base_url, timeout=30, follow_redirects=False)


async def register_oauth_client(
    browser: httpx.AsyncClient,
    *,
    client_name: str = "Widget",
    redirect_uri: str = OAUTH_REDIRECT_URI,
) -> dict[str, Any]:
    response = await browser.post(
        "/oauth/register",
        json={"client_name": client_name, "redirect_uris": [redirect_uri]},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def oauth_consent_page(
    browser: httpx.AsyncClient,
    client_id: str,
    *,
    redirect_uri: str = OAUTH_REDIRECT_URI,
) -> httpx.Response:
    authorize = await browser.get(
        "/oauth/authorize",
        params={
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": PKCE_CHALLENGE,
            "code_challenge_method": "S256",
            "state": "client-state",
            "response_type": "code",
        },
    )
    assert authorize.status_code == 302, authorize.text
    return await browser.get(authorize.headers["location"])


async def oauth_decide(
    browser: httpx.AsyncClient, consent: httpx.Response, decision: str
) -> httpx.Response:
    fields = dict(re.findall(r'name="(flow_key|csrf)" value="([^"]+)"', consent.text))
    return await browser.post("/oauth/authorize/approve", data={**fields, "decision": decision})


async def oauth_callback(
    browser: httpx.AsyncClient, google_redirect: httpx.Response
) -> httpx.Response:
    state = query_params(google_redirect.headers["location"])["state"]
    return await browser.get("/oauth/callback", params={"code": "google-code", "state": state})


async def issue_oauth_code(
    browser: httpx.AsyncClient, *, client_name: str = "Widget"
) -> tuple[dict[str, Any], str]:
    client = await register_oauth_client(browser, client_name=client_name)
    consent = await oauth_consent_page(browser, client["client_id"])
    approved = await oauth_decide(browser, consent, "approve")
    callback = await oauth_callback(browser, approved)
    assert callback.status_code == 302, callback.text
    return client, query_params(callback.headers["location"])["code"]


async def exchange_oauth_code(
    browser: httpx.AsyncClient,
    client: dict[str, Any],
    code: str,
    *,
    verifier: str = PKCE_VERIFIER,
) -> httpx.Response:
    return await browser.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": OAUTH_REDIRECT_URI,
            "client_id": client["client_id"],
            "code_verifier": verifier,
        },
    )


async def sign_in_oauth_client(lachesis: Lachesis) -> str:
    """Complete an OAuth client sign-in and return its initial refresh token."""
    async with oauth_browser(lachesis) as browser:
        client, code = await issue_oauth_code(browser, client_name="Session Client")
        token = await exchange_oauth_code(browser, client, code)
    assert token.status_code == 200, token.text
    return token.json()["refresh_token"]

"""A stand-in for Google sign-in."""

from __future__ import annotations

import httpx
import jwt

_SIGNING_KEY = "acceptance-google-stub-signing-key"


class FakeGoogle:
    """Stubs ``oauth2.googleapis.com`` token exchange with a signed ID token."""

    def __init__(self, client_id: str, sub: str, email: str) -> None:
        self._client_id = client_id
        self._sub = sub
        self._default_email = email
        self.email = email

    def reset(self) -> None:
        self.email = self._default_email

    def handle(self, request: httpx.Request) -> httpx.Response:
        token = jwt.encode(
            {
                "aud": self._client_id,
                "sub": self._sub,
                "email": self.email,
                "email_verified": True,
            },
            _SIGNING_KEY,
            algorithm="HS256",
        )
        return httpx.Response(200, json={"id_token": token})

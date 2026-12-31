"""A stand-in for Google sign-in."""

from __future__ import annotations

import httpx
import jwt

_SIGNING_KEY = "acceptance-google-stub-signing-key"


class FakeGoogle:
    """Stubs ``oauth2.googleapis.com`` token exchange with a signed ID token."""

    def __init__(self, client_id: str, sub: str, email: str) -> None:
        self._client_id = client_id
        self._default_sub = sub
        self._default_email = email
        self.sub = sub
        self.email = email
        self.email_verified = True

    def reset(self) -> None:
        self.sub = self._default_sub
        self.email = self._default_email
        self.email_verified = True

    def handle(self, request: httpx.Request) -> httpx.Response:
        token = jwt.encode(
            {
                "aud": self._client_id,
                "sub": self.sub,
                "email": self.email,
                "email_verified": self.email_verified,
            },
            _SIGNING_KEY,
            algorithm="HS256",
        )
        return httpx.Response(200, json={"id_token": token})

"""Tests for mcp/auth.py — resolve_user_id_from_jwt return type and lachesis_uid extraction."""

from __future__ import annotations

import time

import jwt
import pytest

from auth import (
    WEB_AUDIENCE,
    decode_jwt_ignoring_expiry,
    log_id,
    resolve_user_id_from_jwt,
    session_id_of,
)

SECRET = "test-secret"


def _make_jwt(
    sub: str,
    email: str,
    lachesis_uid: str | None = None,
    secret: str = SECRET,
    audience: str | None = None,
    sid: str | None = None,
) -> str:
    """Mint a minimal HS256 JWT for testing."""
    payload: dict[str, object] = {"sub": sub, "email": email}
    if lachesis_uid is not None:
        payload["lachesis_uid"] = lachesis_uid
    if audience is not None:
        payload["aud"] = audience
    if sid is not None:
        payload["sid"] = sid
    return str(jwt.encode(payload, secret, algorithm="HS256"))


def test_resolve_returns_tuple_with_lachesis_uid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("auth.settings.secret_key", SECRET)
    monkeypatch.setattr("auth.settings.allowed_email", "user@example.com")
    token = _make_jwt("google-sub", "user@example.com", lachesis_uid="db-uuid-123")
    result = resolve_user_id_from_jwt(token)
    assert result == ("google-sub", "user@example.com", "db-uuid-123")


def test_resolve_returns_none_lachesis_uid_when_claim_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("auth.settings.secret_key", SECRET)
    monkeypatch.setattr("auth.settings.allowed_email", "user@example.com")
    token = _make_jwt("google-sub", "user@example.com")
    result = resolve_user_id_from_jwt(token)
    assert result == ("google-sub", "user@example.com", None)


def test_resolve_returns_none_for_wrong_email(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("auth.settings.secret_key", SECRET)
    monkeypatch.setattr("auth.settings.allowed_email", "user@example.com")
    token = _make_jwt("google-sub", "attacker@evil.com")
    assert resolve_user_id_from_jwt(token) is None


def test_resolve_returns_none_when_allowed_email_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("auth.settings.secret_key", SECRET)
    monkeypatch.setattr("auth.settings.allowed_email", "")
    token = _make_jwt("google-sub", "user@example.com")
    assert resolve_user_id_from_jwt(token) is None


@pytest.mark.parametrize(
    ("allowed", "claim"),
    [
        ("  User@Example.COM  ", "user@example.com"),
        ("user@example.com", "User@Example.COM"),
    ],
)
def test_resolve_accepts_mixed_case_email(
    monkeypatch: pytest.MonkeyPatch, allowed: str, claim: str
) -> None:
    monkeypatch.setattr("auth.settings.secret_key", SECRET)
    monkeypatch.setattr("auth.settings.allowed_email", allowed)
    token = _make_jwt("google-sub", claim)
    assert resolve_user_id_from_jwt(token) == ("google-sub", claim, None)


def test_resolve_returns_none_for_invalid_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("auth.settings.secret_key", SECRET)
    monkeypatch.setattr("auth.settings.allowed_email", "user@example.com")
    assert resolve_user_id_from_jwt("not.a.jwt") is None


def test_resolve_returns_none_when_no_secret_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("auth.settings.secret_key", "")
    monkeypatch.setattr("auth.settings.allowed_email", "user@example.com")
    token = _make_jwt("google-sub", "user@example.com")
    assert resolve_user_id_from_jwt(token) is None


def test_resolve_tuple_shape_is_str_str_str_or_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify the tuple return type contract: (str, str, str | None)."""
    monkeypatch.setattr("auth.settings.secret_key", SECRET)
    monkeypatch.setattr("auth.settings.allowed_email", "user@example.com")
    token_with = _make_jwt("google-sub", "user@example.com", lachesis_uid="uid-abc")
    token_without = _make_jwt("google-sub", "user@example.com")

    result_with = resolve_user_id_from_jwt(token_with)
    result_without = resolve_user_id_from_jwt(token_without)

    assert result_with is not None
    user_id_with, email_with, lachesis_uid_with = result_with
    assert isinstance(user_id_with, str)
    assert isinstance(email_with, str)
    assert isinstance(lachesis_uid_with, str)

    assert result_without is not None
    user_id_without, email_without, lachesis_uid_without = result_without
    assert isinstance(user_id_without, str)
    assert isinstance(email_without, str)
    assert lachesis_uid_without is None


# ---------------------------------------------------------------------------
# decode_jwt_ignoring_expiry tests
# ---------------------------------------------------------------------------


def _make_expired_jwt(
    sub: str,
    email: str,
    lachesis_uid: str | None = None,
    secret: str = SECRET,
    audience: str | None = None,
) -> str:
    """Mint an expired HS256 JWT for testing."""
    payload: dict[str, object] = {"sub": sub, "email": email, "exp": int(time.time()) - 1}
    if lachesis_uid is not None:
        payload["lachesis_uid"] = lachesis_uid
    if audience is not None:
        payload["aud"] = audience
    return str(jwt.encode(payload, secret, algorithm="HS256"))


def test_decode_jwt_ignoring_expiry_returns_tuple_for_expired_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("auth.settings.secret_key", SECRET)
    monkeypatch.setattr("auth.settings.allowed_email", "user@example.com")
    token = _make_expired_jwt("google-sub", "user@example.com", lachesis_uid="db-uuid-123")
    result = decode_jwt_ignoring_expiry(token)
    assert result == ("google-sub", "user@example.com", "db-uuid-123")


def test_decode_jwt_ignoring_expiry_returns_none_without_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("auth.settings.secret_key", "")
    monkeypatch.setattr("auth.settings.allowed_email", "user@example.com")
    token = _make_expired_jwt("google-sub", "user@example.com")
    assert decode_jwt_ignoring_expiry(token) is None


def test_decode_jwt_ignoring_expiry_returns_none_for_invalid_signature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("auth.settings.secret_key", SECRET)
    monkeypatch.setattr("auth.settings.allowed_email", "user@example.com")
    token = _make_expired_jwt("google-sub", "user@example.com", secret="wrong-secret")
    assert decode_jwt_ignoring_expiry(token) is None


def test_decode_jwt_ignoring_expiry_returns_none_for_wrong_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("auth.settings.secret_key", SECRET)
    monkeypatch.setattr("auth.settings.allowed_email", "user@example.com")
    token = _make_expired_jwt("google-sub", "attacker@evil.com")
    assert decode_jwt_ignoring_expiry(token) is None


def test_resolve_accepts_token_with_future_iat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("auth.settings.secret_key", SECRET)
    monkeypatch.setattr("auth.settings.allowed_email", "user@example.com")
    now = int(time.time())
    payload = {
        "sub": "google-sub",
        "email": "user@example.com",
        "iat": now + 60,
        "exp": now + 3600,
    }
    token = str(jwt.encode(payload, SECRET, algorithm="HS256"))
    assert resolve_user_id_from_jwt(token) == ("google-sub", "user@example.com", None)


def test_log_id_hides_value_and_is_stable_within_process() -> None:
    tag = log_id("alice@example.com")
    assert len(tag) == 12
    assert tag == log_id("alice@example.com")
    assert tag != log_id("bob@example.com")
    assert "alice" not in tag


# ---------------------------------------------------------------------------
# Audience isolation tests
# ---------------------------------------------------------------------------


def test_web_audience_token_is_refused_without_matching_audience(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("auth.settings.secret_key", SECRET)
    monkeypatch.setattr("auth.settings.allowed_email", "user@example.com")
    token = _make_jwt(
        "google-sub",
        "user@example.com",
        lachesis_uid="db-uuid-123",
        audience=WEB_AUDIENCE,
        sid="web-sid",
    )
    expired = _make_expired_jwt(
        "google-sub",
        "user@example.com",
        lachesis_uid="db-uuid-123",
        audience=WEB_AUDIENCE,
    )

    assert resolve_user_id_from_jwt(token) is None
    assert decode_jwt_ignoring_expiry(expired) is None
    assert session_id_of(token) is None
    assert resolve_user_id_from_jwt(token, audience=WEB_AUDIENCE) == (
        "google-sub",
        "user@example.com",
        "db-uuid-123",
    )
    assert session_id_of(token, audience=WEB_AUDIENCE) == "web-sid"

"""Real-Postgres tests for refresh token hashing, migration 042, rotation, and revocation."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import secrets
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import IntegrityError

import db
import oauth
from settings import Settings

_ACCEPTANCE_URL = os.environ.get("ACCEPTANCE_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not _ACCEPTANCE_URL,
    reason="ACCEPTANCE_DATABASE_URL is not set",
)

_VERSIONS_DIR = Path(__file__).resolve().parent.parent / "alembic" / "versions"
_MIGRATION_003 = _VERSIONS_DIR / "003_oauth_persistence.py"
_MIGRATION_042 = _VERSIONS_DIR / "042_hash_refresh_tokens.py"
_MIGRATION_043 = _VERSIONS_DIR / "043_purge_unused_oauth_clients.py"


def _load_migration(path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def pg_refresh_table(monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    """Create an isolated Postgres schema with migration 003's tables and patch db._engine."""
    schema = f"test_rt_{secrets.token_hex(8)}"
    sa_url = Settings(database_url=_ACCEPTANCE_URL).sqlalchemy_database_url
    admin = create_engine(sa_url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))

    engine = create_engine(
        sa_url,
        pool_size=6,
        max_overflow=4,
        connect_args={"options": f"-csearch_path={schema}"},
    )
    migration_003 = _load_migration(_MIGRATION_003)
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        migration_003.upgrade()
    monkeypatch.setattr(db, "_engine", lambda: engine)
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


def _stored_tokens(engine: Engine) -> list[str]:
    with engine.connect() as conn:
        return list(conn.execute(text("SELECT token FROM lachesis_refresh_tokens")).scalars().all())


def test_upsert_stores_sha256_hash_and_get_matches_raw_token(pg_refresh_table: Engine) -> None:
    raw = "raw-refresh-token-" + secrets.token_urlsafe(24)
    expected_hash = hashlib.sha256(raw.encode()).hexdigest()
    data: dict[str, Any] = {"user_id": "u1", "client_id": "c1", "grant": "g1", "sid": "r1"}

    db.upsert_refresh_token(raw, data, datetime.now(UTC) + timedelta(days=30))

    stored = _stored_tokens(pg_refresh_table)
    assert stored == [expected_hash]
    assert raw not in stored
    assert db.get_refresh_token(raw) == data
    assert db.get_refresh_token(expected_hash) is None


def test_migration_042_hashes_plaintext_rows_idempotently(pg_refresh_table: Engine) -> None:
    legacy_raw = secrets.token_urlsafe(32)
    data = {"user_id": "u1", "client_id": "c1", "sid": "legacy-sid"}
    with pg_refresh_table.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO lachesis_refresh_tokens (token, data, expires_at)
                VALUES (:token, CAST(:data AS jsonb), :expires_at)
                """
            ),
            {
                "token": legacy_raw,
                "data": json.dumps(data),
                "expires_at": datetime.now(UTC) + timedelta(days=30),
            },
        )

    stmt = str(_load_migration(_MIGRATION_042).HASH_STORED_TOKENS)
    with pg_refresh_table.begin() as conn:
        assert conn.exec_driver_sql(stmt).rowcount == 1
    with pg_refresh_table.begin() as conn:
        assert conn.exec_driver_sql(stmt).rowcount == 0

    assert db.get_refresh_token(legacy_raw) == data


def test_concurrent_rotations_have_exactly_one_winner(pg_refresh_table: Engine) -> None:
    current = "initial-" + secrets.token_urlsafe(16)
    db.upsert_refresh_token(
        current,
        {"user_id": "u1", "client_id": "c1", "grant": "grant1", "sid": "s0"},
        datetime.now(UTC) + timedelta(days=30),
    )

    for round_idx in range(10):
        workers = 4
        barrier = threading.Barrier(workers)
        results: dict[int, bool] = {}
        winner = [""]

        def attempt(
            idx: int,
            old_tok: str = current,
            rnd: int = round_idx,
            b: threading.Barrier = barrier,
            res: dict[int, bool] = results,
            win: list[str] = winner,
        ) -> None:
            new_tok = f"tok-{rnd}-{idx}-{secrets.token_urlsafe(8)}"
            b.wait()
            won = db.rotate_refresh_token(
                old_tok,
                new_tok,
                {
                    "user_id": "u1",
                    "client_id": "c1",
                    "grant": "grant1",
                    "sid": f"s-{rnd}-{idx}",
                },
                datetime.now(UTC) + timedelta(days=30),
            )
            res[idx] = won
            if won:
                win[0] = new_tok

        threads = [threading.Thread(target=attempt, args=(i,)) for i in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        winners = [i for i, won in results.items() if won]
        assert len(winners) == 1, results
        current = winner[0]
        assert _stored_tokens(pg_refresh_table) == [hashlib.sha256(current.encode()).hexdigest()]
        assert db.get_refresh_token(current) is not None


def test_failed_rotation_leaves_old_token_usable(pg_refresh_table: Engine) -> None:
    """When storing the rotated token fails in Postgres, the old token remains live."""
    with pg_refresh_table.begin() as conn:
        conn.execute(
            text(
                "ALTER TABLE lachesis_refresh_tokens "
                "ADD CONSTRAINT test_reject_store CHECK (data->>'reject' IS NULL)"
            )
        )

    old_tok = "old-" + secrets.token_urlsafe(16)
    old_data = {"user_id": "u1", "client_id": "c1", "grant": "g1", "sid": "s0"}
    expires = datetime.now(UTC) + timedelta(days=30)
    db.upsert_refresh_token(old_tok, old_data, expires)

    with pytest.raises(IntegrityError):
        db.rotate_refresh_token(
            old_tok,
            "new-" + secrets.token_urlsafe(16),
            {"user_id": "u1", "client_id": "c1", "grant": "g1", "sid": "s1", "reject": "1"},
            expires,
        )

    assert db.get_refresh_token(old_tok) == old_data


def test_revoke_refresh_grant_grace_and_predecessor_rules(
    pg_refresh_table: Engine,
) -> None:
    expires = datetime.now(UTC) + timedelta(days=30)
    other_grant = "other-grant"
    db.upsert_refresh_token(
        other_grant,
        {"user_id": "u1", "client_id": "c1", "grant": "g2", "sid": "g2-s0"},
        expires,
    )

    # Rotate g1 twice: t0 (s0) -> t1 (s1) -> t2 (s2, prev_sid=s1), all just issued.
    t0, t1, t2 = "t0", "t1", "t2"
    db.upsert_refresh_token(
        t0, {"user_id": "u1", "client_id": "c1", "grant": "g1", "sid": "s0"}, expires
    )
    assert db.rotate_refresh_token(
        t0,
        t1,
        {"user_id": "u1", "client_id": "c1", "grant": "g1", "sid": "s1", "prev_sid": "s0"},
        expires,
    )
    assert db.rotate_refresh_token(
        t1,
        t2,
        {"user_id": "u1", "client_id": "c1", "grant": "g1", "sid": "s2", "prev_sid": "s1"},
        expires,
    )

    # Immediate predecessor (s1) within 60s grace leaves t2 alive.
    assert db.revoke_refresh_grant("u1", "g1", "s1", 60) is False
    assert db.get_refresh_token(t2) is not None

    # Older token (s0, two rotations old) revokes t2 immediately even while t2 is fresh.
    assert db.revoke_refresh_grant("u1", "g1", "s0", 60) is True
    assert db.get_refresh_token(t2) is None
    assert db.get_refresh_token(other_grant) is not None

    # Immediate predecessor presented after the 60s grace window revokes the grant.
    t3, t4 = "t3", "t4"
    db.upsert_refresh_token(
        t3, {"user_id": "u1", "client_id": "c1", "grant": "g3", "sid": "s3"}, expires
    )
    assert db.rotate_refresh_token(
        t3,
        t4,
        {"user_id": "u1", "client_id": "c1", "grant": "g3", "sid": "s4", "prev_sid": "s3"},
        expires,
    )
    with pg_refresh_table.begin() as conn:
        conn.execute(
            text(
                "UPDATE lachesis_refresh_tokens "
                "SET created_at = now() - interval '61 seconds' "
                "WHERE data->>'grant' = 'g3'"
            )
        )
    assert db.revoke_refresh_grant("u1", "g3", "s3", 60) is True
    assert db.get_refresh_token(t4) is None
    assert db.get_refresh_token(other_grant) is not None


def test_rotate_refresh_token_resets_grace_window_and_extends_expiry(
    pg_refresh_table: Engine,
) -> None:
    initial_expires = datetime.now(UTC) + timedelta(days=1)
    extended_expires = datetime.now(UTC) + timedelta(days=30)
    db.upsert_refresh_token(
        "t0",
        {"user_id": "u1", "client_id": "c1", "grant": "g1", "sid": "s0"},
        initial_expires,
    )
    with pg_refresh_table.begin() as conn:
        conn.execute(
            text(
                "UPDATE lachesis_refresh_tokens "
                "SET created_at = now() - interval '2 hours' "
                "WHERE data->>'grant' = 'g1'"
            )
        )

    assert (
        db.rotate_refresh_token(
            "t0",
            "t1",
            {"user_id": "u1", "client_id": "c1", "grant": "g1", "sid": "s1", "prev_sid": "s0"},
            extended_expires,
        )
        is True
    )
    # Retrying t0 immediately after rotation must keep t1 alive even though t0 was >60s old.
    assert db.revoke_refresh_grant("u1", "g1", "s0", 60) is False
    assert db.get_refresh_token("t1") is not None

    rows = db.list_active_refresh_tokens()
    assert len(rows) == 1
    assert rows[0]["expires_at"] > initial_expires + timedelta(days=1)
    assert abs((rows[0]["expires_at"] - extended_expires).total_seconds()) < 1


def test_oauth_issue_rotate_and_revoke_reuse_against_postgres(
    pg_refresh_table: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oauth.settings.secret_key", "test-secret-key-at-least-32-bytes")

    r0 = oauth._issue_token_response("u1", "u@example.com", "c1", "mcp")
    rt0 = json.loads(bytes(r0.body))["refresh_token"]
    s0 = db.get_refresh_token(rt0)
    assert s0 is not None

    r1 = oauth._issue_token_response(
        "u1",
        "u@example.com",
        "c1",
        "mcp",
        grant=s0.get("grant"),
        prev_sid=s0.get("sid"),
        replaces=rt0,
    )
    rt1 = json.loads(bytes(r1.body))["refresh_token"]
    s1 = db.get_refresh_token(rt1)
    assert s1 is not None

    r2 = oauth._issue_token_response(
        "u1",
        "u@example.com",
        "c1",
        "mcp",
        grant=s1.get("grant"),
        prev_sid=s1.get("sid"),
        replaces=rt1,
    )
    rt2 = json.loads(bytes(r2.body))["refresh_token"]

    # Immediate predecessor within grace keeps the session alive.
    oauth._revoke_if_reused(rt1)
    assert db.get_refresh_token(rt2) is not None

    # Older spent token revokes the active grant immediately.
    oauth._revoke_if_reused(rt0)
    assert db.get_refresh_token(rt2) is None


def _insert_client(engine: Engine, client_id: str, age: timedelta) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO lachesis_oauth_clients (client_id, data, created_at) "
                "VALUES (:client_id, CAST(:data AS jsonb), :created_at)"
            ),
            {
                "client_id": client_id,
                "data": json.dumps({"client_id": client_id}),
                "created_at": datetime.now(UTC) - age,
            },
        )


def _client_ids(engine: Engine) -> set[str]:
    with engine.connect() as conn:
        return set(
            conn.execute(text("SELECT client_id FROM lachesis_oauth_clients")).scalars().all()
        )


def _backdate_token(engine: Engine, raw_token: str, age: timedelta) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE lachesis_refresh_tokens SET created_at = :created_at WHERE token = :tok"),
            {"created_at": datetime.now(UTC) - age, "tok": db.token_hash(raw_token)},
        )


def test_purge_oauth_records_removes_unused_clients_and_expired_tokens(
    pg_refresh_table: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oauth.settings.secret_key", "test-secret-key-at-least-32-bytes")

    _insert_client(pg_refresh_table, "unused_8d", timedelta(days=8))
    _insert_client(pg_refresh_table, "unused_1d", timedelta(days=1))
    _insert_client(pg_refresh_table, "live_10d", timedelta(days=10))
    _insert_client(pg_refresh_table, "old_used_60d", timedelta(days=60))

    live_resp = oauth._issue_token_response("u1", "u@example.com", "live_10d", "mcp")
    live_tok = json.loads(bytes(live_resp.body))["refresh_token"]
    _backdate_token(pg_refresh_table, live_tok, timedelta(days=10))

    expired_tok_1 = "expired-tok-1-" + secrets.token_urlsafe(8)
    db.upsert_refresh_token(
        expired_tok_1,
        {"user_id": "u1", "client_id": "old_used_60d", "grant": "g2", "sid": "s2"},
        datetime.now(UTC) - timedelta(days=1),
    )
    _backdate_token(pg_refresh_table, expired_tok_1, timedelta(days=31))

    expired_tok_2 = "expired-tok-2-" + secrets.token_urlsafe(8)
    db.upsert_refresh_token(
        expired_tok_2,
        {"user_id": "u1", "client_id": "old_used_60d", "grant": "g3", "sid": "s3"},
        datetime.now(UTC) - timedelta(days=5),
    )
    _backdate_token(pg_refresh_table, expired_tok_2, timedelta(days=35))

    assert db.purge_oauth_records(
        oauth.UNUSED_CLIENT_TTL_SECONDS, oauth.REFRESH_TOKEN_TTL_SECONDS
    ) == (1, 2)
    assert db.purge_oauth_records(
        oauth.UNUSED_CLIENT_TTL_SECONDS, oauth.REFRESH_TOKEN_TTL_SECONDS
    ) == (0, 0)

    assert _client_ids(pg_refresh_table) == {"unused_1d", "live_10d", "old_used_60d"}
    assert _stored_tokens(pg_refresh_table) == [db.token_hash(live_tok)]
    assert db.get_refresh_token(live_tok) is not None


def test_revoked_session_keeps_client_and_blocks_replay_across_purge(
    pg_refresh_table: Engine,
) -> None:
    _insert_client(pg_refresh_table, "revoked_10d", timedelta(days=10))
    revoked_tok = "revoked-tok-" + secrets.token_urlsafe(8)
    db.upsert_refresh_token(
        revoked_tok,
        {"user_id": "u1", "client_id": "revoked_10d", "grant": "g1", "sid": "s1"},
        datetime.now(UTC) + timedelta(days=20),
    )
    _backdate_token(pg_refresh_table, revoked_tok, timedelta(days=10))

    assert db.revoke_refresh_grant("u1", "g1", "other", 60) is True
    with pg_refresh_table.connect() as conn:
        row = (
            conn.execute(
                text(
                    "SELECT expires_at, created_at FROM lachesis_refresh_tokens WHERE token = :tok"
                ),
                {"tok": db.token_hash(revoked_tok)},
            )
            .mappings()
            .one()
        )
    assert row["expires_at"] == row["created_at"]

    assert db.get_refresh_token(revoked_tok) is None
    assert db.get_refresh_token_by_sid("u1", "s1") is None
    assert db.list_active_refresh_tokens() == []
    assert (
        db.rotate_refresh_token(
            revoked_tok,
            "rotated-" + secrets.token_urlsafe(8),
            {"user_id": "u1", "client_id": "revoked_10d", "grant": "g1", "sid": "s2"},
            datetime.now(UTC) + timedelta(days=30),
        )
        is False
    )
    assert db.revoke_refresh_grant("u1", "g1", "other", 60) is False

    assert db.purge_oauth_records(
        oauth.UNUSED_CLIENT_TTL_SECONDS, oauth.REFRESH_TOKEN_TTL_SECONDS
    ) == (0, 0)
    assert "revoked_10d" in _client_ids(pg_refresh_table)
    assert db.get_oauth_client("revoked_10d") is not None


def test_migration_043_purges_old_unused_clients_once(pg_refresh_table: Engine) -> None:
    _insert_client(pg_refresh_table, "old_unused", timedelta(days=90))
    _insert_client(pg_refresh_table, "old_used_expired", timedelta(days=90))
    _insert_client(pg_refresh_table, "fresh_unused", timedelta(days=1))

    expired_tok = "old-expired-" + secrets.token_urlsafe(8)
    db.upsert_refresh_token(
        expired_tok,
        {"user_id": "u1", "client_id": "old_used_expired", "grant": "g1", "sid": "s1"},
        datetime.now(UTC) - timedelta(days=50),
    )
    _backdate_token(pg_refresh_table, expired_tok, timedelta(days=80))

    migration_043 = _load_migration(_MIGRATION_043)
    with (
        pg_refresh_table.begin() as conn,
        Operations.context(MigrationContext.configure(conn)),
    ):
        migration_043.upgrade()

    assert _client_ids(pg_refresh_table) == {"old_used_expired", "fresh_unused"}


def test_web_session_revocation_and_refresh_token_isolation(pg_refresh_table: Engine) -> None:
    expires = datetime.now(UTC) + timedelta(days=7)
    mcp_tok = "mcp-tok-" + secrets.token_urlsafe(12)
    db.upsert_refresh_token(
        mcp_tok,
        {"user_id": "u1", "client_id": "c1", "grant": "g1", "sid": "mcp-s1"},
        datetime.now(UTC) + timedelta(days=30),
    )

    db.create_web_session("u1", "u1@example.com", "db-u1", "web-s1", expires)
    db.create_web_session("u1", "u1@example.com", "db-u1", "web-s2", expires)
    db.create_web_session("u2", "u2@example.com", "db-u2", "other-web-s1", expires)

    assert db.get_refresh_token_by_sid("u1", "web-s1") is not None
    # Web session sid cannot be redeemed as an opaque refresh token at /oauth/token.
    assert db.get_refresh_token("web-s1") is None
    assert db.token_hash("web-s1") not in _stored_tokens(pg_refresh_table)

    # Active refresh token listing excludes web sessions.
    active = db.list_active_refresh_tokens()
    assert [row["data"]["sid"] for row in active] == ["mcp-s1"]

    # Signing out one session ends only that one.
    db.delete_web_sessions("u1", "web-s1")
    assert db.get_refresh_token_by_sid("u1", "web-s1") is None
    assert db.get_refresh_token_by_sid("u1", "web-s2") is not None
    assert db.get_refresh_token_by_sid("u2", "other-web-s1") is not None
    assert db.get_refresh_token(mcp_tok) is not None

    # Signing out everywhere ends every web session for that user without touching MCP tokens.
    db.delete_web_sessions("u1")
    assert db.get_refresh_token_by_sid("u1", "web-s2") is None
    assert db.get_refresh_token_by_sid("u2", "other-web-s1") is not None
    assert db.get_refresh_token(mcp_tok) is not None
    assert [row["data"]["sid"] for row in db.list_active_refresh_tokens()] == ["mcp-s1"]

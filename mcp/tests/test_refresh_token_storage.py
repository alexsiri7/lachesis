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
from sqlalchemy import Engine, create_engine, text

import db

_ACCEPTANCE_URL = os.environ.get("ACCEPTANCE_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not _ACCEPTANCE_URL,
    reason="ACCEPTANCE_DATABASE_URL is not set",
)

_MIGRATION_042 = (
    Path(__file__).resolve().parent.parent / "alembic" / "versions" / "042_hash_refresh_tokens.py"
)


def _sqlalchemy_url(url: str) -> str:
    if url.startswith("postgres://"):
        return "postgresql+psycopg2://" + url.removeprefix("postgres://")
    if url.startswith("postgresql://"):
        return "postgresql+psycopg2://" + url.removeprefix("postgresql://")
    return url


def _load_migration_042_sql() -> str:
    spec = importlib.util.spec_from_file_location("migration_042", _MIGRATION_042)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return str(mod.HASH_STORED_TOKENS)


@pytest.fixture()
def pg_refresh_table(monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    """Create an isolated Postgres schema with migration 003's table and patch db._engine."""
    schema = f"test_rt_{secrets.token_hex(8)}"
    sa_url = _sqlalchemy_url(_ACCEPTANCE_URL)
    admin = create_engine(sa_url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))

    engine = create_engine(
        sa_url,
        pool_size=6,
        max_overflow=4,
        connect_args={"options": f"-csearch_path={schema}"},
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE lachesis_refresh_tokens (
                    token TEXT PRIMARY KEY NOT NULL,
                    data JSONB NOT NULL,
                    expires_at TIMESTAMPTZ NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
        )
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
    data: dict[str, Any] = {"user_id": "u1", "client_id": "c1", "sid": "g1.r1"}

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

    stmt = _load_migration_042_sql()
    with pg_refresh_table.begin() as conn:
        assert conn.exec_driver_sql(stmt).rowcount == 1
    with pg_refresh_table.begin() as conn:
        assert conn.exec_driver_sql(stmt).rowcount == 0

    assert db.get_refresh_token(legacy_raw) == data


def test_concurrent_rotations_have_exactly_one_winner(pg_refresh_table: Engine) -> None:
    current = "initial-" + secrets.token_urlsafe(16)
    db.upsert_refresh_token(
        current,
        {"user_id": "u1", "client_id": "c1", "sid": "grant1.0"},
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
                {"user_id": "u1", "client_id": "c1", "sid": f"grant1.{rnd}.{idx}"},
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


def test_revoke_refresh_grant_respects_grace_window_and_other_grants(
    pg_refresh_table: Engine,
) -> None:
    now = datetime.now(UTC)
    ttl = timedelta(days=30)
    grace = timedelta(seconds=60)
    cutoff = now + ttl - grace

    just_issued = "just-issued"
    other_grant = "other-grant"
    db.upsert_refresh_token(
        just_issued,
        {"user_id": "u1", "client_id": "c1", "sid": "g1.new"},
        now + ttl,
    )
    db.upsert_refresh_token(
        other_grant,
        {"user_id": "u1", "client_id": "c1", "sid": "g2.old"},
        now + ttl - timedelta(minutes=5),
    )

    assert db.revoke_refresh_grant("u1", "g1", cutoff) is False
    assert db.get_refresh_token(just_issued) is not None

    # Outside the grace window (e.g. 61s after issuance): g1 is revoked, g2 stays.
    assert db.revoke_refresh_grant("u1", "g1", cutoff + timedelta(seconds=61)) is True
    assert db.get_refresh_token(just_issued) is None
    assert db.get_refresh_token(other_grant) is not None

"""Tests for mcp/db.py — stubs out the SQLAlchemy engine."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import db


@pytest.fixture(autouse=True)
def clear_engine_cache():
    """Ensure lru_cache doesn't leak between tests."""
    db._engine.cache_clear()
    yield
    db._engine.cache_clear()


def _mock_engine(rows: list[dict]) -> MagicMock:
    """Return a MagicMock SQLAlchemy engine whose execute() returns the given rows.

    The engine supports both engine.begin() and engine.connect() as context
    managers, both returning the same mock connection.
    """
    # result.mappings().first() / .all()
    mock_mapping_result = MagicMock()
    if rows:
        first_row = rows[0]
        # mappings().first() returns a dict-like; we use a plain dict here
        # because db.py does dict(row) on the result of .first()
        mock_mapping_result.first.return_value = first_row
        mock_mapping_result.all.return_value = rows
    else:
        mock_mapping_result.first.return_value = None
        mock_mapping_result.all.return_value = []

    mock_result = MagicMock()
    mock_result.mappings.return_value = mock_mapping_result

    mock_conn = MagicMock()
    mock_conn.__enter__ = MagicMock(return_value=mock_conn)
    mock_conn.__exit__ = MagicMock(return_value=False)
    mock_conn.execute.return_value = mock_result

    mock_engine = MagicMock()
    mock_engine.begin.return_value = mock_conn
    mock_engine.connect.return_value = mock_conn

    return mock_engine


def test_upsert_user_returns_row(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = {"id": "uuid-123", "google_id": "gid", "email": "a@b.com"}
    mock = _mock_engine([expected])
    with patch("db._engine", return_value=mock):
        result = db.upsert_user("gid", "a@b.com")
    assert result["id"] == "uuid-123"


def test_upsert_user_raises_on_empty_response(monkeypatch: pytest.MonkeyPatch) -> None:
    mock = _mock_engine([])
    with patch("db._engine", return_value=mock):
        with pytest.raises(RuntimeError, match="upsert_user returned no row") as raised:
            db.upsert_user("gid", "a@b.com")
    assert "a@b.com" not in str(raised.value)


def test_register_repo_returns_row() -> None:
    expected = {"id": "repo-uuid", "user_id": "uid", "repo_name": "owner/repo"}
    mock = _mock_engine([expected])
    with patch("db._engine", return_value=mock):
        result = db.register_repo("uid", "owner/repo")
    assert result["repo_name"] == "owner/repo"


def test_register_repo_leaves_an_omitted_landing_signal_alone() -> None:
    """An omitted signal binds NULL so COALESCE preserves the configured one."""
    mock = _mock_engine([{"repo_name": "owner/repo", "landing_signal": "deployment"}])
    with patch("db._engine", return_value=mock):
        db.register_repo("uid", "owner/repo")

    params = mock.begin.return_value.execute.call_args[0][1]
    assert params["landing_signal"] is None
    sql = " ".join(str(mock.begin.return_value.execute.call_args[0][0]).split())
    assert "COALESCE(:landing_signal, 'merge')" in sql
    assert "COALESCE( :landing_signal, lachesis_repos.landing_signal )" in sql


def test_register_repo_stores_a_given_landing_signal() -> None:
    mock = _mock_engine([{"repo_name": "owner/repo", "landing_signal": "deployment"}])
    with patch("db._engine", return_value=mock):
        result = db.register_repo("uid", "owner/repo", "deployment")

    assert result["landing_signal"] == "deployment"
    assert mock.begin.return_value.execute.call_args[0][1]["landing_signal"] == "deployment"


def test_get_landing_signal_defaults_to_merge_when_unregistered() -> None:
    mock = _mock_engine([])
    with patch("db._engine", return_value=mock):
        assert db.get_landing_signal("uid", "owner/repo") == "merge"


def test_get_landing_signal_returns_the_stored_value() -> None:
    mock = _mock_engine([{"landing_signal": "deployment"}])
    with patch("db._engine", return_value=mock):
        assert db.get_landing_signal("uid", "owner/repo") == "deployment"


def test_notified_requirement_ids_returns_a_set() -> None:
    mock = _mock_engine([{"requirement_id": "026"}, {"requirement_id": "027"}])
    with patch("db._engine", return_value=mock):
        assert db.notified_requirement_ids("uid", "owner/repo") == {"026", "027"}


def test_get_ntfy_config_carries_the_epoch() -> None:
    """The row's creation time is what decides which landings are worth announcing."""
    created = datetime(2026, 9, 1, tzinfo=UTC)
    mock = _mock_engine([{"server": "s", "topic": "t", "token": "", "created_at": created}])
    with patch("db._engine", return_value=mock):
        config = db.get_ntfy_config("uid")

    assert config is not None
    assert config["created_at"] == created
    assert "created_at" in str(mock.connect.return_value.execute.call_args[0][0])


def test_list_repos_returns_list() -> None:
    rows = [{"id": "r1", "repo_name": "a/b", "created_at": "2026-05-14"}]
    mock = _mock_engine(rows)
    with patch("db._engine", return_value=mock):
        result = db.list_repos("uid")
    assert result == rows


def test_list_all_repos_selects_every_users_repo_with_its_owner() -> None:
    rows = [{"user_id": "uid-1", "repo_name": "a/b"}, {"user_id": "uid-2", "repo_name": "c/d"}]
    mock = _mock_engine(rows)
    with patch("db._engine", return_value=mock):
        result = db.list_all_repos()
    assert result == rows
    sql = str(mock.connect.return_value.execute.call_args[0][0])
    assert "SELECT user_id, repo_name FROM lachesis_repos" in sql
    assert "WHERE" not in sql


def test_record_merge_setup_updates_every_row_the_repo_is_stored_under() -> None:
    mock = _mock_engine([])
    with patch("db._engine", return_value=mock):
        db.record_merge_setup("uid", "owner/repo", {"allow_auto_merge": "forbidden"}, False)
    call = mock.begin.return_value.__enter__.return_value.execute.call_args
    assert f"{db._NORMALIZED_REPO_NAME} = :repo_name" in str(call[0][0])
    assert call[0][1] == {
        "user_id": "uid",
        "repo_name": "owner/repo",
        "refusals": '{"allow_auto_merge": "forbidden"}',
        "auto_merge_unavailable": False,
    }


def test_auto_merge_unavailable_is_true_only_for_a_repo_stored_as_lacking_it() -> None:
    mock = _mock_engine([])
    conn = mock.connect.return_value.__enter__.return_value
    conn.execute.return_value.first.return_value = (1,)
    with patch("db._engine", return_value=mock):
        assert db.auto_merge_unavailable("uid", "owner/repo") is True
    sql, params = conn.execute.call_args[0]
    assert f"{db._NORMALIZED_REPO_NAME} = :repo_name" in str(sql)
    assert "AND auto_merge_unavailable" in str(sql)
    assert params == {"user_id": "uid", "repo_name": "owner/repo"}

    conn.execute.return_value.first.return_value = None
    with patch("db._engine", return_value=mock):
        assert db.auto_merge_unavailable("uid", "owner/repo") is False


def test_unregister_repo_no_exception() -> None:
    mock = _mock_engine([])
    with patch("db._engine", return_value=mock):
        db.unregister_repo("uid", "owner/repo")  # should not raise


def test_engine_raises_if_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("db.settings.database_url", "")
    with pytest.raises(RuntimeError, match="not configured"):
        db._engine()


@pytest.mark.parametrize("scheme", ["postgresql", "postgres"])
def test_engine_uses_installed_psycopg2_driver_for_driverless_url(
    monkeypatch: pytest.MonkeyPatch, scheme: str
) -> None:
    """Builds a real engine (no connection) so a missing DBAPI import fails here, not on deploy."""
    monkeypatch.setattr("db.settings.database_url", f"{scheme}://u:p@localhost:5432/db")
    engine = db._engine()
    assert engine.dialect.driver == "psycopg2"
    assert engine.url.database == "db"


def test_sqlalchemy_database_url_keeps_explicit_driver(monkeypatch: pytest.MonkeyPatch) -> None:
    url = "postgresql+psycopg://u:p@localhost:5432/db"
    monkeypatch.setattr("db.settings.database_url", url)
    assert db.settings.sqlalchemy_database_url == url


def test_list_backlog_returns_rows() -> None:
    rows = [{"issue_number": 5, "interrupt": False}]
    mock = _mock_engine(rows)
    with patch("db._engine", return_value=mock):
        result = db.list_backlog("uid", "owner/repo")
    assert result == rows
    sql = str(mock.connect.return_value.execute.call_args[0][0])
    assert "ready" not in sql
    assert "position" not in sql


def test_upsert_backlog_flags_sets_interrupt() -> None:
    row = {"issue_number": 5, "interrupt": True}
    mock = _mock_engine([row])
    with patch("db._engine", return_value=mock):
        result = db.upsert_backlog_flags("uid", "owner/repo", 5, interrupt=True)

    assert result["interrupt"] is True
    params = mock.begin.return_value.execute.call_args[0][1]
    assert params["interrupt"] is True
    sql = str(mock.begin.return_value.execute.call_args[0][0])
    assert "ready" not in sql


def test_add_focus_ignores_a_focus_already_set() -> None:
    mock = _mock_engine([])
    with patch("db._engine", return_value=mock):
        db.add_focus("uid", "owner/repo", None)

    sql = str(mock.begin.return_value.execute.call_args[0][0])
    params = mock.begin.return_value.execute.call_args[0][1]
    assert "ON CONFLICT DO NOTHING" in sql
    assert params == {"user_id": "uid", "repo_name": "owner/repo", "milestone_id": None}


def test_remove_focus_matches_a_repository_focus_by_its_null_milestone() -> None:
    mock = _mock_engine([])
    with patch("db._engine", return_value=mock):
        db.remove_focus("uid", "owner/repo", None)

    sql = str(mock.begin.return_value.execute.call_args[0][0])
    assert "milestone_id IS NOT DISTINCT FROM :milestone_id" in sql


def test_get_ntfy_config_returns_none_when_never_configured() -> None:
    mock = _mock_engine([])
    with patch("db._engine", return_value=mock):
        assert db.get_ntfy_config("uid") is None


def test_get_ntfy_config_returns_row() -> None:
    row = {"server": "https://ntfy.sh", "topic": "lachesis", "token": ""}
    mock = _mock_engine([row])
    with patch("db._engine", return_value=mock):
        result = db.get_ntfy_config("uid")
    assert result == row


def test_set_ntfy_config_upserts_on_user_id() -> None:
    row = {"server": "https://n.example", "topic": "lachesis", "token": "tk"}
    mock = _mock_engine([row])
    with patch("db._engine", return_value=mock):
        result = db.set_ntfy_config("uid", "https://n.example", "lachesis", "tk")

    assert result == row
    sql = str(mock.begin.return_value.execute.call_args[0][0])
    assert "ON CONFLICT (user_id) DO UPDATE" in sql


def test_claim_notification_true_when_row_inserted() -> None:
    mock = _mock_engine([{"id": "n1"}])
    with patch("db._engine", return_value=mock):
        assert db.claim_notification("uid", "owner/repo", "026") is True


def test_claim_notification_false_when_already_claimed() -> None:
    """An absent RETURNING row means already notified — the success path, not an error."""
    mock = _mock_engine([])
    with patch("db._engine", return_value=mock):
        assert db.claim_notification("uid", "owner/repo", "026") is False

    sql = str(mock.begin.return_value.execute.call_args[0][0])
    assert "DO NOTHING" in sql


def test_engine_pool_is_small_for_the_shared_database():
    """The shared Postgres has ~40 usable connections: cap this process at 3 + 2."""
    with (
        patch.object(db.settings, "database_url", "postgresql://u:p@localhost:5432/db"),
        patch("db.create_engine") as create_engine,
    ):
        db._engine()
    kwargs = create_engine.call_args.kwargs
    assert kwargs["pool_size"] == 3
    assert kwargs["max_overflow"] == 2
    assert kwargs["pool_pre_ping"] is True
    # No schema pinning: the role's search_path resolves the tables.
    assert "connect_args" not in kwargs


def test_record_event_returns_the_appended_row() -> None:
    row = {"id": 7, "repo_name": "owner/repo", "kind": "question_answered", "subject": "q1"}
    mock = _mock_engine([row])
    with patch("db._engine", return_value=mock):
        result = db.record_event("uid", "owner/repo", "question_answered", "q1")

    assert result == row
    params = mock.begin.return_value.execute.call_args[0][1]
    assert params == {
        "user_id": "uid",
        "repo_name": "owner/repo",
        "kind": "question_answered",
        "subject": "q1",
    }


def test_record_event_refuses_an_unknown_kind() -> None:
    """A mistyped kind would otherwise become a permanent row no kind filter matches."""
    mock = _mock_engine([])
    with patch("db._engine", return_value=mock), pytest.raises(ValueError, match="kind"):
        db.record_event("uid", "owner/repo", "question_answerd", "q1")

    mock.begin.assert_not_called()


def test_list_events_reads_after_the_cursor_oldest_first() -> None:
    mock = _mock_engine([])
    with patch("db._engine", return_value=mock):
        db.list_events("uid", 3, 100, repo_name="owner/repo", kind="note_added")

    sql = " ".join(str(mock.connect.return_value.execute.call_args[0][0]).split())
    assert "id > :after" in sql
    assert "ORDER BY id LIMIT :limit" in sql
    params = mock.connect.return_value.execute.call_args[0][1]
    assert params["after"] == 3
    assert params["repo_name"] == "owner/repo"
    assert params["kind"] == "note_added"


def test_events_migration_refuses_update_delete_and_truncate() -> None:
    """Immutability lives in the database, not only in the absence of a db.py writer."""
    from pathlib import Path

    migration = (Path(db.__file__).parent / "alembic/versions/008_events.py").read_text()
    function = re.search(
        r"CREATE OR REPLACE FUNCTION lachesis_events_immutable\(\).*?\$\$(.*?)\$\$",
        migration,
        re.DOTALL,
    )
    assert function is not None
    assert "RAISE EXCEPTION" in function.group(1)
    for timing in ("BEFORE UPDATE OR DELETE", "BEFORE TRUNCATE"):
        trigger = (
            rf"{timing} ON lachesis_events\s+"
            r"FOR EACH \w+ EXECUTE FUNCTION lachesis_events_immutable\(\)"
        )
        assert re.search(trigger, migration)


def test_record_question_stores_the_question_and_its_event_in_one_transaction() -> None:
    row = {"id": 7, "repo_name": "owner/repo", "question": "A or B?", "blocks": [160]}
    mock = _mock_engine([row])
    with patch("db._engine", return_value=mock):
        result = db.record_question(
            "uid",
            "owner/repo",
            "A or B?",
            "spec_contradiction",
            "archon",
            context="why it matters",
            options=["A", "B"],
            capability="backlog",
            blocks=[160],
        )

    assert result == row
    mock.begin.assert_called_once()
    question_call, event_call = mock.begin.return_value.execute.call_args_list
    assert "INSERT INTO lachesis_questions" in str(question_call[0][0])
    assert question_call[0][1] == {
        "user_id": "uid",
        "repo_name": "owner/repo",
        "question": "A or B?",
        "context": "why it matters",
        "options": ["A", "B"],
        "kind": "spec_contradiction",
        "asker": "archon",
        "capability": "backlog",
        "spec_change": None,
        "milestone": None,
        "issue": None,
        "blocks": [160],
        "waits_on": "[]",
        "default_answer": None,
        "wait": None,
    }
    assert "INSERT INTO lachesis_events" in str(event_call[0][0])
    assert event_call[0][1] == {
        "user_id": "uid",
        "repo_name": "owner/repo",
        "kind": "question_asked",
        "subject": "7",
    }


def test_record_question_refuses_an_unknown_kind() -> None:
    mock = _mock_engine([])
    with patch("db._engine", return_value=mock), pytest.raises(ValueError, match="kind"):
        db.record_question("uid", "owner/repo", "A or B?", "clarifcation", "archon")

    mock.begin.assert_not_called()


def test_questions_migration_allows_exactly_the_question_kinds() -> None:
    from pathlib import Path
    from typing import get_args

    versions = Path(db.__file__).parent / "alembic/versions"
    migration = (versions / "013_budget_questions.py").read_text()
    check = re.search(r"\"kind IN \((.*?)\)\"", migration.replace('"\n        "', ""))
    assert check is not None
    assert re.findall(r"'(\w+)'", check.group(1)) == list(get_args(db.QuestionKind))


def test_answer_question_records_the_answer_and_its_event_in_one_transaction() -> None:
    row = {"id": 7, "repo_name": "owner/repo", "blocks": [160, 161], "issue": 160}
    mock = _mock_engine([row])
    with patch("db._engine", return_value=mock):
        result = db.answer_question("uid", "owner/repo", 7, "Always A.", "alex", "standing_rule")

    mock.begin.assert_called_once()
    answer_call, event_call, still_blocked_call = mock.begin.return_value.execute.call_args_list
    assert "UPDATE lachesis_questions" in str(answer_call[0][0])
    assert "answered_at IS NULL" in str(answer_call[0][0])
    assert answer_call[0][1] == {
        "user_id": "uid",
        "repo_name": "owner/repo",
        "id": 7,
        "answer": "Always A.",
        "answerer": "alex",
        "outcome": "standing_rule",
    }
    assert event_call[0][1] == {
        "user_id": "uid",
        "repo_name": "owner/repo",
        "kind": "question_answered",
        "subject": "7",
    }
    assert "answered_at IS NULL" in str(still_blocked_call[0][0])
    assert still_blocked_call[0][1]["blocks"] == [160, 161]
    # The mocked engine answers every query with the same row, so issue 160 reads
    # as still blocked by another open question and 161 as released.
    assert result["released"] == [161]


def test_answer_question_refuses_a_question_that_is_not_open() -> None:
    mock = _mock_engine([])
    with patch("db._engine", return_value=mock), pytest.raises(ValueError, match="not open"):
        db.answer_question("uid", "owner/repo", 7, "Always A.", "alex", "none")

    assert len(mock.begin.return_value.execute.call_args_list) == 1


def test_answer_question_refuses_an_unknown_outcome() -> None:
    mock = _mock_engine([])
    with patch("db._engine", return_value=mock), pytest.raises(ValueError, match="outcome"):
        db.answer_question("uid", "owner/repo", 7, "A.", "alex", "rule")

    mock.begin.assert_not_called()


def test_open_questions_blocking_counts_only_unanswered_questions_on_the_issue() -> None:
    mock = _mock_engine([{"id": 3}, {"id": 9}])
    with patch("db._engine", return_value=mock):
        ids = db.open_questions_blocking("uid", "owner/repo", 160)

    assert ids == [3, 9]
    (call,) = mock.connect.return_value.execute.call_args_list
    sql = str(call[0][0])
    assert "answered_at IS NULL" in sql
    assert ":issue = ANY(blocks)" in sql
    assert "ORDER BY id" in sql
    assert call[0][1] == {"user_id": "uid", "repo_name": "owner/repo", "issue": 160}


def test_list_open_questions_reads_open_questions_in_registered_repos_oldest_first() -> None:
    rows = [{"id": 3, "repo_name": "owner/repo"}, {"id": 9, "repo_name": "owner/other"}]
    mock = _mock_engine(rows)
    with patch("db._engine", return_value=mock):
        result = db.list_open_questions("uid")

    assert result == rows
    mock.begin.assert_not_called()
    (call,) = mock.connect.return_value.execute.call_args_list
    sql = str(call[0][0])
    assert "answered_at IS NULL" in sql
    assert db._IN_REGISTERED_REPO in sql
    assert "ORDER BY created_at, id" in sql
    assert call[0][1] == {"user_id": "uid"}


@pytest.mark.parametrize(
    "read",
    [
        lambda: db.list_open_questions("uid"),
        lambda: db.list_expired_defaults("uid"),
        lambda: db.list_defaulted_questions("uid", datetime(2026, 1, 1, tzinfo=UTC)),
    ],
    ids=["open", "expired-defaults", "defaulted"],
)
def test_question_reads_match_a_repo_registered_by_url(read: Any) -> None:
    """A repo registered as https://github.com/owner/repo still owns its questions.

    Questions name their repo as owner/repo; repos registered before register_repo
    normalized its input are stored as URLs. Comparing the two as they stand hid those
    repos' questions from the author and kept their defaults from ever settling.
    """
    mock = _mock_engine([])
    with patch("db._engine", return_value=mock):
        read()

    (call,) = mock.connect.return_value.execute.call_args_list
    sql = str(call[0][0])
    assert "SELECT repo_name FROM lachesis_repos" not in sql
    assert db._IN_REGISTERED_REPO in sql
    assert "regexp_replace(repo_name, '^(https?://)?github\\.com/', '')" in sql
    assert "'(\\.git)?/?$'" in sql


def test_search_answered_questions_matches_answered_questions_by_text() -> None:
    rows = [{"id": 4, "answer": "Yes.", "outcome": "standing_rule"}]
    mock = _mock_engine(rows)
    with patch("db._engine", return_value=mock):
        result = db.search_answered_questions("uid", "owner/repo", "priority labels")

    assert result == rows
    mock.begin.assert_not_called()
    (call,) = mock.connect.return_value.execute.call_args_list
    sql = str(call[0][0])
    assert "answered_at IS NOT NULL" in sql
    assert "question || ' ' || context || ' ' || answer" in sql
    assert "plainto_tsquery('english', :query)" in sql
    assert "ORDER BY answered_at DESC, id DESC" in sql
    assert call[0][1] == {"user_id": "uid", "repo_name": "owner/repo", "query": "priority labels"}


def test_answers_migration_allows_exactly_the_outcomes() -> None:
    from pathlib import Path
    from typing import get_args

    migration = (Path(db.__file__).parent / "alembic/versions/026_question_defaults.py").read_text()
    check = re.search(r"\"outcome IN \((.*?)\)\"", migration)
    assert check is not None
    assert re.findall(r"'(\w+)'", check.group(1)) == list(get_args(db.OutcomeKind))


def test_record_note_stores_the_note_and_its_event_in_one_transaction() -> None:
    row = {"id": 4, "repo_name": "owner/repo", "issue": 160, "type": "handoff"}
    mock = _mock_engine([row])
    with patch("db._engine", return_value=mock):
        result = db.record_note(
            "uid", "owner/repo", "implementer", "handoff", "Half done.", issue=160
        )

    assert result == row
    mock.begin.assert_called_once()
    note_call, event_call = mock.begin.return_value.execute.call_args_list
    assert "INSERT INTO lachesis_notes" in str(note_call[0][0])
    assert note_call[0][1] == {
        "user_id": "uid",
        "repo_name": "owner/repo",
        "issue": 160,
        "milestone": None,
        "role": "implementer",
        "type": "handoff",
        "text": "Half done.",
    }
    assert event_call[0][1] == {
        "user_id": "uid",
        "repo_name": "owner/repo",
        "kind": "note_added",
        "subject": "4",
    }


@pytest.mark.parametrize("subject", [{}, {"issue": 160, "milestone": "m1"}])
def test_record_note_refuses_anything_but_exactly_one_subject(subject: dict) -> None:
    mock = _mock_engine([])
    with patch("db._engine", return_value=mock), pytest.raises(ValueError, match="exactly one"):
        db.record_note("uid", "owner/repo", "implementer", "handoff", "Half done.", **subject)

    mock.begin.assert_not_called()


def test_record_note_refuses_an_unknown_type() -> None:
    mock = _mock_engine([])
    with patch("db._engine", return_value=mock), pytest.raises(ValueError, match="type"):
        db.record_note("uid", "owner/repo", "implementer", "handof", "x", issue=1)

    mock.begin.assert_not_called()


def test_list_notes_reads_a_milestones_notes_oldest_first() -> None:
    mock = _mock_engine([{"id": 1}, {"id": 2}])
    with patch("db._engine", return_value=mock):
        notes = db.list_notes("uid", "owner/repo", milestone="m1")

    assert notes == [{"id": 1}, {"id": 2}]
    (call,) = mock.connect.return_value.execute.call_args_list
    assert "(issue = :issue OR milestone = :milestone)" in str(call[0][0])
    assert "ORDER BY id" in str(call[0][0])
    assert call[0][1] == {
        "user_id": "uid",
        "repo_name": "owner/repo",
        "issue": None,
        "milestone": "m1",
    }


def _notes_migration() -> str:
    from pathlib import Path

    return (Path(db.__file__).parent / "alembic/versions/011_notes.py").read_text()


def test_notes_migration_refuses_update_delete_and_truncate() -> None:
    """Scenario: Editing refused — immutability lives in the database itself."""
    migration = _notes_migration()
    function = re.search(
        r"CREATE OR REPLACE FUNCTION lachesis_notes_immutable\(\).*?\$\$(.*?)\$\$",
        migration,
        re.DOTALL,
    )
    assert function is not None
    assert "RAISE EXCEPTION" in function.group(1)
    for timing in ("BEFORE UPDATE OR DELETE", "BEFORE TRUNCATE"):
        trigger = (
            rf"{timing} ON lachesis_notes\s+"
            r"FOR EACH \w+ EXECUTE FUNCTION lachesis_notes_immutable\(\)"
        )
        assert re.search(trigger, migration)


def test_notes_migration_allows_exactly_the_note_types_on_one_subject() -> None:
    from typing import get_args

    migration = _notes_migration()
    check = re.search(r"\"type IN \((.*?)\)\"", migration)
    assert check is not None
    assert re.findall(r"'(\w+)'", check.group(1)) == list(get_args(db.NoteType))
    assert '"(issue IS NULL) <> (milestone IS NULL)"' in migration


def test_record_usage_report_stores_the_report_and_its_event_in_one_transaction() -> None:
    row = {"id": 3, "repo_name": "owner/repo", "issue": 160, "cost_usd": 0.42}
    mock = _mock_engine([row])
    with patch("db._engine", return_value=mock):
        result = db.record_usage_report(
            "uid", "owner/repo", 160, "deepseek/deepseek-chat", "tests", 120_000, 8_000, 0.42
        )

    assert result == row
    mock.begin.assert_called_once()
    report_call, event_call = mock.begin.return_value.execute.call_args_list
    assert "INSERT INTO lachesis_usage_reports" in str(report_call[0][0])
    assert report_call[0][1] == {
        "user_id": "uid",
        "repo_name": "owner/repo",
        "issue": 160,
        "model": "deepseek/deepseek-chat",
        "kind": "tests",
        "tokens_in": 120_000,
        "tokens_out": 8_000,
        "cost_usd": 0.42,
        "account": None,
    }
    assert event_call[0][1] == {
        "user_id": "uid",
        "repo_name": "owner/repo",
        "kind": "usage_reported",
        "subject": "3",
    }


def test_record_usage_report_refuses_an_unknown_kind() -> None:
    mock = _mock_engine([])
    with patch("db._engine", return_value=mock), pytest.raises(ValueError, match="kind"):
        db.record_usage_report("uid", "owner/repo", 1, "m", "coding", 1, 1, None)

    mock.begin.assert_not_called()


def test_usage_reports_migration_requires_an_issue_and_allows_exactly_the_kinds() -> None:
    """A report that names no issue is refused by the database too."""
    from pathlib import Path
    from typing import get_args

    migration = (Path(db.__file__).parent / "alembic/versions/014_usage_reports.py").read_text()
    assert 'sa.Column("issue", sa.Integer(), nullable=False)' in migration
    assert _migrated_kinds() == list(get_args(db.UsageKind))


def _migrated_kinds() -> list[str]:
    """The kinds of work the database allows, as migration 039's upgrade sets them."""
    from pathlib import Path

    migration = (Path(db.__file__).parent / "alembic/versions/039_review_runs.py").read_text()
    upgrade = migration.split("def upgrade")[1].split("def downgrade")[0]
    check = re.search(r'_allow\("(.*?)"\)', upgrade)
    assert check is not None
    return re.findall(r"'([^']+)'", check.group(1))


def test_usage_by_issue_sums_tokens_per_issue_and_kind() -> None:
    from decimal import Decimal

    rows = [
        {"issue": 1, "key": "tests", "tokens": Decimal(5)},
        {"issue": 1, "key": "triage", "tokens": 2},
        {"issue": 2, "key": "implementation", "tokens": Decimal(40)},
    ]
    mock = _mock_engine(rows)
    with patch("db._engine", return_value=mock):
        result = db.usage_by_issue("uid", "owner/repo")

    assert result == {1: {"tests": 5, "triage": 2}, 2: {"implementation": 40}}
    assert all(type(t) is int for kinds in result.values() for t in kinds.values())
    sql, params = mock.connect.return_value.execute.call_args[0]
    assert "GROUP BY issue, kind" in str(sql)
    assert params == {"user_id": "uid", "repo_name": "owner/repo"}


def test_usage_by_issue_by_model_sums_tokens_per_issue_and_model() -> None:
    mock = _mock_engine([{"issue": 1, "key": "claude", "tokens": 7}])
    with patch("db._engine", return_value=mock):
        result = db.usage_by_issue("uid", "owner/repo", by="model")

    assert result == {1: {"claude": 7}}
    sql, _ = mock.connect.return_value.execute.call_args[0]
    assert "GROUP BY issue, model" in str(sql)


def test_record_run_outcome_stores_it_against_the_latest_run_with_its_event() -> None:
    row = {"id": 2, "run_id": 7, "model": "deepseek/deepseek-chat", "outcome": "rework"}
    mock = _mock_engine([row])
    with patch("db._engine", return_value=mock):
        result = db.record_run_outcome("uid", "owner/repo", 160, "implementation", "rework")

    assert result == {"repo_name": "owner/repo", "issue": 160, "kind": "implementation", **row}
    mock.begin.assert_called_once()
    outcome_call, event_call = mock.begin.return_value.execute.call_args_list
    sql = str(outcome_call[0][0])
    assert "FROM lachesis_usage_reports" in sql
    assert "ORDER BY id DESC LIMIT 1" in sql
    assert "INSERT INTO lachesis_run_outcomes" in sql
    assert outcome_call[0][1] == {
        "user_id": "uid",
        "repo_name": "owner/repo",
        "issue": 160,
        "kind": "implementation",
        "outcome": "rework",
        "model": None,
    }
    assert event_call[0][1] == {
        "user_id": "uid",
        "repo_name": "owner/repo",
        "kind": "run_outcome_reported",
        "subject": "2",
    }


def test_record_run_outcome_refuses_when_no_run_of_the_kind_is_on_the_issue() -> None:
    mock = _mock_engine([])
    with (
        patch("db._engine", return_value=mock),
        pytest.raises(ValueError, match="no tests run on issue 160"),
    ):
        db.record_run_outcome("uid", "owner/repo", 160, "tests", "retry")

    assert mock.begin.return_value.execute.call_count == 1


@pytest.mark.parametrize(("kind", "outcome"), [("coding", "retry"), ("tests", "merged")])
def test_record_run_outcome_refuses_an_unknown_kind_or_outcome(kind: str, outcome: str) -> None:
    mock = _mock_engine([])
    with patch("db._engine", return_value=mock), pytest.raises(ValueError, match="must be one of"):
        db.record_run_outcome("uid", "owner/repo", 1, kind, outcome)

    mock.begin.assert_not_called()


def test_list_runs_counts_each_runs_outcomes() -> None:
    from decimal import Decimal

    row = {
        "id": 7,
        "repo_name": "owner/repo",
        "issue": 160,
        "model": "m",
        "kind": "tests",
        "tokens_in": Decimal(100),
        "tokens_out": Decimal(10),
        "cost_usd": None,
        "rework": Decimal(1),
        "retries": Decimal(0),
        "audit_findings": Decimal(2),
    }
    mock = _mock_engine([row])
    with patch("db._engine", return_value=mock):
        (result,) = db.list_runs("uid")

    assert result == {
        **row,
        "tokens_in": 100,
        "tokens_out": 10,
        "rework": 1,
        "retries": 0,
        "audit_findings": 2,
    }
    counted = ("tokens_in", "tokens_out", "rework", "retries", "audit_findings")
    assert all(type(result[column]) is int for column in counted)
    sql, params = mock.connect.return_value.execute.call_args[0]
    assert "LEFT JOIN lachesis_run_outcomes" in str(sql)
    assert params == {"user_id": "uid", "start": None, "end": None}


def test_run_outcomes_migration_allows_exactly_the_outcomes_against_a_run() -> None:
    from pathlib import Path
    from typing import get_args

    migration = (Path(db.__file__).parent / "alembic/versions/017_run_outcomes.py").read_text()
    check = re.search(r"\"outcome IN \((.*?)\)\"", migration)
    assert check is not None
    assert re.findall(r"'([^']+)'", check.group(1)) == list(get_args(db.RunOutcome))
    assert '["lachesis_usage_reports.id"]' in migration
    assert 'down_revision: str | None = "016"' in migration


def test_set_estimate_replaces_the_issues_estimate() -> None:
    row = {"repo_name": "owner/repo", "issue": 230, "tokens": 4600}
    mock = _mock_engine([row])
    with patch("db._engine", return_value=mock):
        result = db.set_estimate(
            "uid", "owner/repo", 230, "implementation", "sprints", 4600, "normal", "kind", 8
        )

    assert result == row
    sql, params = mock.begin.return_value.execute.call_args[0]
    assert "INSERT INTO lachesis_estimates" in str(sql)
    assert "ON CONFLICT (user_id, repo_name, issue)" in str(sql)
    assert params == {
        "user_id": "uid",
        "repo_name": "owner/repo",
        "issue": 230,
        "kind": "implementation",
        "capability": "sprints",
        "tokens": 4600,
        "confidence": "normal",
        "basis": "kind",
        "samples": 8,
    }


def test_set_estimate_refuses_an_unknown_kind() -> None:
    mock = _mock_engine([])
    with patch("db._engine", return_value=mock), pytest.raises(ValueError, match="kind"):
        db.set_estimate("uid", "owner/repo", 1, "coding", None, None, "low", "none", 0)

    mock.begin.assert_not_called()


def test_estimates_migration_allows_exactly_the_typed_values_and_one_estimate_per_issue() -> None:
    from pathlib import Path
    from typing import get_args

    versions = Path(db.__file__).parent / "alembic/versions"
    migration = (versions / "016_estimates.py").read_text()
    bases = (versions / "028_point_prices.py").read_text().split("def downgrade")[0]
    for source, column, values in (
        (migration, "confidence", db.EstimateConfidence),
        (bases, "basis", db.EstimateBasis),
    ):
        check = re.search(rf"\"{column} IN \((.*?)\)\"", source)
        assert check is not None
        assert re.findall(r"'([^']+)'", check.group(1)) == list(get_args(values))
    assert _migrated_kinds() == list(get_args(db.UsageKind))
    assert 'sa.UniqueConstraint("user_id", "repo_name", "issue"' in migration
    assert 'down_revision: str | None = "015"' in migration


def test_set_fuel_replaces_the_accounts_report() -> None:
    from datetime import UTC, datetime

    resets_at = datetime(2026, 10, 11, 9, tzinfo=UTC)
    row = {"weekly_used_percent": 60.0, "weekly_resets_at": resets_at}
    mock = _mock_engine([row])
    with patch("db._engine", return_value=mock):
        result = db.set_fuel("uid", "main", 60.0, resets_at, None, 35.0)

    assert result == row
    mock.begin.assert_called_once()
    sql, params = mock.begin.return_value.execute.call_args[0]
    assert "INSERT INTO lachesis_fuel" in str(sql)
    assert "ON CONFLICT (account_id)" in str(sql)
    assert params == {
        "user_id": "uid",
        "account": "main",
        "weekly_used_percent": 60.0,
        "weekly_resets_at": resets_at,
        "shorter_limit_until": None,
        "five_hour_used_percent": 35.0,
    }


def test_get_fuel_is_the_primary_accounts_report() -> None:
    from datetime import UTC, datetime

    now = datetime(2026, 10, 6, tzinfo=UTC)
    rows = [
        {"name": "factory", "primary": True, "reported_at": now, "weekly_used_percent": 60.0},
        {"name": "main", "primary": False, "reported_at": now, "weekly_used_percent": 20.0},
    ]
    with (
        patch("db.list_fuel", return_value=rows),
        patch("db.get_overflow", return_value={"spent_usd": 3.0, "cap_usd": 10.0}),
    ):
        assert db.get_fuel("uid") == {
            **rows[0],
            "overflow_spent_usd": 3.0,
            "overflow_cap_usd": 10.0,
        }
    with patch("db.list_fuel", return_value=[{**rows[0], "reported_at": None}, rows[1]]):
        assert db.get_fuel("uid") is None


def test_accounts_migration_moves_each_report_to_a_primary_factory_account() -> None:
    from pathlib import Path

    migration = (Path(db.__file__).parent / "alembic/versions/020_accounts.py").read_text()
    assert "SELECT user_id, 'factory', 100, true FROM lachesis_fuel" in migration
    assert '"lachesis_fuel_account_id_key", "lachesis_fuel", ["account_id"]' in migration
    assert 'postgresql_where=sa.text("is_primary")' in migration
    assert 'down_revision: str | None = "019"' in migration


def test_list_estimates_reads_the_accounts_estimates() -> None:
    rows = [{"repo_name": "owner/repo", "issue": 7, "tokens": 1200}]
    mock = _mock_engine(rows)
    with patch("db._engine", return_value=mock):
        result = db.list_estimates("uid")

    conn = mock.connect.return_value.__enter__.return_value
    sql, params = conn.execute.call_args.args
    assert "FROM lachesis_estimates" in str(sql)
    assert params == {"user_id": "uid"}
    assert result == rows


def test_get_fuel_is_none_before_any_report() -> None:
    with patch("db._engine", return_value=_mock_engine([])):
        assert db.get_fuel("uid") is None


def test_fuel_migration_keeps_one_report_per_account() -> None:
    from pathlib import Path

    migration = (Path(db.__file__).parent / "alembic/versions/015_fuel.py").read_text()
    assert 'sa.UniqueConstraint("user_id"' in migration
    assert 'down_revision: str | None = "014"' in migration


def _sequenced_engine(firsts: list[dict | None]) -> MagicMock:
    """Return an engine whose successive execute() calls each yield one row from *firsts*."""
    mock = _mock_engine([])
    results = []
    for row in firsts:
        result = MagicMock()
        result.mappings.return_value.first.return_value = row
        results.append(result)
    mock.begin.return_value.execute.side_effect = results
    return mock


def _events(mock: MagicMock) -> list[tuple[str, str]]:
    return [
        (call[0][1]["kind"], call[0][1]["subject"])
        for call in mock.begin.return_value.execute.call_args_list
        if "INSERT INTO lachesis_events" in str(call[0][0])
    ]


_MILESTONE = {"id": 7, "title": "B", "spec_changes": [170, 172]}


def test_create_milestone_stores_it_its_spec_changes_and_events_in_one_transaction() -> None:
    event = {"id": 1}
    mock = _sequenced_engine([{"id": 7}, event, None, None, event, None, None, event, _MILESTONE])
    with patch("db._engine", return_value=mock):
        result = db.create_milestone("uid", "owner/repo", "B", "Goal", [170, 172])

    assert result == _MILESTONE
    mock.begin.assert_called_once()
    calls = mock.begin.return_value.execute.call_args_list
    assert "INSERT INTO lachesis_milestones" in str(calls[0][0][0])
    inserts = [c for c in calls if "INSERT INTO lachesis_milestone_spec_changes" in str(c[0][0])]
    assert [c[0][1]["spec_change"] for c in inserts] == [170, 172]
    assert _events(mock) == [
        ("milestone_created", "7"),
        ("milestone_spec_change_added", "7:170"),
        ("milestone_spec_change_added", "7:172"),
    ]


@pytest.mark.parametrize(
    ("dropped_at", "match"),
    [(None, r"already in milestone 3 \(A\);"), ("t", r"already in milestone 3 \(A\) \(dropped\)")],
)
def test_adding_a_spec_change_held_by_another_milestone_names_it(
    dropped_at: str | None, match: str
) -> None:
    mock = _sequenced_engine(
        [{"id": 7, "dropped_at": None}, {"id": 3, "title": "A", "dropped_at": dropped_at}]
    )
    with patch("db._engine", return_value=mock), pytest.raises(ValueError, match=match):
        db.add_milestone_spec_change("uid", "owner/repo", 7, 170)

    calls = mock.begin.return_value.execute.call_args_list
    assert "FOR UPDATE" in str(calls[0][0][0])
    assert not any("INSERT" in str(c[0][0]) for c in calls)


def test_a_dropped_milestone_takes_no_spec_changes() -> None:
    mock = _sequenced_engine([{"id": 7, "dropped_at": "t"}])
    with patch("db._engine", return_value=mock), pytest.raises(ValueError, match="dropped"):
        db.add_milestone_spec_change("uid", "owner/repo", 7, 170)


def test_removing_a_spec_change_records_the_event() -> None:
    mock = _sequenced_engine(
        [{"id": 7, "dropped_at": None}, {"spec_change": 170}, {"id": 1}, _MILESTONE]
    )
    with patch("db._engine", return_value=mock):
        db.remove_milestone_spec_change("uid", "owner/repo", 7, 170)

    assert _events(mock) == [("milestone_spec_change_removed", "7:170")]


def test_removing_a_spec_change_not_in_the_milestone_is_refused() -> None:
    mock = _sequenced_engine([{"id": 7, "dropped_at": None}, None])
    with (
        patch("db._engine", return_value=mock),
        pytest.raises(ValueError, match="not in milestone 7"),
    ):
        db.remove_milestone_spec_change("uid", "owner/repo", 7, 170)

    assert _events(mock) == []


@pytest.mark.parametrize(
    ("row", "match"),
    [
        ({"id": 7, "dropped_at": None}, "already started"),
        ({"id": 7, "dropped_at": "t"}, "is dropped"),
        (None, "not found"),
    ],
)
def test_only_a_planned_milestone_starts(row: dict | None, match: str) -> None:
    mock = _sequenced_engine([None, row])
    with patch("db._engine", return_value=mock), pytest.raises(ValueError, match=match):
        db.start_milestone("uid", "owner/repo", 7)

    assert _events(mock) == []


def test_starting_a_milestone_records_the_event() -> None:
    mock = _sequenced_engine([{"id": 7}, {"id": 1}, _MILESTONE])
    with patch("db._engine", return_value=mock):
        db.start_milestone("uid", "owner/repo", 7)

    assert _events(mock) == [("milestone_started", "7")]


def test_dropping_a_milestone_records_the_event() -> None:
    mock = _sequenced_engine([{"id": 7}, {"id": 1}, _MILESTONE])
    with patch("db._engine", return_value=mock):
        db.drop_milestone("uid", "owner/repo", 7)

    assert _events(mock) == [("milestone_dropped", "7")]


@pytest.mark.parametrize(
    ("last", "state", "recorded"),
    [
        (None, "active", False),
        (None, "verifying", True),
        ({"subject": "7:active"}, "verifying", True),
        ({"subject": "7:verifying"}, "verifying", False),
        ({"subject": "7:done"}, "verifying", True),
    ],
)
def test_record_milestone_state_records_only_a_change(
    last: dict | None, state: db.MilestoneState, recorded: bool
) -> None:
    mock = _sequenced_engine([{"id": 7, "dropped_at": None}, last, {"id": 1}])
    with patch("db._engine", return_value=mock):
        assert db.record_milestone_state("uid", "owner/repo", 7, state) is recorded

    lock, read = mock.begin.return_value.execute.call_args_list[:2]
    assert "FOR UPDATE" in str(lock[0][0])
    assert read[0][1]["prefix"] == "7:%"
    assert _events(mock) == ([("milestone_state_changed", f"7:{state}")] if recorded else [])


def test_milestones_migration_stores_no_state_and_one_milestone_per_spec_change() -> None:
    from pathlib import Path

    migration = (Path(db.__file__).parent / "alembic/versions/012_milestones.py").read_text()
    assert 'down_revision: str | None = "011"' in migration
    assert re.search(r'UniqueConstraint\(\s*"user_id",\s*"repo_name",\s*"spec_change",', migration)
    assert not re.search(r'sa\.Column\("(state|status)"', migration)


def test_list_runs_in_a_window_reads_only_the_runs_reported_in_it() -> None:
    start = datetime(2026, 9, 27, tzinfo=UTC)
    end = datetime(2026, 10, 4, tzinfo=UTC)
    mock = _mock_engine([])
    with patch("db._engine", return_value=mock):
        assert db.list_runs("uid", start=start, end=end) == []

    sql, params = mock.connect.return_value.execute.call_args[0]
    assert "r.created_at >= :start" in str(sql)
    assert "r.created_at < :end" in str(sql)
    assert params == {"user_id": "uid", "start": start, "end": end}


def test_milestones_done_between_reads_done_state_changes_in_the_window() -> None:
    start = datetime(2026, 9, 27, tzinfo=UTC)
    end = datetime(2026, 10, 4, tzinfo=UTC)
    row = {"repo_name": "owner/repo", "id": 3, "title": "M", "done_at": start}
    mock = _mock_engine([row])
    with patch("db._engine", return_value=mock):
        assert db.milestones_done_between("uid", start, end) == [row]

    sql, params = mock.connect.return_value.execute.call_args[0]
    assert "kind = 'milestone_state_changed'" in str(sql)
    assert "m.id::text || :done_suffix" in str(sql)
    assert params == {"user_id": "uid", "start": start, "end": end, "done_suffix": ":done"}


def test_claim_sprint_report_stores_the_report_once() -> None:
    start = datetime(2026, 9, 27, tzinfo=UTC)
    end = datetime(2026, 10, 4, tzinfo=UTC)
    row = {"sprint_start": start, "sprint_end": end, "report": {"findings": []}}
    mock = _mock_engine([row])
    with patch("db._engine", return_value=mock):
        assert db.claim_sprint_report("uid", start, end, {"findings": []}) == row

    sql, params = mock.begin.return_value.execute.call_args[0]
    assert "ON CONFLICT (user_id, sprint_end) DO NOTHING" in str(sql)
    assert params["report"] == '{"findings": []}'


def test_claim_sprint_report_lost_returns_none() -> None:
    start = datetime(2026, 9, 27, tzinfo=UTC)
    with patch("db._engine", return_value=_mock_engine([])):
        assert db.claim_sprint_report("uid", start, start, {}) is None


def test_sprint_reports_migration_keeps_one_report_per_sprint() -> None:
    from pathlib import Path

    migration = (Path(db.__file__).parent / "alembic/versions/019_sprint_reports.py").read_text()
    assert 'sa.UniqueConstraint("user_id", "sprint_end"' in migration
    assert 'down_revision: str | None = "018"' in migration


def test_set_overflow_replaces_the_users_overflow_report() -> None:
    row = {"spent_usd": 3.0, "cap_usd": 10.0}
    mock = _mock_engine([row])
    with patch("db._engine", return_value=mock):
        assert db.set_overflow("uid", 3.0, 10.0) == row

    sql, params = mock.begin.return_value.execute.call_args[0]
    assert "INSERT INTO lachesis_overflow" in str(sql)
    assert "ON CONFLICT (user_id)" in str(sql)
    assert params == {"user_id": "uid", "spent_usd": 3.0, "cap_usd": 10.0}


def test_overflow_migration_moves_the_primary_accounts_figures() -> None:
    from pathlib import Path

    migration = (Path(db.__file__).parent / "alembic/versions/021_overflow.py").read_text()
    assert "WHERE a.is_primary" in migration
    assert 'op.drop_column("lachesis_fuel", "overflow_cap_usd")' in migration
    assert 'down_revision: str | None = "020"' in migration


def test_judge_experiment_refuses_an_unknown_verdict() -> None:
    with patch("db._engine") as engine, pytest.raises(ValueError, match="verdict must be one of"):
        db.judge_experiment("uid", 1, 6, "abandoned", "Why.", datetime(2026, 10, 10, tzinfo=UTC))

    engine.assert_not_called()


def test_list_open_experiments_leaves_out_judged_experiments() -> None:
    mock = _mock_engine([])
    with patch("db._engine", return_value=mock):
        assert db.list_open_experiments("uid") == []

    sql = " ".join(str(mock.connect.return_value.execute.call_args[0][0]).split())
    assert "WHERE user_id = :user_id AND state = 'open'" in sql
    assert mock.connect.return_value.execute.call_args[0][1] == {"user_id": "uid"}


@pytest.mark.parametrize(
    ("verdict", "state"), [("kept", "kept"), ("reverted", "reverted"), ("extended", "open")]
)
def test_judge_experiment_appends_the_result_to_an_open_experiment(
    verdict: str, state: str
) -> None:
    row = {"id": 1, "state": state}
    mock = _mock_engine([row])
    judged_at = datetime(2026, 10, 10, tzinfo=UTC)
    with patch("db._engine", return_value=mock):
        assert db.judge_experiment("uid", 1, 6, verdict, "Why.", judged_at) == row

    sql, params = mock.begin.return_value.__enter__.return_value.execute.call_args[0]
    assert "state = 'open'" in str(sql)
    assert params["state"] == state
    assert json.loads(params["result"]) == [
        {"value": 6, "verdict": verdict, "reason": "Why.", "judged_at": str(judged_at)}
    ]


@pytest.mark.parametrize(
    ("found", "message"),
    [
        (None, "Experiment 1 not found"),
        ({"state": "reverted"}, "Experiment 1 is already reverted"),
        ({"state": "open"}, "already given one more sprint"),
    ],
)
def test_judge_experiment_says_why_it_judged_nothing(found: dict | None, message: str) -> None:
    conn = MagicMock()
    conn.execute.return_value.mappings.return_value.first.side_effect = [None, found]
    engine = MagicMock()
    engine.begin.return_value.__enter__.return_value = conn
    with patch("db._engine", return_value=engine), pytest.raises(ValueError, match=message):
        db.judge_experiment("uid", 1, 6, "extended", "Why.", datetime(2026, 10, 10, tzinfo=UTC))


def test_revoke_refresh_grant_expires_active_row() -> None:
    mock = _mock_engine([])
    conn = mock.begin.return_value.__enter__.return_value
    conn.execute.return_value.rowcount = 1
    with patch("db._engine", return_value=mock):
        assert db.revoke_refresh_grant("u1", "g1", "s0", 60) is True

    sql, params = conn.execute.call_args[0]
    normalized = " ".join(str(sql).split())
    assert "UPDATE lachesis_refresh_tokens SET expires_at = created_at" in normalized
    assert "expires_at > now()" in normalized
    assert params == {"grant": "g1", "user_id": "u1", "presented_sid": "s0", "grace_seconds": 60}

    conn.execute.return_value.rowcount = 0
    with patch("db._engine", return_value=mock):
        assert db.revoke_refresh_grant("u1", "g1", "s0", 60) is False


def test_purge_oauth_records_runs_both_deletes_in_one_transaction() -> None:
    mock = _mock_engine([])
    conn = mock.begin.return_value.__enter__.return_value
    first = MagicMock(rowcount=2)
    second = MagicMock(rowcount=5)
    conn.execute.side_effect = [first, second]

    with patch("db._engine", return_value=mock):
        result = db.purge_oauth_records(604800, 2592000)

    assert result == (2, 5)
    mock.begin.assert_called_once_with()
    assert conn.execute.call_count == 2
    client_sql, client_params = conn.execute.call_args_list[0][0]
    token_sql, token_params = conn.execute.call_args_list[1][0]
    assert "DELETE FROM lachesis_oauth_clients" in str(client_sql)
    assert client_params == {"unused_client_seconds": 604800, "retention_seconds": 2592000}
    assert "DELETE FROM lachesis_refresh_tokens" in str(token_sql)
    assert token_params == {"retention_seconds": 2592000}

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app import db

TS = "2027-01-06T17:00:00.000000+00:00"


def insert_task(conn: sqlite3.Connection, **overrides: object) -> int:
    row: dict[str, object] = {
        "title": "Buy milk",
        "raw_text": "buy milk",
        "status": "open",
        "bucket": "later",
        "due_date": None,
        "due_text": None,
        "source": "board",
        "source_ref": None,
        "created_at": TS,
        "updated_at": TS,
        "completed_at": None,
    }
    row.update(overrides)
    cursor = conn.execute(
        "INSERT INTO tasks (title, raw_text, status, bucket, due_date, due_text, source,"
        " source_ref, created_at, updated_at, completed_at)"
        " VALUES (:title, :raw_text, :status, :bucket, :due_date, :due_text, :source,"
        " :source_ref, :created_at, :updated_at, :completed_at)",
        row,
    )
    assert cursor.lastrowid is not None
    return cursor.lastrowid


def insert_event(conn: sqlite3.Connection, task_id: int) -> int:
    cursor = conn.execute(
        "INSERT INTO events (task_id, ts, actor, action, before_json, after_json)"
        " VALUES (?, ?, 'user', 'create', NULL, '{}')",
        (task_id, TS),
    )
    assert cursor.lastrowid is not None
    return cursor.lastrowid


def test_connection_uses_wal_and_foreign_keys(conn: sqlite3.Connection) -> None:
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_migrate_sets_version_and_is_idempotent(db_path: Path) -> None:
    conn = db.connect(db_path)
    assert db.schema_version(conn) == 0
    assert db.migrate(conn) == 1
    assert db.migrate(conn) == 1
    assert conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0] == 1
    conn.close()


def test_schema_version_is_single_row(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO schema_version (id, version) VALUES (2, 2)")


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "suggested"},
        {"status": "deleted"},
        {"bucket": None},
        {"bucket": "someday"},
        {"source": "reminders_inbox"},
        {"title": "   "},
        {"due_date": "2027-01-08", "due_text": None},
        {"due_date": None, "due_text": "Friday"},
        {"due_date": "Jan 8", "due_text": "Friday"},
        {"status": "done", "completed_at": None},
        {"status": "open", "completed_at": TS},
    ],
)
def test_check_constraints_reject_bad_rows(
    conn: sqlite3.Connection, overrides: dict[str, object]
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        insert_task(conn, **overrides)


def test_source_ref_is_unique_per_source(conn: sqlite3.Connection) -> None:
    insert_task(conn, source="email", source_ref="<abc@example.com>")
    insert_task(conn, source="imessage", source_ref="<abc@example.com>")
    insert_task(conn)  # NULL source_refs never collide
    insert_task(conn)
    with pytest.raises(sqlite3.IntegrityError):
        insert_task(conn, source="email", source_ref="<abc@example.com>")


def test_database_refuses_to_change_raw_text(conn: sqlite3.Connection) -> None:
    task_id = insert_task(conn)
    with pytest.raises(sqlite3.IntegrityError, match="write-once"):
        conn.execute("UPDATE tasks SET raw_text = 'changed' WHERE id = ?", (task_id,))
    # Other columns can still change.
    conn.execute("UPDATE tasks SET title = 'Buy oat milk' WHERE id = ?", (task_id,))


def test_events_are_append_only(conn: sqlite3.Connection) -> None:
    task_id = insert_task(conn)
    first = insert_event(conn, task_id)
    second = insert_event(conn, task_id)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE events SET after_json = '{\"x\": 1}' WHERE id = ?", (first,))
    # undone_by may be set once...
    conn.execute("UPDATE events SET undone_by = ? WHERE id = ?", (second, first))
    # ...and never changed or cleared afterwards.
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE events SET undone_by = NULL WHERE id = ?", (first,))


def test_events_require_an_existing_task(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        insert_event(conn, 999)


def test_transaction_rolls_back_on_error(conn: sqlite3.Connection) -> None:
    with pytest.raises(RuntimeError), db.transaction(conn):
        insert_task(conn)
        raise RuntimeError("boom")
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0

"""All writes to `tasks` and `events` (SPEC §5). Nothing else in the app may write them.

Every mutation runs in one transaction and logs exactly one event. Returned tasks are always
re-read from the database after the write (Rule 6).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from app import db
from app.dates import local_date, resolve_due_text
from app.errors import InvalidTransition, NotAllowed, NotFound, TodayFull
from app.models import ACTORS, BUCKETS, SOURCES, STATUSES, Action, Actor, Event, Task

TODAY_LIMIT = 10

_TASK_COLUMNS = (
    "id, title, raw_text, status, bucket, due_date, due_text, source, source_ref,"
    " rollover_count, created_at, updated_at, completed_at"
)


# --- helpers -----------------------------------------------------------------------------


def _resolve_now(now: datetime | None) -> datetime:
    """Callers inject `now`; the wall clock is only read here, at the boundary."""
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return now


def _timestamp(now: datetime) -> str:
    return now.astimezone(UTC).isoformat(timespec="microseconds")


def _check_choice(name: str, value: object, allowed: tuple[str, ...]) -> None:
    if value not in allowed:
        raise ValueError(f"invalid {name} {value!r}; expected one of {', '.join(allowed)}")


def _require_user(actor: str, action: str) -> None:
    _check_choice("actor", actor, ACTORS)
    if actor != "user":
        raise NotAllowed(f"actor {actor!r} may not {action} tasks; only the user can")


def _clean_title(title: str) -> str:
    cleaned = title.strip()
    if not cleaned:
        raise ValueError("title must not be empty")
    return cleaned


def _fetch_task(conn: sqlite3.Connection, task_id: int) -> Task:
    row = conn.execute(
        "SELECT " + _TASK_COLUMNS + " FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"no task with id {task_id}")
    return Task.from_row(row)


def _open_today(conn: sqlite3.Connection) -> list[Task]:
    rows = conn.execute(
        "SELECT " + _TASK_COLUMNS + " FROM tasks"
        " WHERE status = 'open' AND bucket = 'today' ORDER BY id"
    ).fetchall()
    return [Task.from_row(row) for row in rows]


def _in_today(task: Task | None) -> bool:
    return task is not None and task.status == "open" and task.bucket == "today"


def _ensure_today_room(conn: sqlite3.Connection, before: Task | None, after: Task) -> None:
    """Rule 3: raise TodayFull if this change would add an 11th open task to Today."""
    if not _in_today(after) or _in_today(before):
        return
    today = _open_today(conn)
    if len(today) >= TODAY_LIMIT:
        raise TodayFull(today)


def _snapshot(task: Task) -> str:
    return json.dumps(task.to_dict(), sort_keys=True)


def _log_event(
    conn: sqlite3.Connection,
    *,
    task_id: int,
    ts: str,
    actor: Actor,
    action: Action,
    before: Task | None,
    after: Task,
) -> int:
    cursor = conn.execute(
        "INSERT INTO events (task_id, ts, actor, action, before_json, after_json)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            task_id,
            ts,
            actor,
            action,
            None if before is None else _snapshot(before),
            _snapshot(after),
        ),
    )
    assert cursor.lastrowid is not None
    return cursor.lastrowid


def _write(
    conn: sqlite3.Connection,
    before: Task,
    *,
    actor: Actor,
    action: Action,
    ts: str,
    **changes: Any,
) -> tuple[Task, int]:
    """Apply `changes` to an existing task and log one event. Must run inside a transaction.

    raw_text, id, source, source_ref and created_at are never written here.
    """
    after = replace(before, **changes, updated_at=ts)
    _ensure_today_room(conn, before, after)
    conn.execute(
        "UPDATE tasks SET title = ?, status = ?, bucket = ?, due_date = ?, due_text = ?,"
        " rollover_count = ?, updated_at = ?, completed_at = ? WHERE id = ?",
        (
            after.title,
            after.status,
            after.bucket,
            after.due_date,
            after.due_text,
            after.rollover_count,
            after.updated_at,
            after.completed_at,
            after.id,
        ),
    )
    stored = _fetch_task(conn, before.id)
    event_id = _log_event(
        conn, task_id=stored.id, ts=ts, actor=actor, action=action, before=before, after=stored
    )
    return stored, event_id


# --- reads -------------------------------------------------------------------------------


def get_task(conn: sqlite3.Connection, task_id: int) -> Task:
    return _fetch_task(conn, task_id)


def list_tasks(
    conn: sqlite3.Connection,
    *,
    status: str | None = None,
    bucket: str | None = None,
    include_done: bool = False,
) -> list[Task]:
    """Open tasks by default; done too if `include_done`. Dismissed only if asked for by status."""
    if status is not None:
        _check_choice("status", status, STATUSES)
        statuses: tuple[str, ...] = (status,)
    else:
        statuses = ("open", "done") if include_done else ("open",)
    if bucket is not None:
        _check_choice("bucket", bucket, BUCKETS)

    rows = conn.execute(
        "SELECT " + _TASK_COLUMNS + " FROM tasks"
        " WHERE status IN (?, ?) AND (? IS NULL OR bucket = ?) ORDER BY id",
        (statuses[0], statuses[-1], bucket, bucket),
    ).fetchall()
    return [Task.from_row(row) for row in rows]


def history(conn: sqlite3.Connection, *, limit: int = 50) -> list[Event]:
    rows = conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [Event.from_row(row) for row in rows]


def export_all(conn: sqlite3.Connection) -> dict[str, Any]:
    tasks = conn.execute("SELECT " + _TASK_COLUMNS + " FROM tasks ORDER BY id").fetchall()
    events = conn.execute("SELECT * FROM events ORDER BY id").fetchall()
    return {
        "schema_version": db.schema_version(conn),
        "tasks": [Task.from_row(row).to_dict() for row in tasks],
        "events": [Event.from_row(row).to_dict() for row in events],
    }


# --- mutations ---------------------------------------------------------------------------


def add_task(
    conn: sqlite3.Connection,
    *,
    title: str,
    raw_text: str,
    source: str,
    actor: str,
    bucket: str | None = None,
    due_text: str | None = None,
    source_ref: str | None = None,
    now: datetime | None = None,
) -> Task:
    _require_user(actor, "create")
    now = _resolve_now(now)
    _check_choice("source", source, SOURCES)
    bucket = "later" if bucket is None else bucket
    _check_choice("bucket", bucket, BUCKETS)
    clean_title = _clean_title(title)
    due_date = None if due_text is None else resolve_due_text(due_text, now).isoformat()
    ts = _timestamp(now)

    with db.transaction(conn):
        pending = Task(
            id=0,
            title=clean_title,
            raw_text=raw_text,
            status="open",
            bucket=bucket,  # type: ignore[arg-type]  # validated above
            due_date=due_date,
            due_text=due_text,
            source=source,  # type: ignore[arg-type]  # validated above
            source_ref=source_ref,
            rollover_count=0,
            created_at=ts,
            updated_at=ts,
            completed_at=None,
        )
        _ensure_today_room(conn, None, pending)
        cursor = conn.execute(
            "INSERT INTO tasks (title, raw_text, status, bucket, due_date, due_text, source,"
            " source_ref, rollover_count, created_at, updated_at, completed_at)"
            " VALUES (?, ?, 'open', ?, ?, ?, ?, ?, 0, ?, ?, NULL)",
            (clean_title, raw_text, bucket, due_date, due_text, source, source_ref, ts, ts),
        )
        assert cursor.lastrowid is not None
        stored = _fetch_task(conn, cursor.lastrowid)
        _log_event(
            conn, task_id=stored.id, ts=ts, actor="user", action="create", before=None, after=stored
        )
    return _fetch_task(conn, stored.id)


def update_task(
    conn: sqlite3.Connection,
    task_id: int,
    *,
    actor: str,
    title: str | None = None,
    bucket: str | None = None,
    due_text: str | None = None,
    clear_due: bool = False,
    now: datetime | None = None,
) -> Task:
    """Edit an open task's title, bucket, or due date. raw_text can't be changed."""
    _require_user(actor, "update")
    now = _resolve_now(now)
    if due_text is not None and clear_due:
        raise ValueError("pass due_text or clear_due, not both")
    changes: dict[str, Any] = {}
    if title is not None:
        changes["title"] = _clean_title(title)
    if bucket is not None:
        _check_choice("bucket", bucket, BUCKETS)
        changes["bucket"] = bucket
    if due_text is not None:
        changes["due_text"] = due_text
        changes["due_date"] = resolve_due_text(due_text, now).isoformat()
    if clear_due:
        changes["due_text"] = None
        changes["due_date"] = None
    if not changes:
        raise ValueError("nothing to update")

    with db.transaction(conn):
        before = _fetch_task(conn, task_id)
        if before.status != "open":
            raise InvalidTransition(f"only open tasks can be edited (task is {before.status})")
        _write(conn, before, actor="user", action="update", ts=_timestamp(now), **changes)
    return _fetch_task(conn, task_id)


def complete_task(
    conn: sqlite3.Connection, task_id: int, *, actor: str, now: datetime | None = None
) -> Task:
    _require_user(actor, "complete")
    now = _resolve_now(now)
    ts = _timestamp(now)
    with db.transaction(conn):
        before = _fetch_task(conn, task_id)
        if before.status != "open":
            raise InvalidTransition(f"only open tasks can be completed (task is {before.status})")
        _write(conn, before, actor="user", action="complete", ts=ts, status="done", completed_at=ts)
    return _fetch_task(conn, task_id)


def reopen_task(
    conn: sqlite3.Connection, task_id: int, *, actor: str, now: datetime | None = None
) -> Task:
    _require_user(actor, "reopen")
    now = _resolve_now(now)
    with db.transaction(conn):
        before = _fetch_task(conn, task_id)
        if before.status != "done":
            raise InvalidTransition(f"only done tasks can be reopened (task is {before.status})")
        _write(
            conn,
            before,
            actor="user",
            action="reopen",
            ts=_timestamp(now),
            status="open",
            completed_at=None,
        )
    return _fetch_task(conn, task_id)


def dismiss_task(
    conn: sqlite3.Connection, task_id: int, *, actor: str, now: datetime | None = None
) -> Task:
    """'Remove' a task. Nothing is ever deleted (Rule 2)."""
    _require_user(actor, "dismiss")
    now = _resolve_now(now)
    with db.transaction(conn):
        before = _fetch_task(conn, task_id)
        if before.status != "open":
            raise InvalidTransition(f"only open tasks can be dismissed (task is {before.status})")
        _write(conn, before, actor="user", action="dismiss", ts=_timestamp(now), status="dismissed")
    return _fetch_task(conn, task_id)


def undo(
    conn: sqlite3.Connection, event_id: int, *, actor: str, now: datetime | None = None
) -> Task:
    """Rule 8: restore the task to its state before `event_id` and log an `undo` event.

    Undoing a `create` dismisses the task. An event can be undone only once, and only while
    the task is still exactly as that event left it (undo later events first).
    """
    _require_user(actor, "undo")
    now = _resolve_now(now)
    with db.transaction(conn):
        row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        if row is None:
            raise NotFound(f"no event with id {event_id}")
        event = Event.from_row(row)
        if event.undone_by is not None:
            raise InvalidTransition(f"event {event_id} was already undone")
        current = _fetch_task(conn, event.task_id)
        if current.to_dict() != json.loads(event.after_json):
            raise InvalidTransition(
                f"task {current.id} has changed since event {event_id};"
                " undo the later changes first"
            )

        if event.before_json is None:  # a create
            changes: dict[str, Any] = {"status": "dismissed", "completed_at": None}
        else:
            previous = json.loads(event.before_json)
            changes = {
                key: previous[key]
                for key in (
                    "title",
                    "status",
                    "bucket",
                    "due_date",
                    "due_text",
                    "rollover_count",
                    "completed_at",
                )
            }
        _, undo_event_id = _write(
            conn, current, actor="user", action="undo", ts=_timestamp(now), **changes
        )
        conn.execute("UPDATE events SET undone_by = ? WHERE id = ?", (undo_event_id, event_id))
    return _fetch_task(conn, event.task_id)


def nightly_rollover(conn: sqlite3.Connection, *, now: datetime) -> list[Task]:
    """Count a night for every open Today task (actor=system). Tasks stay in Today.

    Runs at most once per task per New York calendar date, so a repeated launchd run
    doesn't double-count. A rollover that was undone doesn't count.
    """
    now = _resolve_now(now)
    tonight = local_date(now)
    ts = _timestamp(now)
    rolled: list[Task] = []
    with db.transaction(conn):
        for task in _open_today(conn):
            last = conn.execute(
                "SELECT ts FROM events WHERE task_id = ? AND action = 'rollover'"
                " AND undone_by IS NULL ORDER BY id DESC LIMIT 1",
                (task.id,),
            ).fetchone()
            if last is not None and local_date(datetime.fromisoformat(last["ts"])) == tonight:
                continue
            stored, _ = _write(
                conn,
                task,
                actor="system",
                action="rollover",
                ts=ts,
                rollover_count=task.rollover_count + 1,
            )
            rolled.append(stored)
    return rolled

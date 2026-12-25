"""SPEC §4 rules and §5 core API. Each rule has tests that fail if it's broken."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from app import core
from app.errors import InvalidTransition, NotAllowed, NotFound, TodayFull, UnparseableDate
from app.models import Task
from tests.conftest import NOW

NY = ZoneInfo("America/New_York")
APP_DIR = Path(__file__).resolve().parent.parent / "app"


def add(conn: sqlite3.Connection, title: str = "Buy milk", **kwargs: Any) -> Task:
    kwargs.setdefault("raw_text", title.lower())
    kwargs.setdefault("source", "board")
    kwargs.setdefault("actor", "user")
    kwargs.setdefault("now", NOW)
    return core.add_task(conn, title=title, **kwargs)


def fill_today(conn: sqlite3.Connection, count: int = core.TODAY_LIMIT) -> list[Task]:
    return [add(conn, f"Today task {i}", bucket="today") for i in range(count)]


def event_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])


def task_rows(conn: sqlite3.Connection) -> list[tuple[Any, ...]]:
    return [tuple(row) for row in conn.execute("SELECT * FROM tasks ORDER BY id")]


def at_ny(year: int, month: int, day: int, hour: int) -> datetime:
    return datetime(year, month, day, hour, tzinfo=NY).astimezone(UTC)


# --- add_task --------------------------------------------------------------------------


def test_add_task_defaults(conn: sqlite3.Connection) -> None:
    task = add(conn, "Buy milk", raw_text="uh buy milk")
    assert task.status == "open"
    assert task.bucket == "later"
    assert task.raw_text == "uh buy milk"
    assert task.due_date is None and task.due_text is None
    assert task.rollover_count == 0
    assert task.created_at == task.updated_at == "2027-01-06T17:00:00.000000+00:00"
    assert task.completed_at is None


def test_add_task_returns_row_from_database(conn: sqlite3.Connection) -> None:
    task = add(conn, "  Call Sam  ", bucket="week")
    assert core.get_task(conn, task.id) == task


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"bucket": "someday"}, "bucket"),
        ({"source": "reminders_inbox"}, "source"),
        ({"actor": "admin"}, "actor"),
        ({"title": "  "}, "title"),
    ],
)
def test_add_task_validates_input(
    conn: sqlite3.Connection, kwargs: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        add(conn, **kwargs)
    assert event_count(conn) == 0


def test_list_tasks_filters(conn: sqlite3.Connection) -> None:
    milk = add(conn, "Milk", bucket="today")
    bread = add(conn, "Bread", bucket="week")
    eggs = add(conn, "Eggs")
    core.complete_task(conn, bread.id, actor="user", now=NOW)
    core.dismiss_task(conn, eggs.id, actor="user", now=NOW)

    assert [t.id for t in core.list_tasks(conn)] == [milk.id]
    assert [t.id for t in core.list_tasks(conn, include_done=True)] == [milk.id, bread.id]
    assert [t.id for t in core.list_tasks(conn, status="dismissed")] == [eggs.id]
    assert [t.id for t in core.list_tasks(conn, bucket="week", include_done=True)] == [bread.id]
    assert core.list_tasks(conn, bucket="later") == []


# --- Rule 1: the database is the truth -------------------------------------------------


def test_reads_reflect_writes_from_another_connection(
    conn: sqlite3.Connection, db_path: Path
) -> None:
    from app import db

    task = add(conn, "Milk")
    other = db.connect(db_path)
    core.update_task(other, task.id, actor="user", title="Oat milk", now=NOW)
    other.close()
    assert core.get_task(conn, task.id).title == "Oat milk"
    assert [t.title for t in core.list_tasks(conn)] == ["Oat milk"]


# --- Rule 2: no delete -----------------------------------------------------------------


def test_no_delete_statement_anywhere_in_app() -> None:
    offenders = [
        f"{path.relative_to(APP_DIR)}:{lineno}"
        for path in APP_DIR.rglob("*")
        if path.suffix in {".py", ".sql", ".html"}
        for lineno, line in enumerate(path.read_text().splitlines(), start=1)
        if re.search(r"\bDELETE\b", line, re.IGNORECASE)
    ]
    assert offenders == []


def test_core_exposes_no_delete_function() -> None:
    assert [name for name in dir(core) if "delete" in name.lower()] == []


def test_dismissed_task_is_still_in_the_database(conn: sqlite3.Connection) -> None:
    task = add(conn)
    core.dismiss_task(conn, task.id, actor="user", now=NOW)
    assert core.get_task(conn, task.id).status == "dismissed"


# --- Rule 3: Today holds 10 tasks max --------------------------------------------------


def test_today_limit_is_ten() -> None:
    assert core.TODAY_LIMIT == 10


def test_tenth_today_task_is_allowed_eleventh_raises(conn: sqlite3.Connection) -> None:
    today = fill_today(conn, core.TODAY_LIMIT)  # the 10th succeeds
    events_before = event_count(conn)
    with pytest.raises(TodayFull) as excinfo:
        add(conn, "One too many", bucket="today")
    assert [t.id for t in excinfo.value.today_tasks] == [t.id for t in today]
    assert event_count(conn) == events_before
    assert len(core.list_tasks(conn)) == core.TODAY_LIMIT


def test_moving_into_full_today_raises(conn: sqlite3.Connection) -> None:
    fill_today(conn)
    later = add(conn, "Later task")
    with pytest.raises(TodayFull):
        core.update_task(conn, later.id, actor="user", bucket="today", now=NOW)
    assert core.get_task(conn, later.id).bucket == "later"


def test_reopening_into_full_today_raises(conn: sqlite3.Connection) -> None:
    done = add(conn, "Finished", bucket="today")
    core.complete_task(conn, done.id, actor="user", now=NOW)
    fill_today(conn)  # completed tasks don't count, so there's room for 10 more
    with pytest.raises(TodayFull):
        core.reopen_task(conn, done.id, actor="user", now=NOW)


def test_undo_into_full_today_raises(conn: sqlite3.Connection) -> None:
    task = add(conn, "Was in today", bucket="today")
    core.update_task(conn, task.id, actor="user", bucket="week", now=NOW)
    move_event = core.history(conn, limit=1)[0]
    fill_today(conn)
    with pytest.raises(TodayFull):
        core.undo(conn, move_event.id, actor="user", now=NOW)


def test_editing_a_task_already_in_full_today_is_fine(conn: sqlite3.Connection) -> None:
    today = fill_today(conn)
    updated = core.update_task(conn, today[0].id, actor="user", title="Renamed", now=NOW)
    assert updated.title == "Renamed"
    core.update_task(conn, today[0].id, actor="user", bucket="today", now=NOW)


def test_done_and_dismissed_tasks_free_a_today_slot(conn: sqlite3.Connection) -> None:
    today = fill_today(conn)
    core.complete_task(conn, today[0].id, actor="user", now=NOW)
    add(conn, "Fits now", bucket="today")
    core.dismiss_task(conn, today[1].id, actor="user", now=NOW)
    add(conn, "Fits too", bucket="today")


# --- Rule 4: only the user changes tasks -----------------------------------------------


def _mutations(conn: sqlite3.Connection, actor: str) -> list[Callable[[], object]]:
    open_task = add(conn, "Open")
    done_task = add(conn, "Done")
    core.complete_task(conn, done_task.id, actor="user", now=NOW)
    last_event = core.history(conn, limit=1)[0]
    return [
        lambda: add(conn, "New", actor=actor),
        lambda: core.update_task(conn, open_task.id, actor=actor, title="X", now=NOW),
        lambda: core.complete_task(conn, open_task.id, actor=actor, now=NOW),
        lambda: core.reopen_task(conn, done_task.id, actor=actor, now=NOW),
        lambda: core.dismiss_task(conn, open_task.id, actor=actor, now=NOW),
        lambda: core.undo(conn, last_event.id, actor=actor, now=NOW),
    ]


@pytest.mark.parametrize("actor", ["model", "system"])
def test_non_user_actors_cannot_mutate(conn: sqlite3.Connection, actor: str) -> None:
    mutations = _mutations(conn, actor)
    rows_before, events_before = task_rows(conn), event_count(conn)
    for mutate in mutations:
        with pytest.raises(NotAllowed):
            mutate()
    assert task_rows(conn) == rows_before
    assert event_count(conn) == events_before


# --- Rule 5: no invented dates ---------------------------------------------------------


def test_due_date_is_resolved_from_due_text(conn: sqlite3.Connection) -> None:
    task = add(conn, due_text="Friday")  # NOW is Wed Jan 6, 2027
    assert task.due_text == "Friday"
    assert task.due_date == "2027-01-08"


def test_due_date_uses_the_injected_now(conn: sqlite3.Connection) -> None:
    on_friday = at_ny(2027, 1, 8, 12)
    task = add(conn, due_text="Friday", now=on_friday)
    assert task.due_date == "2027-01-15"


def test_no_due_text_means_no_due_date(conn: sqlite3.Connection) -> None:
    assert add(conn).due_date is None


def test_unparseable_due_text_raises_and_writes_nothing(conn: sqlite3.Connection) -> None:
    with pytest.raises(UnparseableDate):
        add(conn, due_text="blorp flarg")
    task = add(conn, due_text="Friday")
    rows_before, events_before = task_rows(conn), event_count(conn)
    with pytest.raises(UnparseableDate):
        core.update_task(conn, task.id, actor="user", due_text="whenever", now=NOW)
    assert task_rows(conn) == rows_before
    assert event_count(conn) == events_before


def test_update_and_clear_due_date(conn: sqlite3.Connection) -> None:
    task = add(conn)
    task = core.update_task(conn, task.id, actor="user", due_text="tomorrow", now=NOW)
    assert (task.due_text, task.due_date) == ("tomorrow", "2027-01-07")
    task = core.update_task(conn, task.id, actor="user", clear_due=True, now=NOW)
    assert (task.due_text, task.due_date) == (None, None)


def test_due_text_and_clear_due_together_is_an_error(conn: sqlite3.Connection) -> None:
    task = add(conn)
    with pytest.raises(ValueError):
        core.update_task(conn, task.id, actor="user", due_text="Friday", clear_due=True, now=NOW)


def test_core_has_no_way_to_set_due_date_directly() -> None:
    import inspect

    for name in ("add_task", "update_task"):
        assert "due_date" not in inspect.signature(getattr(core, name)).parameters


# --- Rule 6: confirmations come from the database --------------------------------------


def test_mutations_return_the_row_re_read_from_db(conn: sqlite3.Connection) -> None:
    task = add(conn, "Milk", bucket="week")
    results = [
        task,
        core.update_task(conn, task.id, actor="user", title="Oat milk", now=NOW),
        core.complete_task(conn, task.id, actor="user", now=NOW),
        core.reopen_task(conn, task.id, actor="user", now=NOW),
        core.dismiss_task(conn, task.id, actor="user", now=NOW),
    ]
    for result in results:
        assert isinstance(result, Task)
    assert results[-1] == core.get_task(conn, task.id)


def test_title_is_stored_trimmed_and_returned_trimmed(conn: sqlite3.Connection) -> None:
    task = add(conn, "  Call Sam  ", raw_text="  call sam  ")
    assert task.title == "Call Sam"
    assert task.raw_text == "  call sam  "  # raw text is kept exactly as given


# --- Rule 7: raw text is permanent -----------------------------------------------------


def test_raw_text_unchanged_through_every_mutation(conn: sqlite3.Connection) -> None:
    task = add(conn, "Milk", raw_text="umm buy the milk")
    core.update_task(conn, task.id, actor="user", title="Buy milk", bucket="today", now=NOW)
    core.complete_task(conn, task.id, actor="user", now=NOW)
    core.reopen_task(conn, task.id, actor="user", now=NOW)
    core.nightly_rollover(conn, now=NOW)
    core.dismiss_task(conn, task.id, actor="user", now=NOW)
    core.undo(conn, core.history(conn, limit=1)[0].id, actor="user", now=NOW)
    assert core.get_task(conn, task.id).raw_text == "umm buy the milk"


def test_update_task_has_no_raw_text_parameter() -> None:
    import inspect

    assert "raw_text" not in inspect.signature(core.update_task).parameters


# --- Rule 8: everything is undoable ----------------------------------------------------


def test_undo_create_dismisses_the_task(conn: sqlite3.Connection) -> None:
    task = add(conn)
    create_event = core.history(conn, limit=1)[0]
    assert create_event.action == "create"
    undone = core.undo(conn, create_event.id, actor="user", now=NOW)
    assert undone.status == "dismissed"
    assert core.get_task(conn, task.id).status == "dismissed"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda c, t: core.update_task(c, t.id, actor="user", title="New", bucket="week", now=NOW),
        lambda c, t: core.update_task(c, t.id, actor="user", due_text="Friday", now=NOW),
        lambda c, t: core.complete_task(c, t.id, actor="user", now=NOW),
        lambda c, t: core.dismiss_task(c, t.id, actor="user", now=NOW),
        lambda c, t: core.nightly_rollover(c, now=NOW),
    ],
)
def test_undo_restores_previous_state(
    conn: sqlite3.Connection, mutate: Callable[[sqlite3.Connection, Task], object]
) -> None:
    original = add(conn, "Original", bucket="today")
    mutate(conn, original)
    event = core.history(conn, limit=1)[0]
    later = NOW + timedelta(minutes=5)
    restored = core.undo(conn, event.id, actor="user", now=later)
    expected = original.to_dict() | {"updated_at": restored.updated_at}
    assert restored.to_dict() == expected
    assert restored.updated_at == "2027-01-06T17:05:00.000000+00:00"


def test_undo_writes_an_undo_event_and_marks_the_original(conn: sqlite3.Connection) -> None:
    task = add(conn)
    core.update_task(conn, task.id, actor="user", title="Changed", now=NOW)
    update_event = core.history(conn, limit=1)[0]
    core.undo(conn, update_event.id, actor="user", now=NOW)
    undo_event, original = core.history(conn, limit=2)
    assert undo_event.action == "undo"
    assert undo_event.actor == "user"
    assert original.id == update_event.id
    assert original.undone_by == undo_event.id


def test_undo_reopen_restores_done(conn: sqlite3.Connection) -> None:
    task = add(conn)
    done = core.complete_task(conn, task.id, actor="user", now=NOW)
    core.reopen_task(conn, task.id, actor="user", now=NOW + timedelta(hours=1))
    restored = core.undo(conn, core.history(conn, limit=1)[0].id, actor="user", now=NOW)
    assert restored.status == "done"
    assert restored.completed_at == done.completed_at


def test_an_undo_can_itself_be_undone(conn: sqlite3.Connection) -> None:
    task = add(conn)
    core.undo(conn, core.history(conn, limit=1)[0].id, actor="user", now=NOW)
    assert core.get_task(conn, task.id).status == "dismissed"
    core.undo(conn, core.history(conn, limit=1)[0].id, actor="user", now=NOW)
    assert core.get_task(conn, task.id).status == "open"


def test_cannot_undo_the_same_event_twice(conn: sqlite3.Connection) -> None:
    task = add(conn)
    core.update_task(conn, task.id, actor="user", title="Changed", now=NOW)
    event = core.history(conn, limit=1)[0]
    core.undo(conn, event.id, actor="user", now=NOW)
    with pytest.raises(InvalidTransition):
        core.undo(conn, event.id, actor="user", now=NOW)


def test_cannot_undo_an_event_that_later_changes_depend_on(conn: sqlite3.Connection) -> None:
    task = add(conn)
    core.update_task(conn, task.id, actor="user", title="First", now=NOW)
    first = core.history(conn, limit=1)[0]
    core.update_task(conn, task.id, actor="user", title="Second", now=NOW)
    with pytest.raises(InvalidTransition):
        core.undo(conn, first.id, actor="user", now=NOW)
    assert core.get_task(conn, task.id).title == "Second"


def test_undo_unknown_event_raises(conn: sqlite3.Connection) -> None:
    with pytest.raises(NotFound):
        core.undo(conn, 999, actor="user", now=NOW)


# --- Every mutation writes exactly one event in the same transaction -------------------


@pytest.mark.parametrize(
    ("action", "mutate"),
    [
        ("create", lambda c, t: add(c, "Another")),
        ("update", lambda c, t: core.update_task(c, t.id, actor="user", title="X", now=NOW)),
        ("complete", lambda c, t: core.complete_task(c, t.id, actor="user", now=NOW)),
        ("dismiss", lambda c, t: core.dismiss_task(c, t.id, actor="user", now=NOW)),
        ("rollover", lambda c, t: core.nightly_rollover(c, now=NOW)),
        (
            "undo",
            lambda c, t: core.undo(c, core.history(c, limit=1)[0].id, actor="user", now=NOW),
        ),
    ],
)
def test_each_mutation_writes_exactly_one_event(
    conn: sqlite3.Connection,
    action: str,
    mutate: Callable[[sqlite3.Connection, Task], object],
) -> None:
    task = add(conn, bucket="today")
    before = event_count(conn)
    mutate(conn, task)
    assert event_count(conn) == before + 1
    assert core.history(conn, limit=1)[0].action == action


def test_reopen_writes_exactly_one_event(conn: sqlite3.Connection) -> None:
    task = add(conn)
    core.complete_task(conn, task.id, actor="user", now=NOW)
    before = event_count(conn)
    core.reopen_task(conn, task.id, actor="user", now=NOW)
    assert event_count(conn) == before + 1
    assert core.history(conn, limit=1)[0].action == "reopen"


def test_event_snapshots_match_the_rows(conn: sqlite3.Connection) -> None:
    task = add(conn)
    created = core.history(conn, limit=1)[0]
    assert created.before_json is None
    assert json.loads(created.after_json) == task.to_dict()

    updated_task = core.update_task(conn, task.id, actor="user", title="New", now=NOW)
    updated = core.history(conn, limit=1)[0]
    assert updated.before_json is not None
    assert json.loads(updated.before_json) == task.to_dict()
    assert json.loads(updated.after_json) == updated_task.to_dict()
    assert updated.ts == "2027-01-06T17:00:00.000000+00:00"


def test_failed_event_write_rolls_back_the_task_change(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = add(conn)
    rows_before, events_before = task_rows(conn), event_count(conn)

    def broken_log(*args: object, **kwargs: object) -> int:
        raise RuntimeError("log failed")

    monkeypatch.setattr(core, "_log_event", broken_log)
    with pytest.raises(RuntimeError):
        core.update_task(conn, task.id, actor="user", title="Changed", now=NOW)
    with pytest.raises(RuntimeError):
        add(conn, "Never saved")
    assert task_rows(conn) == rows_before
    assert event_count(conn) == events_before


# --- State transitions -----------------------------------------------------------------


def test_complete_sets_completed_at_and_reopen_clears_it(conn: sqlite3.Connection) -> None:
    task = add(conn)
    done = core.complete_task(conn, task.id, actor="user", now=NOW)
    assert (done.status, done.completed_at) == ("done", "2027-01-06T17:00:00.000000+00:00")
    reopened = core.reopen_task(conn, task.id, actor="user", now=NOW)
    assert (reopened.status, reopened.completed_at) == ("open", None)


@pytest.mark.parametrize(
    ("setup", "attempt"),
    [
        ("done", lambda c, t: core.complete_task(c, t.id, actor="user", now=NOW)),
        ("open", lambda c, t: core.reopen_task(c, t.id, actor="user", now=NOW)),
        ("dismissed", lambda c, t: core.reopen_task(c, t.id, actor="user", now=NOW)),
        ("dismissed", lambda c, t: core.dismiss_task(c, t.id, actor="user", now=NOW)),
        ("dismissed", lambda c, t: core.complete_task(c, t.id, actor="user", now=NOW)),
        ("done", lambda c, t: core.dismiss_task(c, t.id, actor="user", now=NOW)),
        ("done", lambda c, t: core.update_task(c, t.id, actor="user", title="X", now=NOW)),
        ("dismissed", lambda c, t: core.update_task(c, t.id, actor="user", title="X", now=NOW)),
    ],
)
def test_invalid_transitions_raise(
    conn: sqlite3.Connection,
    setup: str,
    attempt: Callable[[sqlite3.Connection, Task], object],
) -> None:
    task = add(conn)
    if setup == "done":
        core.complete_task(conn, task.id, actor="user", now=NOW)
    elif setup == "dismissed":
        core.dismiss_task(conn, task.id, actor="user", now=NOW)
    events_before = event_count(conn)
    with pytest.raises(InvalidTransition):
        attempt(conn, task)
    assert event_count(conn) == events_before


def test_update_with_no_changes_is_an_error(conn: sqlite3.Connection) -> None:
    task = add(conn)
    with pytest.raises(ValueError):
        core.update_task(conn, task.id, actor="user", now=NOW)


@pytest.mark.parametrize(
    "attempt",
    [
        lambda c: core.get_task(c, 999),
        lambda c: core.update_task(c, 999, actor="user", title="X", now=NOW),
        lambda c: core.complete_task(c, 999, actor="user", now=NOW),
        lambda c: core.reopen_task(c, 999, actor="user", now=NOW),
        lambda c: core.dismiss_task(c, 999, actor="user", now=NOW),
    ],
)
def test_unknown_task_raises_not_found(
    conn: sqlite3.Connection, attempt: Callable[[sqlite3.Connection], object]
) -> None:
    with pytest.raises(NotFound):
        attempt(conn)


def test_naive_now_is_rejected(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        add(conn, now=datetime(2027, 1, 6, 12, 0))


# --- nightly_rollover ------------------------------------------------------------------


def test_rollover_increments_open_today_tasks_only(conn: sqlite3.Connection) -> None:
    today = add(conn, "Today", bucket="today")
    week = add(conn, "Week", bucket="week")
    done = add(conn, "Done today", bucket="today")
    core.complete_task(conn, done.id, actor="user", now=NOW)

    rolled = core.nightly_rollover(conn, now=at_ny(2027, 1, 7, 3))
    assert [t.id for t in rolled] == [today.id]
    assert core.get_task(conn, today.id).rollover_count == 1
    assert core.get_task(conn, today.id).bucket == "today"  # stays in Today
    assert core.get_task(conn, week.id).rollover_count == 0
    assert core.get_task(conn, done.id).rollover_count == 0
    event = core.history(conn, limit=1)[0]
    assert (event.actor, event.action) == ("system", "rollover")


def test_rollover_counts_accumulate_across_nights(conn: sqlite3.Connection) -> None:
    task = add(conn, bucket="today")
    for day in (7, 8, 9):
        core.nightly_rollover(conn, now=at_ny(2027, 1, day, 3))
    assert core.get_task(conn, task.id).rollover_count == 3


def test_rollover_runs_once_per_night(conn: sqlite3.Connection) -> None:
    task = add(conn, bucket="today")
    core.nightly_rollover(conn, now=at_ny(2027, 1, 7, 3))
    assert core.nightly_rollover(conn, now=at_ny(2027, 1, 7, 9)) == []
    assert core.get_task(conn, task.id).rollover_count == 1


def test_rollover_can_run_again_after_being_undone(conn: sqlite3.Connection) -> None:
    task = add(conn, bucket="today")
    core.nightly_rollover(conn, now=at_ny(2027, 1, 7, 3))
    core.undo(conn, core.history(conn, limit=1)[0].id, actor="user", now=NOW)
    core.nightly_rollover(conn, now=at_ny(2027, 1, 7, 4))
    assert core.get_task(conn, task.id).rollover_count == 1


# --- history and export ----------------------------------------------------------------


def test_history_is_newest_first_and_limited(conn: sqlite3.Connection) -> None:
    for i in range(5):
        add(conn, f"Task {i}")
    events = core.history(conn, limit=3)
    assert len(events) == 3
    assert [e.id for e in events] == sorted((e.id for e in events), reverse=True)


def test_export_all_is_json_serializable(conn: sqlite3.Connection) -> None:
    task = add(conn, due_text="Friday")
    core.dismiss_task(conn, task.id, actor="user", now=NOW)
    exported = json.loads(json.dumps(core.export_all(conn)))
    assert exported["schema_version"] == 1
    assert [t["id"] for t in exported["tasks"]] == [task.id]  # dismissed tasks included
    assert [e["action"] for e in exported["events"]] == ["create", "dismiss"]


def test_local_today_matches_new_york() -> None:
    from app.dates import local_date

    assert local_date(at_ny(2027, 1, 8, 23)) == date(2027, 1, 8)

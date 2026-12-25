-- 001: initial schema (SPEC §3).
-- The migration runner wraps this file in a single transaction.

CREATE TABLE schema_version (
    id      INTEGER PRIMARY KEY CHECK (id = 1),  -- single row
    version INTEGER NOT NULL
);

CREATE TABLE tasks (
    id             INTEGER PRIMARY KEY,
    title          TEXT    NOT NULL CHECK (length(trim(title)) > 0),
    raw_text       TEXT    NOT NULL,
    status         TEXT    NOT NULL CHECK (status IN ('open', 'done', 'dismissed')),
    bucket         TEXT    NOT NULL CHECK (bucket IN ('today', 'week', 'later')),
    due_date       TEXT    CHECK (due_date IS NULL OR date(due_date) IS due_date),
    due_text       TEXT,
    source         TEXT    NOT NULL
                   CHECK (source IN ('voice', 'chat', 'board', 'email', 'imessage')),
    source_ref     TEXT,
    rollover_count INTEGER NOT NULL DEFAULT 0 CHECK (rollover_count >= 0),
    created_at     TEXT    NOT NULL,
    updated_at     TEXT    NOT NULL,
    completed_at   TEXT,
    -- A due date only ever comes from a phrase, so the two travel together.
    CHECK ((due_date IS NULL) = (due_text IS NULL)),
    -- completed_at is set exactly when the task is done.
    CHECK ((status = 'done') = (completed_at IS NOT NULL))
);

-- Idempotent ingestion later: one task per external ID per source.
CREATE UNIQUE INDEX tasks_source_ref_unique
    ON tasks (source, source_ref) WHERE source_ref IS NOT NULL;

CREATE INDEX tasks_status_bucket ON tasks (status, bucket);

-- Rule 7: raw_text is write-once, enforced by the database as well as by core.
CREATE TRIGGER tasks_raw_text_write_once
BEFORE UPDATE OF raw_text ON tasks
WHEN NEW.raw_text IS NOT OLD.raw_text
BEGIN
    SELECT RAISE(ABORT, 'raw_text is write-once');
END;

CREATE TABLE events (
    id          INTEGER PRIMARY KEY,
    task_id     INTEGER NOT NULL REFERENCES tasks (id),
    ts          TEXT    NOT NULL,
    actor       TEXT    NOT NULL CHECK (actor IN ('user', 'model', 'system')),
    action      TEXT    NOT NULL CHECK (action IN (
                    'create', 'update', 'complete', 'reopen', 'dismiss', 'rollover', 'undo'
                )),
    before_json TEXT,
    after_json  TEXT    NOT NULL,
    undone_by   INTEGER REFERENCES events (id),
    CHECK ((action = 'create') = (before_json IS NULL))
);

CREATE INDEX events_task_id ON events (task_id);

-- The log is append-only. The one permitted change is setting undone_by, once.
CREATE TRIGGER events_append_only
BEFORE UPDATE ON events
WHEN OLD.undone_by IS NOT NULL
  OR NEW.undone_by IS NULL
  OR NEW.id          IS NOT OLD.id
  OR NEW.task_id     IS NOT OLD.task_id
  OR NEW.ts          IS NOT OLD.ts
  OR NEW.actor       IS NOT OLD.actor
  OR NEW.action      IS NOT OLD.action
  OR NEW.before_json IS NOT OLD.before_json
  OR NEW.after_json  IS NOT OLD.after_json
BEGIN
    SELECT RAISE(ABORT, 'events are append-only; only undone_by may be set, once');
END;

INSERT INTO schema_version (id, version) VALUES (1, 1);

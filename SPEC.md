# SPEC — Personal Task Clerk

A self-hosted task system that runs on a Mac Mini M4 at home. I capture tasks by voice, chat, or a web board. An LLM files and retrieves tasks. It never decides what matters. The database is the only source of truth.

**Design rule:** code does the tracking, the LLM does the talking. Anything that can be computed (dates, counts, limits, staleness) is computed in code, not by the model.

---

## 1. Goals and non-goals

### Goals (MVP)
- Capture tasks in under 10 seconds from my phone (voice), laptop, or the Mini.
- See everything on one board: Today, This Week, Later, Suggested.
- Never lose a capture, even when the Mini is unreachable.
- Never let the model invent, complete, or delete anything I didn't ask for.

### Non-goals (MVP), do not build
- Email, iMessage, or WhatsApp ingestion (Phase 2+)
- Morning or evening push notifications (Phase 2)
- The LLM layer itself (Step 4; the MVP works with no model)
- Labels, priorities, comments, subtasks, multiple boards, recurring tasks
- Multi-user support, public internet exposure, a mobile app (the board is a web page)

---

## 2. Stack

| Concern | Choice |
|---|---|
| Language | Python 3.12 |
| Env / deps | `uv` |
| Web | FastAPI + Uvicorn |
| DB | SQLite via stdlib `sqlite3` (no ORM), WAL mode |
| Templates | Jinja2 + HTMX (no React, no build step) |
| Tests | pytest |
| Date parsing | `dateparser`, resolved in `America/New_York` |
| Network | Bind `127.0.0.1` only. Expose to my devices with `tailscale serve` (gives HTTPS on the tailnet, which phones need for mic access). |
| Process mgmt | launchd plists in `deploy/` |
| Model (Step 4) | Ollama on localhost, model TBD by eval |

---

## 3. Data model

All timestamps are stored as UTC ISO-8601 strings. Due dates are local calendar dates (`YYYY-MM-DD`) in `America/New_York`.

### `tasks`
| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | |
| `title` | TEXT NOT NULL | Cleaned-up text |
| `raw_text` | TEXT NOT NULL | **Exactly what I said or typed. Never modified after insert.** |
| `status` | TEXT NOT NULL | `suggested` \| `open` \| `done` \| `dismissed` |
| `bucket` | TEXT | `today` \| `week` \| `later`. NULL when `status = suggested`. |
| `due_date` | TEXT | Local date or NULL. Only set from an explicit date phrase (see Rule 5). |
| `due_text` | TEXT | The original phrase the date came from ("Friday"), or NULL |
| `source` | TEXT NOT NULL | `voice` \| `chat` \| `board` \| `reminders_inbox` \| `email` \| `imessage` |
| `source_ref` | TEXT | External ID (email message-id, etc.). NULL for manual sources. |
| `rollover_count` | INTEGER NOT NULL DEFAULT 0 | Times it sat in Today overnight undone |
| `created_at` | TEXT NOT NULL | UTC |
| `updated_at` | TEXT NOT NULL | UTC |
| `completed_at` | TEXT | UTC |

Constraints:
- `UNIQUE(source, source_ref)` where `source_ref IS NOT NULL` (idempotent ingestion later).
- CHECK constraints on every enum column.
- CHECK: `(status = 'suggested') = (bucket IS NULL)`.

### `events` (append-only audit log)
| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | |
| `task_id` | INTEGER NOT NULL | FK → tasks |
| `ts` | TEXT NOT NULL | UTC |
| `actor` | TEXT NOT NULL | `user` \| `model` \| `system` |
| `action` | TEXT NOT NULL | `create` \| `update` \| `complete` \| `reopen` \| `approve` \| `dismiss` \| `rollover` \| `undo` |
| `before_json` | TEXT | Full row snapshot before; NULL on create |
| `after_json` | TEXT NOT NULL | Full row snapshot after |
| `undone_by` | INTEGER | FK → events.id of the undo event, if any |

Every task mutation writes exactly one event **in the same transaction**. No mutation path may skip the log.

### `schema_version`
A single-row table. Migrations are plain numbered `.sql` files in `app/migrations/`, applied in order at startup.

---

## 4. Rules (enforced in code, not prompts)

1. **The database is the truth.** Every answer about tasks comes from a query made at that moment, never from memory or chat history.
2. **No delete.** There is no delete function, endpoint, or SQL `DELETE` on `tasks` anywhere in the codebase. "Removing" a task means `dismissed`.
3. **Today holds 3 tasks max.** `core` raises `TodayFull` (carrying the current 3 Today tasks) on any change that would make it 4. The caller must ask which task to bump.
4. **Only the user creates open tasks or completes tasks.** `actor = model` may create tasks only as `status = suggested`. `actor = model` may never `complete`, `approve`, or `dismiss`. Only `actor = user` can do those. `actor = system` may only roll over tasks and create `suggested` tasks.
5. **No invented dates.** Callers pass `due_text` (a phrase), never a date. `core` resolves it with `dateparser` relative to now in `America/New_York`. If `due_text` is absent, `due_date` stays NULL. If `due_text` can't be parsed, raise `UnparseableDate` and don't guess.
6. **Confirmations come from the database.** After any write, the response text is built from the row re-read from the DB, not from the input.
7. **Raw text is permanent.** `raw_text` is set on insert and never updated.
8. **Everything is undoable.** `undo(event_id)` restores `before_json` and writes an `undo` event. Undoing a `create` sets the task to `dismissed`, because nothing gets deleted.

---

## 5. Core API (`app/core.py`, pure functions over a connection)

The only module that writes to `tasks` or `events`. The API, the board, and the future LLM layer all go through it.

```python
add_task(conn, *, title, raw_text, source, actor, bucket=None, due_text=None, source_ref=None) -> Task
    # actor=model|system → forced to status=suggested, bucket=None
    # actor=user → status=open, bucket defaults to 'later'

list_tasks(conn, *, status=None, bucket=None, include_done=False) -> list[Task]

update_task(conn, task_id, *, actor, title=None, bucket=None, due_text=None, clear_due=False) -> Task
    # model may not move a task into 'today'; it can only suggest

complete_task(conn, task_id, *, actor) -> Task      # user only
reopen_task(conn, task_id, *, actor) -> Task        # user only
approve_suggestion(conn, task_id, *, actor, bucket='later') -> Task  # user only
dismiss_task(conn, task_id, *, actor) -> Task       # user only

undo(conn, event_id, *, actor) -> Task              # user only
history(conn, *, limit=50) -> list[Event]

nightly_rollover(conn, *, now) -> list[Task]
    # open tasks in 'today': increment rollover_count, log 'rollover' (actor=system)
    # tasks stay in Today; the board flags rollover_count >= 3

export_all(conn) -> dict   # tasks + events, JSON-serializable
```

Errors: `TodayFull`, `NotAllowed` (actor can't do this), `UnparseableDate`, `NotFound`, `InvalidTransition`.

---

## 6. HTTP API (`app/api.py`)

Auth: every route requires `Authorization: Bearer <TOKEN>`, except the board, which uses an httpOnly cookie set at `/login` (a form where I paste the token once). The token lives in `.env`, never in git.

| Method | Path | Purpose |
|---|---|---|
| POST | `/capture` | `{text, source}` → MVP: one task, `title = raw_text = text`, bucket `later`, actor `user`. Returns `{confirmation, task}`. Confirmation is one short line for Siri to read. |
| GET | `/tasks` | Filters: `status`, `bucket` |
| POST | `/tasks` | Create (actor `user`) |
| PATCH | `/tasks/{id}` | Update title / bucket / due_text |
| POST | `/tasks/{id}/complete` | |
| POST | `/tasks/{id}/reopen` | |
| POST | `/tasks/{id}/approve` | |
| POST | `/tasks/{id}/dismiss` | |
| GET | `/events` | History |
| POST | `/events/{id}/undo` | |
| GET | `/export` | Full JSON dump |
| GET | `/healthz` | No auth. Returns `ok` only, so the Shortcut can tell whether the Mini is up. |

`TodayFull` → HTTP 409 with the current Today tasks in the body.

---

## 7. Board (`app/templates/`, HTMX)

- **Four columns:** Today (shows `n/3`), This Week, Later, Suggested.
- **Card:** title; raw text in small grey type underneath, if it differs from the title; due date; source icon; a flag if `rollover_count >= 3`.
- **Actions:** checkbox to complete, move-to dropdown or drag, inline edit of the title, approve and dismiss on Suggested cards.
- **"Done today" strip**, collapsed, with reopen.
- **History drawer** with the last 50 events and an undo button on each.
- Today-full error: show the 3 tasks inline and ask which to bump.
- Works on phone width. Add a manifest so "Add to Home Screen" works.

---

## 8. Voice capture (iPhone Shortcut, documented in `docs/shortcut.md`)

1. Dictate Text (on-device).
2. POST to `https://<mini>.<tailnet>.ts.net/capture` with the bearer token.
3. On success: Speak Text with `confirmation`.
4. On failure or timeout (5s): add the text to Apple Reminders list **"Inbox"**, then say "Saved offline."

`scripts/import_reminders_inbox.py` (Step 3b) pulls items from that list into tasks with `source = reminders_inbox`, then marks them complete in Reminders. It runs on a launchd timer.

---

## 9. Operations

- `scripts/backup.py`: uses `sqlite3`'s online `.backup()` to write `backups/tasks-YYYY-MM-DD.db`, keeps 30 days, and optionally copies to iCloud Drive. Runs nightly via launchd.
- `scripts/rollover.py`: calls `nightly_rollover` at 3:00 AM local.
- `deploy/*.plist`: the API server, backup, rollover, and reminders import.
- `docs/setup-mac-mini.md`: Energy settings (no sleep, restart after power failure), `tailscale serve`, Full Disk Access notes (needed later for iMessage only).

---

## 10. Build order and acceptance criteria

Each step is its own session/branch. Merge only when its tests pass and I've reviewed the flagged files.

**Step 1: Core.** Schema, migrations, `core.py`, and errors.
- Unit tests cover every rule in §4, including: model-created task is forced to suggested; model can't complete; 4th Today task raises; undo of create → dismissed; `raw_text` unchanged after update; every mutation writes exactly one event; "Friday" resolves correctly when today is Friday, Saturday, and Sunday (freeze time); `UnparseableDate` on gibberish.
- `grep -rn "DELETE" app/` finds nothing that touches `tasks`.

**Step 2: API.** FastAPI routes, auth, `/capture`, export.
- Tests with `TestClient`: 401 without a token; 409 on a full Today; `/capture` confirmation matches the DB row.

**Step 3: Board.** Templates plus the HTMX endpoints.
- Manual checklist in `docs/board-checklist.md`; at least smoke tests that pages render.

**Step 3b: Voice and offline fallback.** Shortcut doc and Reminders import script.

**Step 3c: Ops.** Backup, rollover, launchd plists, setup doc.

**→ Use it for 2 weeks. No new features.**

**Step 4: Model layer.** `app/llm.py` turns free text into calls to the 4 core functions (`add_task`, `list_tasks`, `update_task`, `complete_task` *as suggestions*), with actor `model`.
- The eval set `evals/phrases.yaml` is **written by me, not the agent**. The model is chosen by score on it.

**Phase 2+:** morning push, email triage (read-only, tool-less extraction → suggested), iMessage "who I owe" via `imsg`.

---

## 11. Repo layout

```
app/
  __init__.py
  config.py          # loads .env (TOKEN, DB_PATH, TZ)
  db.py              # connect, WAL, migrations
  core.py            # ALL task/event writes
  errors.py
  models.py          # Task, Event dataclasses
  api.py
  board.py           # HTMX routes
  migrations/001_init.sql
  templates/
  static/
scripts/  backup.py  rollover.py  import_reminders_inbox.py
deploy/   *.plist
docs/     shortcut.md  setup-mac-mini.md  board-checklist.md
evals/    phrases.yaml   # mine
tests/
SPEC.md  CLAUDE.md  README.md  pyproject.toml  .env.example
```

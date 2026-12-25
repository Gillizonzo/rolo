# SPEC — Personal Task Clerk

A self-hosted task system that runs on a Mac Mini M4 at home. I capture tasks by voice, chat, or a web board. The database is the only source of truth. A future LLM layer may help file and retrieve tasks (see `FUTURE.md`), but it will never decide what matters.

**Design rule:** code does the tracking, the LLM does the talking. Anything that can be computed (dates, counts, limits, staleness) is computed in code, not by the model.

---

## 1. Goals and non-goals

### Goals (MVP)
- Capture tasks in under 10 seconds from my phone (voice), laptop, or the Mini.
- See everything on one board: Today, This Week, Later.
- Never lose a capture, even when the Mini is unreachable.
- Never let anything but me create, complete, or remove a task.

### Non-goals (MVP), do not build
Ideas for later live in `FUTURE.md`. Nothing there gets built until it is moved into this spec.
- Suggested tasks (a review queue for tasks I didn't create myself)
- The LLM layer itself (the MVP works with no model)
- Automatic import from Apple Reminders
- Email, iMessage, or WhatsApp ingestion
- Morning or evening push notifications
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

---

## 3. Data model

All timestamps are stored as UTC ISO-8601 strings. Due dates are local calendar dates (`YYYY-MM-DD`) in `America/New_York`.

### `tasks`
| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | |
| `title` | TEXT NOT NULL | Cleaned-up text |
| `raw_text` | TEXT NOT NULL | **Exactly what I said or typed. Never modified after insert.** |
| `status` | TEXT NOT NULL | `open` \| `done` \| `dismissed` |
| `bucket` | TEXT NOT NULL | `today` \| `week` \| `later` |
| `due_date` | TEXT | Local date or NULL. Only set from an explicit date phrase (see Rule 5). |
| `due_text` | TEXT | The original phrase the date came from ("Friday"), or NULL |
| `source` | TEXT NOT NULL | `voice` \| `chat` \| `board` \| `email` \| `imessage` |
| `source_ref` | TEXT | External ID (email message-id, etc.). NULL for manual sources. |
| `rollover_count` | INTEGER NOT NULL DEFAULT 0 | Times it sat in Today overnight undone |
| `created_at` | TEXT NOT NULL | UTC |
| `updated_at` | TEXT NOT NULL | UTC |
| `completed_at` | TEXT | UTC |

Constraints:
- `UNIQUE(source, source_ref)` where `source_ref IS NOT NULL` (idempotent ingestion later).
- CHECK constraints on every enum column.

### `events` (append-only audit log)
| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | |
| `task_id` | INTEGER NOT NULL | FK → tasks |
| `ts` | TEXT NOT NULL | UTC |
| `actor` | TEXT NOT NULL | `user` \| `model` \| `system`. `model` is reserved for the future LLM layer; in the MVP it may not write anything (Rule 4). |
| `action` | TEXT NOT NULL | `create` \| `update` \| `complete` \| `reopen` \| `dismiss` \| `rollover` \| `undo` |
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
3. **Today holds 10 tasks max.** `core` raises `TodayFull` (carrying the current 10 Today tasks) on any change that would make it 11. The caller must ask which task to bump. The limit is one named constant (`TODAY_LIMIT = 10`), not a magic number scattered through the code.
4. **Only the user changes tasks.** Only `actor = user` may create, update, complete, reopen, dismiss, or undo. `actor = system` may only roll over tasks. `actor = model` may not perform any mutation; every attempt raises `NotAllowed`.
5. **No invented dates.** Callers pass `due_text` (a phrase), never a date. `core` resolves it relative to now in `America/New_York`. If `due_text` is absent, `due_date` stays NULL. If `due_text` can't be parsed, raise `UnparseableDate` and don't guess.
   - **Weekday phrases are resolved by our own code, not `dateparser`**, because `dateparser` gets them wrong (checked):
     - **"Friday"** (any weekday name alone) = the next such day *after* today. Said on a Friday, it means a week from today.
     - **"next Friday"** = that weekday in the *following* Sunday–Saturday week. Said on Sun Dec 27, 2026 → Fri Jan 8, 2027. Said on Wed Jan 6, 2027 → Fri Jan 15.
   - **Everything else** ("tomorrow", "Jan 12", "in 3 days") goes to `dateparser` with `PREFER_DATES_FROM='future'`.
   - Reference table (each row is a required test):

     | Said on | "Friday" | "next Friday" |
     |---|---|---|
     | Sun Dec 27, 2026 | Fri Jan 1 | Fri Jan 8 |
     | Wed Jan 6, 2027 | Fri Jan 8 | Fri Jan 15 |
     | Fri Jan 8, 2027 | Fri Jan 15 | Fri Jan 15 |
     | Sat Jan 9, 2027 | Fri Jan 15 | Fri Jan 15 |
     | Sun Jan 10, 2027 | Fri Jan 15 | Fri Jan 22 |
6. **Confirmations come from the database.** After any write, the response text is built from the row re-read from the DB, not from the input.
7. **Raw text is permanent.** `raw_text` is set on insert and never updated.
8. **Everything is undoable.** `undo(event_id)` restores `before_json` and writes an `undo` event. Undoing a `create` sets the task to `dismissed`, because nothing gets deleted.

---

## 5. Core API (`app/core.py`, pure functions over a connection)

The only module that writes to `tasks` or `events`. The API and the board both go through it.

```python
add_task(conn, *, title, raw_text, source, actor, bucket=None, due_text=None, source_ref=None) -> Task
    # actor=user only → status=open, bucket defaults to 'later'

list_tasks(conn, *, status=None, bucket=None, include_done=False) -> list[Task]

update_task(conn, task_id, *, actor, title=None, bucket=None, due_text=None, clear_due=False) -> Task  # user only

complete_task(conn, task_id, *, actor) -> Task      # user only
reopen_task(conn, task_id, *, actor) -> Task        # user only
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
| POST | `/tasks/{id}/dismiss` | |
| GET | `/events` | History |
| POST | `/events/{id}/undo` | |
| GET | `/export` | Full JSON dump |
| GET | `/healthz` | No auth. Returns `ok` only, so the Shortcut can tell whether the Mini is up. |

`TodayFull` → HTTP 409 with the current Today tasks in the body.

---

## 7. Board (`app/templates/`, HTMX)

- **Three columns:** Today (shows `n/10`), This Week, Later.
- **Card:** title; raw text in small grey type underneath, if it differs from the title; due date; source icon; a flag if `rollover_count >= 3`.
- **Actions:** checkbox to complete, move-to dropdown or drag, inline edit of the title, dismiss.
- **"Done today" strip**, collapsed, with reopen.
- **History drawer** with the last 50 events and an undo button on each.
- Today-full error: show the Today tasks inline and ask which to bump.
- Works on phone width. Add a manifest so "Add to Home Screen" works.

---

## 8. Voice capture (iPhone Shortcut, documented in `docs/shortcut.md`)

1. Dictate Text (on-device).
2. POST to `https://<mini>.<tailnet>.ts.net/capture` with the bearer token.
3. On success: Speak Text with `confirmation`.
4. On failure or timeout (5s): add the text to Apple Reminders list **"Inbox"**, then say "Saved offline."

There is no automatic import from that list. I re-enter anything saved offline by hand. (Auto-import is in `FUTURE.md`.)

---

## 9. Operations

- `scripts/backup.py`: uses `sqlite3`'s online `.backup()` to write `backups/tasks-YYYY-MM-DD.db`, keeps 30 days, and optionally copies to iCloud Drive. Runs nightly via launchd.
- `scripts/rollover.py`: calls `nightly_rollover` at 3:00 AM local.
- `deploy/*.plist`: the API server, backup, and rollover.
- `docs/setup-mac-mini.md`: Energy settings (no sleep, restart after power failure), `tailscale serve`.

---

## 10. Build order and acceptance criteria

Each step is its own session/branch. Merge only when its tests pass and I've reviewed the flagged files.

**Step 1: Core.** Schema, migrations, `core.py`, and errors.
- Unit tests cover every rule in §4, including: `model` actor is rejected on every mutation; `system` actor can only roll over; the 11th Today task raises `TodayFull` and the 10th doesn't; undo of create → dismissed; `raw_text` unchanged after update; every mutation writes exactly one event; every row of the Rule 5 weekday table resolves as shown (freeze time); `UnparseableDate` on gibberish.
- `grep -rn "DELETE" app/` finds nothing that touches `tasks`.

**Step 2: API.** FastAPI routes, auth, `/capture`, export.
- Tests with `TestClient`: 401 without a token; 409 on a full Today; `/capture` confirmation matches the DB row.

**Step 3: Board.** Templates plus the HTMX endpoints.
- Manual checklist in `docs/board-checklist.md`; at least smoke tests that pages render.

**Step 3b: Voice and offline fallback.** Shortcut doc.

**Step 3c: Ops.** Backup, rollover, launchd plists, setup doc.

**→ Use it for 2 weeks. No new features.** Afterwards, pick the next work from `FUTURE.md`.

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
scripts/  backup.py  rollover.py
deploy/   *.plist
docs/     shortcut.md  setup-mac-mini.md  board-checklist.md
tests/
SPEC.md  FUTURE.md  CLAUDE.md  README.md  pyproject.toml  .env.example
```

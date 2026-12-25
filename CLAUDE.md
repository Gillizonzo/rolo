# CLAUDE.md — instructions for coding agents

Read `SPEC.md` before doing anything. It is the source of truth. If this file and SPEC.md conflict, SPEC.md wins. If a task you're given conflicts with SPEC.md, stop and say so. Don't silently pick one.

## How to work here

- **One build step per session** (SPEC §10). Don't start the next step. Don't add things from Non-goals (SPEC §1) or `FUTURE.md`, even if they seem small or helpful.
- **Small diffs.** Prefer several focused commits over one large one. Each commit should pass `uv run pytest`.
- **Tests first for core logic.** Every rule in SPEC §4 needs a test that would fail if the rule were broken.
- **Ask, don't assume.** If the spec is ambiguous, write the question at the top of your summary and choose the most restrictive interpretation for now.
- **End every session with a summary:** what changed, which files need careful human review (see below), what's untested, and any open questions.

## Hard rules (never violate)

1. **No deleting tasks.** Never write `DELETE FROM tasks`, a delete function, or a delete endpoint. Use `status = 'dismissed'`.
2. **All writes go through `app/core.py`.** No other module issues `INSERT`/`UPDATE` on `tasks` or `events`.
3. **Every mutation logs exactly one event in the same transaction.**
4. **Never set `due_date` from anything but resolution of `due_text` per SPEC Rule 5** in `America/New_York` (our weekday rules, else `dateparser`). No defaults, no "probably meant."
5. **`raw_text` is write-once.**
6. **Confirmation strings are built from the row re-read from the DB.**
7. **Bind to `127.0.0.1` only.** Never `0.0.0.0`. Exposure happens through `tailscale serve`, outside the app.
8. **Secrets come from `.env`.** Never hardcode the token. Never commit `.env`, `*.db`, or `backups/`.
9. **Don't write or edit `evals/phrases.yaml`.** The human writes the expected outputs.
10. **No new dependencies** beyond those in SPEC §2 without asking.

## Files that need careful human review

Flag these in your summary whenever you touch them:
- `app/core.py`, `app/migrations/*`: all writes and the schema
- `app/api.py`, `app/board.py`: auth and anything that reads the token or cookie
- Anything doing date or time math
- `scripts/backup.py`
- `deploy/*.plist`

## Conventions

- Python 3.12, type hints everywhere, `ruff` for lint and format.
- Stdlib `sqlite3`, parameterized queries only (no f-string SQL), `PRAGMA foreign_keys=ON`, WAL mode.
- Times: store UTC ISO strings. Convert to `America/New_York` only for date resolution and display.
- Inject `now` into anything time-dependent so tests can freeze it. Don't call `datetime.now()` deep inside logic.
- Tests use a fresh temp-file DB per test (not `:memory:`, so WAL behaves like production).
- Keep the board server-rendered: Jinja2 + HTMX, no JS build step, minimal custom JS.

## Commands

```bash
uv sync                      # install
uv run pytest                # tests
uv run ruff check . && uv run ruff format .
uv run uvicorn app.api:app --host 127.0.0.1 --port 8765 --reload   # dev server
```

## Definition of done for a step

- All acceptance criteria for that step in SPEC §10 are met.
- `uv run pytest` and `uv run ruff check .` both pass.
- `grep -rn "DELETE" app/` shows nothing touching `tasks`.
- The summary lists files for review and open questions.

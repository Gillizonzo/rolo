# FUTURE — ideas parked for later

Features we know we may want but are **not** building yet. Nothing here is in scope. To build one, move it into `SPEC.md` (with its rules and acceptance criteria) first.

Coding agents: read this for context only. Do not implement anything from this file.

**Status key:** `idea` (not thought through) · `sketched` (rough design below) · `ready` (could move to SPEC as-is)

---

## Suggested tasks
**Status:** sketched · **Needed by:** LLM layer, email triage, iMessage

A review queue of tasks I didn't create myself, so nothing outside my control lands on the board directly.
- New status `suggested`, with no bucket until approved. A fourth board column, "Suggested", with approve and dismiss buttons.
- `approve_suggestion(conn, task_id, *, actor, bucket='later')`, user only, logs an `approve` event. Endpoint: `POST /tasks/{id}/approve`.
- `actor = model` and `actor = system` may create tasks only as `suggested`, and may never complete, approve, or dismiss.
- Migration note: this adds `suggested` to the `status` CHECK, `approve` to the `action` CHECK, and makes `bucket` nullable. SQLite can't change CHECK constraints in place, so the migration has to rebuild the `tasks` and `events` tables.
- Open question: a dismissed suggestion has no bucket. Decide whether `bucket` must be non-null for every status except `suggested`, or only for `open` and `done`.

## LLM layer
**Status:** sketched · **Depends on:** Suggested tasks

`app/llm.py` turns free text ("what's due this week?", "remind me to call Sam Friday") into calls to the core functions (`add_task`, `list_tasks`, `update_task`, `complete_task`), with `actor = model`. Every write becomes a suggestion.
- Runs on Ollama on localhost. The model is chosen by its score on an eval set.
- I write the eval set `evals/phrases.yaml` myself, not the agent.
- The design rule still applies: dates, counts, and limits are computed in code, never by the model.

## Automatic import from Apple Reminders
**Status:** sketched

`scripts/import_reminders_inbox.py` reads the Reminders "Inbox" list (where the Shortcut saves captures while the Mini is offline), creates tasks with `source = reminders_inbox`, then marks those reminders complete. Runs on a launchd timer.
- Open question: should imported tasks be `open` (I dictated them) or `suggested`? If the actor is `system`, the old rules make them `suggested`.
- Needs a new `reminders_inbox` value in the `source` CHECK (a table-rebuild migration).

## Morning and evening push notifications
**Status:** idea

A morning summary of Today and anything due, and possibly an evening nudge about undone Today tasks.

## Email triage
**Status:** idea · **Depends on:** Suggested tasks

Read-only. The model extracts possible tasks from email with no tool access, and they land as `suggested`. `source = email`, `source_ref` = message-id, so re-reading the same email can't create a duplicate.

## iMessage "who I owe"
**Status:** idea · **Depends on:** Suggested tasks

Spot messages I haven't replied to or promises I made, using `imsg`. Needs Full Disk Access on the Mini.

## WhatsApp ingestion
**Status:** idea

## Task organisation extras
**Status:** idea

Each of these was ruled out of the MVP and can be picked up on its own: labels, priorities, comments, subtasks, multiple boards, recurring tasks.

---

## Add new ideas below

<!-- Template:
## <Feature name>
**Status:** idea
What it is and why I want it.
-->

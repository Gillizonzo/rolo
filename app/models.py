"""Task and Event records (SPEC §3). Plain data; no database access here."""

from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass
from typing import Any, Literal

Status = Literal["open", "done", "dismissed"]
Bucket = Literal["today", "week", "later"]
Source = Literal["voice", "chat", "board", "email", "imessage"]
Actor = Literal["user", "model", "system"]
Action = Literal["create", "update", "complete", "reopen", "dismiss", "rollover", "undo"]

STATUSES: tuple[Status, ...] = ("open", "done", "dismissed")
BUCKETS: tuple[Bucket, ...] = ("today", "week", "later")
SOURCES: tuple[Source, ...] = ("voice", "chat", "board", "email", "imessage")
ACTORS: tuple[Actor, ...] = ("user", "model", "system")


@dataclass(frozen=True, slots=True)
class Task:
    id: int
    title: str
    raw_text: str
    status: Status
    bucket: Bucket
    due_date: str | None
    due_text: str | None
    source: Source
    source_ref: str | None
    rollover_count: int
    created_at: str
    updated_at: str
    completed_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Task:
        return cls(**{key: row[key] for key in row.keys()})  # noqa: SIM118 (Row iterates values)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class Event:
    id: int
    task_id: int
    ts: str
    actor: Actor
    action: Action
    before_json: str | None
    after_json: str
    undone_by: int | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Event:
        return cls(**{key: row[key] for key in row.keys()})  # noqa: SIM118 (Row iterates values)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

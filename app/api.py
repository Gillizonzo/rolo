"""HTTP API (SPEC §6). A thin layer over app.core: no SQL here, and every write goes via core.

Auth: every route needs `Authorization: Bearer <TOKEN>` except /healthz. Requests always act
as `user`; the client can never choose the actor. Run with:

    uv run uvicorn app.api:app --host 127.0.0.1 --port 8765
"""

from __future__ import annotations

import hmac
import sqlite3
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from app import core, db
from app.config import Settings, load_settings
from app.errors import InvalidTransition, NotAllowed, NotFound, TodayFull, UnparseableDate
from app.models import Task

ACTOR = "user"
BUCKET_LABELS = {"today": "Today", "week": "This Week", "later": "Later"}

# Email and iMessage stay closed until those features exist (FUTURE.md).
ApiSource = Literal["voice", "chat", "board"]
BucketIn = Literal["today", "week", "later"]
StatusIn = Literal["open", "done", "dismissed"]


# --- request bodies (unknown fields are rejected, so `actor` or `raw_text` can't sneak in) --


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _not_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be blank")
    return value


class CaptureIn(_Body):
    text: str
    source: ApiSource

    _text_not_blank = field_validator("text")(_not_blank)


class TaskCreate(_Body):
    title: str
    source: ApiSource
    raw_text: str | None = None
    bucket: BucketIn | None = None
    due_text: str | None = None

    _title_not_blank = field_validator("title")(_not_blank)


class TaskPatch(_Body):
    title: str | None = None
    bucket: BucketIn | None = None
    due_text: str | None = None
    clear_due: bool = False

    @model_validator(mode="after")
    def _check(self) -> TaskPatch:
        if self.title is not None:
            _not_blank(self.title)
        if self.due_text is not None and self.clear_due:
            raise ValueError("send due_text or clear_due, not both")
        nothing_set = self.title is None and self.bucket is None and self.due_text is None
        if nothing_set and not self.clear_due:
            raise ValueError("nothing to update")
        return self


# --- helpers -----------------------------------------------------------------------------


def capture_confirmation(task: Task) -> str:
    """One short line for Siri to read, built from the stored row (Rule 6)."""
    ending = "" if task.title.endswith((".", "!", "?")) else "."
    return f"Added to {BUCKET_LABELS[task.bucket]}: {task.title}{ending}"


def _error(status: int, code: str, message: str, **extra: Any) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": code, "message": message, **extra})


def require_token(request: Request) -> None:
    expected: str = request.app.state.settings.token
    scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
    valid = scheme.lower() == "bearer" and hmac.compare_digest(
        supplied.strip().encode(), expected.encode()
    )
    if not valid:
        raise HTTPException(
            status_code=401,
            detail="missing or invalid token",
            headers={"WWW-Authenticate": "Bearer"},
        )


# --- app ---------------------------------------------------------------------------------


def create_app(
    settings: Settings | None = None, *, clock: Callable[[], datetime] | None = None
) -> FastAPI:
    """Build the app. `settings` defaults to `.env`, loaded at startup; `clock` is for tests."""
    now: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.settings = settings or load_settings()
        conn = db.connect(app.state.settings.db_path)
        try:
            db.migrate(conn)
        finally:
            conn.close()
        yield

    # Interactive docs are off: they'd be routes without auth.
    app = FastAPI(title="rolo", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @contextmanager
    def connection(request: Request) -> Iterator[sqlite3.Connection]:
        conn = db.connect(request.app.state.settings.db_path)
        try:
            yield conn
        finally:
            conn.close()

    @app.exception_handler(TodayFull)
    async def _today_full(request: Request, exc: TodayFull) -> JSONResponse:
        return _error(
            409,
            "today_full",
            str(exc),
            limit=core.TODAY_LIMIT,
            today_tasks=[task.to_dict() for task in exc.today_tasks],
        )

    @app.exception_handler(UnparseableDate)
    async def _unparseable(request: Request, exc: UnparseableDate) -> JSONResponse:
        return _error(422, "unparseable_date", str(exc), due_text=exc.due_text)

    @app.exception_handler(NotFound)
    async def _not_found(request: Request, exc: NotFound) -> JSONResponse:
        return _error(404, "not_found", str(exc))

    @app.exception_handler(InvalidTransition)
    async def _invalid(request: Request, exc: InvalidTransition) -> JSONResponse:
        return _error(409, "invalid_transition", str(exc))

    @app.exception_handler(NotAllowed)
    async def _not_allowed(request: Request, exc: NotAllowed) -> JSONResponse:
        return _error(403, "not_allowed", str(exc))

    @app.get("/healthz", response_class=PlainTextResponse)
    def healthz() -> str:
        return "ok"

    api = APIRouter(dependencies=[Depends(require_token)])

    @api.post("/capture")
    def capture(body: CaptureIn, request: Request) -> dict[str, Any]:
        with connection(request) as conn:
            created = core.add_task(
                conn,
                title=body.text,
                raw_text=body.text,
                source=body.source,
                actor=ACTOR,
                bucket="later",
                now=now(),
            )
            stored = core.get_task(conn, created.id)
        return {"confirmation": capture_confirmation(stored), "task": stored.to_dict()}

    @api.get("/tasks")
    def list_tasks(
        request: Request,
        status: StatusIn | None = None,
        bucket: BucketIn | None = None,
        include_done: bool = False,
    ) -> list[dict[str, Any]]:
        with connection(request) as conn:
            tasks = core.list_tasks(conn, status=status, bucket=bucket, include_done=include_done)
        return [task.to_dict() for task in tasks]

    @api.post("/tasks", status_code=201)
    def create_task(body: TaskCreate, request: Request) -> dict[str, Any]:
        with connection(request) as conn:
            task = core.add_task(
                conn,
                title=body.title,
                raw_text=body.title if body.raw_text is None else body.raw_text,
                source=body.source,
                actor=ACTOR,
                bucket=body.bucket,
                due_text=body.due_text,
                now=now(),
            )
        return task.to_dict()

    @api.patch("/tasks/{task_id}")
    def update_task(task_id: int, body: TaskPatch, request: Request) -> dict[str, Any]:
        with connection(request) as conn:
            task = core.update_task(
                conn,
                task_id,
                actor=ACTOR,
                title=body.title,
                bucket=body.bucket,
                due_text=body.due_text,
                clear_due=body.clear_due,
                now=now(),
            )
        return task.to_dict()

    @api.post("/tasks/{task_id}/complete")
    def complete_task(task_id: int, request: Request) -> dict[str, Any]:
        with connection(request) as conn:
            return core.complete_task(conn, task_id, actor=ACTOR, now=now()).to_dict()

    @api.post("/tasks/{task_id}/reopen")
    def reopen_task(task_id: int, request: Request) -> dict[str, Any]:
        with connection(request) as conn:
            return core.reopen_task(conn, task_id, actor=ACTOR, now=now()).to_dict()

    @api.post("/tasks/{task_id}/dismiss")
    def dismiss_task(task_id: int, request: Request) -> dict[str, Any]:
        with connection(request) as conn:
            return core.dismiss_task(conn, task_id, actor=ACTOR, now=now()).to_dict()

    @api.get("/events")
    def list_events(
        request: Request, limit: Annotated[int, Query(ge=1, le=500)] = 50
    ) -> list[dict[str, Any]]:
        with connection(request) as conn:
            return [event.to_dict() for event in core.history(conn, limit=limit)]

    @api.post("/events/{event_id}/undo")
    def undo_event(event_id: int, request: Request) -> dict[str, Any]:
        with connection(request) as conn:
            return core.undo(conn, event_id, actor=ACTOR, now=now()).to_dict()

    @api.get("/export")
    def export(request: Request) -> dict[str, Any]:
        with connection(request) as conn:
            return core.export_all(conn)

    app.include_router(api)
    return app


app = create_app()

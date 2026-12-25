"""Errors raised by app.core (SPEC §5)."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.models import Task


class RoloError(Exception):
    """Base class for every error core raises on purpose."""


class TodayFull(RoloError):
    """A change would put more than TODAY_LIMIT open tasks in Today (Rule 3)."""

    def __init__(self, today_tasks: list[Task]) -> None:
        self.today_tasks = today_tasks
        super().__init__(
            f"Today already has {len(today_tasks)} tasks; choose one to move out first"
        )


class NotAllowed(RoloError):
    """The actor is not permitted to perform this action (Rule 4)."""


class UnparseableDate(RoloError):
    """due_text could not be resolved to a date (Rule 5). We never guess."""

    def __init__(self, due_text: str) -> None:
        self.due_text = due_text
        super().__init__(f"Couldn't understand the date {due_text!r}")


class NotFound(RoloError):
    """No task or event with that id."""


class InvalidTransition(RoloError):
    """The task isn't in a state that allows this action."""

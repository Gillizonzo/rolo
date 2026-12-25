"""Due-date resolution (SPEC §4, Rule 5). Pure functions: `now` is always passed in.

Weekday phrases follow the spec's own rules, because dateparser resolves them differently:
- "Friday"      → the next Friday strictly after today.
- "next Friday" → Friday of the following Sunday–Saturday week.
Anything else goes to dateparser, preferring future dates. Unresolvable text raises
UnparseableDate; nothing is ever guessed.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import dateparser

from app.errors import UnparseableDate

NY = ZoneInfo("America/New_York")

# Monday = 0 ... Sunday = 6, matching date.weekday().
_WEEKDAYS: dict[str, int] = {
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tue": 1,
    "tues": 1,
    "wednesday": 2,
    "wed": 2,
    "thursday": 3,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "friday": 4,
    "fri": 4,
    "saturday": 5,
    "sat": 5,
    "sunday": 6,
    "sun": 6,
}
_WEEKDAY_ALTERNATION = "|".join(sorted(_WEEKDAYS, key=len, reverse=True))
_WEEKDAY_PHRASE = re.compile(rf"(?:(next) )?({_WEEKDAY_ALTERNATION})", re.IGNORECASE)
_MENTIONS_WEEKDAY = re.compile(rf"\b(?:{_WEEKDAY_ALTERNATION})\b", re.IGNORECASE)


def _require_aware(now: datetime) -> None:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")


def local_date(now: datetime) -> date:
    """The calendar date in New York at `now`."""
    _require_aware(now)
    return now.astimezone(NY).date()


def upcoming_weekday(today: date, weekday: int) -> date:
    """The next `weekday` strictly after `today` (same weekday → one week out)."""
    days_ahead = (weekday - today.weekday()) % 7 or 7
    return today + timedelta(days=days_ahead)


def weekday_of_next_week(today: date, weekday: int) -> date:
    """`weekday` within the Sunday–Saturday week after the one containing `today`."""
    days_since_sunday = (today.weekday() + 1) % 7
    next_sunday = today - timedelta(days=days_since_sunday) + timedelta(days=7)
    return next_sunday + timedelta(days=(weekday + 1) % 7)


def resolve_due_text(due_text: str, now: datetime) -> date:
    """Resolve a date phrase relative to `now` in America/New_York."""
    today = local_date(now)
    phrase = " ".join(due_text.split())
    if not phrase:
        raise UnparseableDate(due_text)

    match = _WEEKDAY_PHRASE.fullmatch(phrase)
    if match is not None:
        weekday = _WEEKDAYS[match.group(2).lower()]
        if match.group(1):
            return weekday_of_next_week(today, weekday)
        return upcoming_weekday(today, weekday)

    # Any other phrasing that names a weekday is outside the spec's rules: refuse it rather
    # than let dateparser apply its own, different, weekday logic.
    if _MENTIONS_WEEKDAY.search(phrase):
        raise UnparseableDate(due_text)

    local_now = now.astimezone(NY).replace(tzinfo=None)
    parsed = dateparser.parse(
        phrase,
        languages=["en"],
        settings={
            "PREFER_DATES_FROM": "future",
            "RELATIVE_BASE": local_now,
            "RETURN_AS_TIMEZONE_AWARE": False,
        },
    )
    if parsed is None:
        raise UnparseableDate(due_text)
    return parsed.date()

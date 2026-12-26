"""Rule 5: due dates come only from resolving a phrase, never from guessing."""

from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from app.dates import resolve_due_text
from app.errors import UnparseableDate

NY = ZoneInfo("America/New_York")


def noon_ny(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 12, 0, tzinfo=NY).astimezone(UTC)


# SPEC §4, Rule 5 reference table. Every row is a required test.
REFERENCE_TABLE = [
    # said on,           "Friday",          "next Friday"
    (date(2026, 12, 27), date(2027, 1, 1), date(2027, 1, 8)),  # Sun
    (date(2027, 1, 6), date(2027, 1, 8), date(2027, 1, 15)),  # Wed
    (date(2027, 1, 8), date(2027, 1, 15), date(2027, 1, 15)),  # Fri
    (date(2027, 1, 9), date(2027, 1, 15), date(2027, 1, 15)),  # Sat
    (date(2027, 1, 10), date(2027, 1, 15), date(2027, 1, 22)),  # Sun
]


@pytest.mark.parametrize(("said_on", "friday", "next_friday"), REFERENCE_TABLE)
def test_reference_table(said_on: date, friday: date, next_friday: date) -> None:
    now = noon_ny(said_on)
    assert resolve_due_text("Friday", now) == friday
    assert resolve_due_text("next Friday", now) == next_friday


@pytest.mark.parametrize(
    ("phrase", "expected"),
    [
        # Said on Wed Jan 6, 2027.
        ("Wednesday", date(2027, 1, 13)),  # same weekday → a week out
        ("Thursday", date(2027, 1, 7)),
        ("Sunday", date(2027, 1, 10)),
        ("Monday", date(2027, 1, 11)),
        ("next Monday", date(2027, 1, 11)),  # Monday of the Sun–Sat week after this one
        ("next Sunday", date(2027, 1, 10)),
        ("next Saturday", date(2027, 1, 16)),
        ("next Wednesday", date(2027, 1, 13)),
    ],
)
def test_weekday_rules_apply_to_every_day(phrase: str, expected: date) -> None:
    assert resolve_due_text(phrase, noon_ny(date(2027, 1, 6))) == expected


@pytest.mark.parametrize("phrase", ["friday", "FRIDAY", "  Friday ", "fri", "Fri", "next  fri"])
def test_weekday_phrases_ignore_case_spacing_and_abbreviation(phrase: str) -> None:
    expected = date(2027, 1, 15) if "next" in phrase else date(2027, 1, 8)
    assert resolve_due_text(phrase, noon_ny(date(2027, 1, 6))) == expected


def test_weekday_uses_new_york_date_not_utc() -> None:
    # 22:00 Friday in New York is already Saturday in UTC.
    late_friday = datetime(2027, 1, 8, 22, 0, tzinfo=NY).astimezone(UTC)
    assert late_friday.date() == date(2027, 1, 9)
    assert resolve_due_text("Friday", late_friday) == date(2027, 1, 15)
    assert resolve_due_text("Saturday", late_friday) == date(2027, 1, 9)


@pytest.mark.parametrize(
    ("phrase", "expected"),
    [
        ("today", date(2027, 1, 6)),
        ("tomorrow", date(2027, 1, 7)),
        ("in 3 days", date(2027, 1, 9)),
        ("January 12", date(2027, 1, 12)),
        ("Jan 1", date(2028, 1, 1)),  # prefers the future
        ("2027-03-15", date(2027, 3, 15)),
    ],
)
def test_other_phrases_use_dateparser_preferring_future(phrase: str, expected: date) -> None:
    assert resolve_due_text(phrase, noon_ny(date(2027, 1, 6))) == expected


def test_dateparser_phrases_use_new_york_date() -> None:
    late_friday = datetime(2027, 1, 8, 22, 0, tzinfo=NY).astimezone(UTC)
    assert resolve_due_text("tomorrow", late_friday) == date(2027, 1, 9)


@pytest.mark.parametrize(
    "phrase",
    [
        "blorp flarg",
        "",
        "   ",
        # Weekday phrases outside the two defined forms are refused, not handed to dateparser,
        # which resolves weekdays differently from the spec.
        "this Friday",
        "on Friday",
        "Friday next week",
        "next next Friday",
        "Friday.",
    ],
)
def test_unparseable_phrases_raise(phrase: str) -> None:
    with pytest.raises(UnparseableDate):
        resolve_due_text(phrase, noon_ny(date(2027, 1, 6)))


def test_naive_now_is_rejected() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        resolve_due_text("Friday", datetime(2027, 1, 6, 12, 0))

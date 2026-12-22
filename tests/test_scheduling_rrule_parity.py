"""One RRULE parser, three call sites: scheduling ``occurrences``, task ``recurrence_dates``
and reminder ``first_occurrence``/``next_occurrence`` must agree on the same rules."""

from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from app.reminders.timing import TimingError, first_occurrence, next_occurrence, parse_rule
from app.scheduling.dates import occurrences, parse_rrule
from app.tasks.service import parse_recurrence, recurrence_dates

START = datetime(2026, 12, 23, 20, 0)  # Wed 20:00 local
END = date(2027, 3, 1)
RULES = (
    "FREQ=DAILY;UNTIL=20261227",
    "FREQ=DAILY;UNTIL=20261227T000000Z",
    "FREQ=DAILY;INTERVAL=2;UNTIL=20261229",
    "FREQ=WEEKLY;BYDAY=MO,FR",
    "FREQ=WEEKLY;BYDAY=MO,FR;UNTIL=20270101",
    "FREQ=WEEKLY;BYDAY=TU",
    "FREQ=WEEKLY;BYDAY=MO;UNTIL=20261228T013000Z",
    "FREQ=WEEKLY;BYDAY=MO;UNTIL=20261228T020000Z",
    "FREQ=WEEKLY;INTERVAL=2",
    "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,WE",
    "FREQ=DAILY;COUNT=3",
)


def _scheduling(rule: str, tz: ZoneInfo) -> list[date]:
    end = datetime.combine(END, time(23, 59), tzinfo=tz)
    return [o.date() for o in occurrences(rule, START, end, tz)]


def _tasks(rule: str, tz: ZoneInfo) -> list[date]:
    return recurrence_dates(
        parse_recurrence(rule),
        START.date(),
        window_start=START.date(),
        window_end=END,
        tz=tz,
        at=START.time(),
    )


def _reminders(rule: str, tz: ZoneInfo) -> list[date] | None:
    try:
        parsed = parse_rule(rule)
    except TimingError:
        return None  # COUNT and BYDAY with INTERVAL>1 are refused on purpose
    found: list[date] = []
    at = first_occurrence(parsed, START.replace(tzinfo=tz).astimezone(UTC), tz)
    while at is not None and at.astimezone(tz).date() <= END:
        found.append(at.astimezone(tz).date())
        at = next_occurrence(parsed, at, tz)
    return found


@pytest.mark.parametrize("tz_name", ["Asia/Dhaka", "America/New_York"])
@pytest.mark.parametrize("rule", RULES)
def test_three_wrappers_agree(rule: str, tz_name: str) -> None:
    tz = ZoneInfo(tz_name)
    expected = _scheduling(rule, tz)
    assert _tasks(rule, tz) == expected
    reminders = _reminders(rule, tz)
    if reminders is not None:
        assert reminders == expected


def test_reminders_refuse_only_their_deliberate_restrictions() -> None:
    refused = {r for r in RULES if _reminders(r, ZoneInfo("UTC")) is None}
    assert refused == {"FREQ=DAILY;COUNT=3", "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,WE"}


@pytest.mark.parametrize("rule", RULES)
def test_parsed_rules_are_identical(rule: str) -> None:
    shared = parse_rrule(rule)
    assert parse_recurrence(rule) == shared
    try:
        assert parse_rule(rule) == shared
    except TimingError:
        pass

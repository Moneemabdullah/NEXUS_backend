"""Pure reminder timing: offsets, day snapping, timezone edges, defaults, recurrence."""

from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.models import ReminderKind
from app.reminders.timing import (
    TimingError,
    all_day_target,
    check_not_past,
    compute_remind_at,
    default_offsets,
    first_occurrence,
    format_local,
    local_to_utc,
    next_occurrence,
    parse_rule,
    resolve_local,
    validate_offsets,
    with_wall_time,
)

DHAKA = ZoneInfo("Asia/Dhaka")  # UTC+6, no DST
NY = ZoneInfo("America/New_York")
NINE = time(9, 0)


def dhaka(y: int, m: int, d: int, hh: int = 0, mm: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=DHAKA).astimezone(UTC)


def test_minute_and_hour_offsets_are_exact() -> None:
    target = dhaka(2026, 12, 28, 14, 0)
    assert compute_remind_at(target, 120, tz=DHAKA, all_day=False, day_offset_time=NINE) == dhaka(
        2026, 12, 28, 12, 0
    )
    assert compute_remind_at(target, 0, tz=DHAKA, all_day=False, day_offset_time=NINE) == target
    # 1500 minutes is not a whole number of days: exact
    assert compute_remind_at(
        target, 1500, tz=DHAKA, all_day=False, day_offset_time=NINE
    ) == target - timedelta(minutes=1500)


def test_whole_day_offsets_snap_to_the_day_offset_time() -> None:
    target = dhaka(2026, 12, 28, 14, 0)
    assert compute_remind_at(
        target, 3 * 1440, tz=DHAKA, all_day=False, day_offset_time=NINE
    ) == dhaka(2026, 12, 25, 9, 0)
    assert compute_remind_at(
        target, 1440, tz=DHAKA, all_day=False, day_offset_time=time(20, 30)
    ) == dhaka(2026, 12, 27, 20, 30)


def test_day_snap_uses_the_local_date_across_midnight() -> None:
    # 00:30 Dhaka on Dec 25 is 18:30 UTC on Dec 24: "1 day before" is Dec 24 09:00 Dhaka,
    # not Dec 23 (which the UTC date would give).
    target = dhaka(2026, 12, 25, 0, 30)
    assert target.date() == date(2026, 12, 24)
    got = compute_remind_at(target, 1440, tz=DHAKA, all_day=False, day_offset_time=NINE)
    assert got == dhaka(2026, 12, 24, 9, 0)
    # and late in the evening local: 23:45 Dec 25 Dhaka is still Dec 25 locally
    late = dhaka(2026, 12, 25, 23, 45)
    assert compute_remind_at(late, 1440, tz=DHAKA, all_day=False, day_offset_time=NINE) == dhaka(
        2026, 12, 24, 9, 0
    )


def test_all_day_target_is_the_default_hour() -> None:
    target = all_day_target(date(2026, 12, 28), DHAKA, 9)
    assert target == dhaka(2026, 12, 28, 9, 0)
    assert compute_remind_at(target, 1440, tz=DHAKA, all_day=True, day_offset_time=NINE) == dhaka(
        2026, 12, 27, 9, 0
    )
    assert compute_remind_at(target, 60, tz=DHAKA, all_day=True, day_offset_time=NINE) == dhaka(
        2026, 12, 28, 8, 0
    )


def test_dst_gap_is_normalized() -> None:
    # 2026-03-08 02:30 does not exist in New York; the UTC round trip yields a real instant.
    value = local_to_utc(date(2026, 3, 8), time(2, 30), NY)
    assert value.tzinfo is UTC
    back = value.astimezone(NY)
    assert back.hour in (1, 3)
    # Day snapping across a DST change keeps the local wall time.
    target = datetime(2026, 3, 9, 14, 0, tzinfo=NY).astimezone(UTC)
    got = compute_remind_at(target, 2 * 1440, tz=NY, all_day=False, day_offset_time=NINE)
    assert got.astimezone(NY) == datetime(2026, 3, 7, 9, 0, tzinfo=NY)


def test_validate_offsets() -> None:
    assert validate_offsets([60, 1440, 60]) == (1440, 60)
    with pytest.raises(TimingError) as err:
        validate_offsets([1, 2, 3, 4, 5, 6])
    assert err.value.code == "too_many_offsets"
    with pytest.raises(TimingError):
        validate_offsets([40321])
    with pytest.raises(TimingError):
        validate_offsets([-1])


def test_check_not_past_grace() -> None:
    now = dhaka(2026, 12, 23, 12, 0)
    assert check_not_past(now + timedelta(minutes=1), now) == now + timedelta(minutes=1)
    assert check_not_past(now - timedelta(minutes=4), now) == now
    with pytest.raises(TimingError) as err:
        check_not_past(now - timedelta(minutes=6), now)
    assert err.value.code == "reminder_in_past"


def test_default_offsets_code_defaults_and_prefs() -> None:
    assert default_offsets(ReminderKind.EXAM, None) == (4320, 1440, 120)
    assert default_offsets(ReminderKind.ASSIGNMENT, None) == (1440, 180)
    assert default_offsets(ReminderKind.MEETING, None) == (30,)
    assert default_offsets(ReminderKind.CLASS, None) == ()
    assert default_offsets(ReminderKind.TASK, None) == ()
    pref = SimpleNamespace(enabled=True, offsets_minutes=[15])
    assert default_offsets(ReminderKind.CLASS, pref) == (15,)
    off = SimpleNamespace(enabled=False, offsets_minutes=[15])
    assert default_offsets(ReminderKind.EXAM, off) == ()


def test_resolve_and_format_local() -> None:
    naive = datetime(2026, 12, 24, 9, 0)
    assert resolve_local(naive, DHAKA) == dhaka(2026, 12, 24, 9, 0)
    aware = datetime(2026, 12, 24, 3, 0, tzinfo=UTC)
    assert resolve_local(aware, DHAKA) == aware
    assert format_local(aware, DHAKA) == "Thu 2026-12-24 09:00"


def test_recurrence_rules() -> None:
    daily = parse_rule("FREQ=DAILY")
    start = dhaka(2026, 12, 23, 8, 0)
    assert next_occurrence(daily, start, DHAKA) == dhaka(2026, 12, 24, 8, 0)
    every2 = parse_rule("RRULE:FREQ=DAILY;INTERVAL=2;UNTIL=20261226")
    assert next_occurrence(every2, start, DHAKA) == dhaka(2026, 12, 25, 8, 0)
    assert next_occurrence(every2, dhaka(2026, 12, 25, 8, 0), DHAKA) is None
    weekdays = parse_rule("FREQ=WEEKLY;BYDAY=MO,WE")
    # Wed Dec 23 -> Mon Dec 28
    assert next_occurrence(weekdays, start, DHAKA) == dhaka(2026, 12, 28, 8, 0)
    weekly = parse_rule("FREQ=WEEKLY")
    assert next_occurrence(weekly, start, DHAKA) == dhaka(2026, 12, 30, 8, 0)
    for bad in ("FREQ=HOURLY", "FREQ=DAILY;COUNT=3", "FREQ=DAILY;BYDAY=MO", "garbage", ""):
        with pytest.raises(TimingError):
            parse_rule(bad)


# --- recurrence: shared parser, UNTIL, BYDAY alignment, DST -----------------------------------


def test_reminder_rule_restrictions_and_messages() -> None:
    for bad, fragment in (
        ("FREQ=DAILY;COUNT=3", "COUNT"),
        ("FREQ=MONTHLY", "FREQ must be DAILY or WEEKLY"),
        ("FREQ=DAILY;INTERVAL=31", "INTERVAL must be a whole number from 1 to 30"),
        ("FREQ=WEEKLY;INTERVAL=2;BYDAY=MO", "BYDAY is supported only with INTERVAL=1"),
        ("FREQ=DAILY;BYDAY=MO", "BYDAY is supported only with FREQ=WEEKLY"),
        ("FREQ=DAILY;UNTIL=soon", "UNTIL must be a date"),
    ):
        with pytest.raises(TimingError) as info:
            parse_rule(bad)
        assert info.value.code == "invalid_recurrence_rule"
        assert fragment in info.value.message


def test_until_utc_instant_is_respected() -> None:
    """UNTIL=...T013000Z is Mon 07:30 Dhaka: a 20:00 Monday occurrence is after it."""
    rule = parse_rule("FREQ=WEEKLY;BYDAY=MO;UNTIL=20261228T013000Z")
    assert next_occurrence(rule, dhaka(2026, 12, 23, 20, 0), DHAKA) is None
    early = parse_rule("FREQ=WEEKLY;BYDAY=MO;UNTIL=20261228T020000Z")  # 08:00 Dhaka
    assert next_occurrence(early, dhaka(2026, 12, 23, 7, 0), DHAKA) == dhaka(2026, 12, 28, 7, 0)


def test_until_date_is_the_local_day_inclusive() -> None:
    rule = parse_rule("FREQ=DAILY;UNTIL=20261227")
    late = datetime(2026, 12, 26, 20, 0, tzinfo=NY).astimezone(UTC)  # Dec 28 01:00 UTC
    assert next_occurrence(rule, late, NY) == datetime(2026, 12, 27, 20, 0, tzinfo=NY)
    assert next_occurrence(rule, datetime(2026, 12, 27, 20, 0, tzinfo=NY), NY) is None


def test_first_occurrence_aligns_to_byday_and_until() -> None:
    rule = parse_rule("FREQ=WEEKLY;BYDAY=MO")
    wednesday = dhaka(2026, 12, 23, 20, 0)
    assert first_occurrence(rule, wednesday, DHAKA) == dhaka(2026, 12, 28, 20, 0)
    monday = dhaka(2026, 12, 28, 20, 0)
    assert first_occurrence(rule, monday, DHAKA) == monday
    ended = parse_rule("FREQ=WEEKLY;BYDAY=MO;UNTIL=20261227")
    assert first_occurrence(ended, wednesday, DHAKA) is None
    # A stored wall time earlier than the requested time moves to the next matching day.
    timed = parse_rule("FREQ=DAILY;BYHOUR=8;BYMINUTE=0")
    assert first_occurrence(timed, dhaka(2026, 12, 23, 9, 0), DHAKA) == dhaka(2026, 12, 24, 8)


def test_next_occurrence_keeps_the_wall_time_across_the_dst_gap() -> None:
    """A daily 02:30 New York reminder: 03:30 on the gap day only, then 02:30 again."""
    start = datetime(2026, 3, 7, 2, 30, tzinfo=NY).astimezone(UTC)
    rule = with_wall_time(parse_rule("FREQ=DAILY"), start, NY)
    assert rule.to_string() == "FREQ=DAILY;BYHOUR=2;BYMINUTE=30"
    seen = []
    at: datetime | None = start
    for _ in range(3):
        assert at is not None
        at = next_occurrence(rule, at, NY)
        assert at is not None
        seen.append(at.astimezone(NY).strftime("%d %H:%M"))
    assert seen == ["08 03:30", "09 02:30", "10 02:30"]

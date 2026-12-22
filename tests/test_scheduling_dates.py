"""Deterministic date resolution (Asia/Dhaka), local-time helpers and the RRULE subset."""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.scheduling.dates import (
    RRule,
    RRuleError,
    local_datetime,
    local_day_bounds,
    local_today,
    occurrences,
    parse_rrule,
    resolve_expression,
)

DHAKA = "Asia/Dhaka"
# Wednesday 2026-12-23 12:00 in Dhaka (UTC+6).
REF = datetime(2026, 12, 23, 6, 0, tzinfo=UTC)
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def resolve(text: str, now: datetime = REF, tz: str = DHAKA, order: str | None = None):  # type: ignore[no-untyped-def]
    return resolve_expression(text, now=now, tz=tz, date_order=order)


def dates(result) -> list[date]:  # type: ignore[no-untyped-def]
    return [c.date for c in result.candidates]


# --- relative days --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("today", date(2026, 12, 23)),
        ("tomorrow", date(2026, 12, 24)),
        ("Tomorrow", date(2026, 12, 24)),
        ("day after tomorrow", date(2026, 12, 25)),
        ("in 3 days", date(2026, 12, 26)),
        ("in two weeks", date(2027, 1, 6)),
        ("10 days from now", date(2027, 1, 2)),
        ("after 9 days", date(2027, 1, 1)),
        ("in a week", date(2026, 12, 30)),
    ],
)
def test_relative_days(text: str, expected: date) -> None:
    result = resolve(text)
    assert result.status == "resolved"
    assert result.date == expected
    assert result.timezone == DHAKA


def test_today_follows_the_local_date_not_utc() -> None:
    # 2026-12-23 19:30 UTC is already 24 Dec 01:30 in Dhaka.
    late = datetime(2026, 12, 23, 19, 30, tzinfo=UTC)
    assert resolve("today", now=late).date == date(2026, 12, 24)
    assert resolve("today", now=late, tz="UTC").date == date(2026, 12, 23)
    # And west of UTC the local date is still the previous day.
    early = datetime(2026, 12, 23, 3, 0, tzinfo=UTC)
    assert resolve("today", now=early, tz="America/New_York").date == date(2026, 12, 22)
    assert resolve("tomorrow", now=early, tz="Asia/Kolkata").date == date(2026, 12, 24)


# --- weekdays -------------------------------------------------------------------------------


@pytest.mark.parametrize("ref_offset", range(7))
@pytest.mark.parametrize("target", range(7))
def test_every_weekday_reference(ref_offset: int, target: int) -> None:
    """For each weekday as 'today' and each target weekday: bare, this, next, last."""
    ref_day = date(2026, 12, 21) + timedelta(days=ref_offset)  # Mon 21 Dec .. Sun 27 Dec
    now = datetime.combine(ref_day, time(12), tzinfo=ZoneInfo(DHAKA))
    t = ref_day.weekday()
    name = WEEKDAYS[target]

    bare = resolve(name, now=now)
    if target == t:
        assert bare.status == "ambiguous"
        assert dates(bare) == [ref_day, ref_day + timedelta(days=7)]
        assert "weekday_is_today" in bare.flags
    else:
        assert bare.status == "resolved"
        assert bare.date is not None
        assert bare.date.weekday() == target
        assert 1 <= (bare.date - ref_day).days <= 6

    this = resolve(f"this {name}", now=now)
    assert this.status == "resolved"
    assert this.date is not None and this.date.weekday() == target
    assert 0 <= (this.date - ref_day).days <= 6

    coming = ref_day + timedelta(days=(target - t) % 7 or 7)
    following = ref_day + timedelta(days=(7 - t) + target)  # in the next Monday-based week
    nxt = resolve(f"next {name}", now=now)
    if coming == following:
        assert nxt.status == "resolved"
        assert nxt.date == coming
    else:
        assert nxt.status == "ambiguous"
        assert nxt.date is None
        assert dates(nxt) == [coming, following]
        assert [c.reading for c in nxt.candidates] == ["coming", "following_week"]
        assert "next_weekday_ambiguous" in nxt.flags
    for candidate in dates(nxt):
        assert candidate.weekday() == target and candidate > ref_day

    last = resolve(f"last {name}", now=now)
    assert last.date is not None and last.date.weekday() == target
    assert 1 <= (ref_day - last.date).days <= 7
    assert "past_date" in last.flags


def test_next_weekday_examples_from_wednesday_23_december() -> None:
    assert dates(resolve("next friday")) == [date(2026, 12, 25), date(2027, 1, 1)]
    assert resolve("next monday").date == date(2026, 12, 28)
    assert resolve("next wednesday").date == date(2026, 12, 30)
    assert dates(resolve("next sunday")) == [date(2026, 12, 27), date(2027, 1, 3)]
    assert resolve("friday after next").date == date(2027, 1, 1)
    assert resolve("coming wed").date == date(2026, 12, 30)
    assert resolve("on Thu").date == date(2026, 12, 24)


# --- absolute dates and year rollover -------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected", "year_assumed"),
    [
        ("5 Jan", date(2027, 1, 5), True),
        ("Jan 5th", date(2027, 1, 5), True),
        ("5th of January", date(2027, 1, 5), True),
        ("December 31", date(2026, 12, 31), True),
        ("23 dec", date(2026, 12, 23), True),
        ("31 December 2026", date(2026, 12, 31), False),
        ("Jan 5, 2027", date(2027, 1, 5), False),
        ("2027-01-05", date(2027, 1, 5), False),
    ],
)
def test_textual_dates_roll_over_the_year(text: str, expected: date, year_assumed: bool) -> None:
    result = resolve(text)
    assert result.status == "resolved", result
    assert result.date == expected
    assert ("year_assumed" in result.flags) is year_assumed


@pytest.mark.parametrize(
    ("text", "candidate"),
    [
        ("22 Dec", date(2027, 12, 22)),  # yesterday's date -> next year
        ("22/12", date(2027, 12, 22)),
        ("29 feb", date(2028, 2, 29)),  # skips 2027 entirely
        ("29/2", date(2028, 2, 29)),
    ],
)
def test_far_assumed_year_is_ambiguous(text: str, candidate: date) -> None:
    result = resolve(text)
    assert result.status == "ambiguous" and result.date is None
    assert candidate in dates(result)
    assert {"year_assumed", "year_far"} <= set(result.flags)


def test_invalid_and_unrecognized_phrases() -> None:
    invalid = resolve("30 feb 2027")
    assert invalid.status == "unresolved"
    assert "invalid_date" in invalid.flags
    for text in ("next week", "soonish", "", "the 5th"):
        result = resolve(text)
        assert result.status == "unresolved"
        assert result.date is None


# --- DMY / MDY ------------------------------------------------------------------------------


def test_numeric_dates_dmy_mdy() -> None:
    ambiguous = resolve("05/06")
    assert ambiguous.status == "ambiguous"
    assert [(c.date, c.reading) for c in ambiguous.candidates] == [
        (date(2027, 6, 5), "dmy"),
        (date(2027, 5, 6), "mdy"),
    ]
    assert "date_order_ambiguous" in ambiguous.flags
    assert resolve("05/06", order="dmy").date == date(2027, 6, 5)
    assert resolve("05/06", order="mdy").date == date(2027, 5, 6)
    assert resolve("25/12/2026").date == date(2026, 12, 25)  # only DMY is valid
    assert resolve("12/25/2026").date == date(2026, 12, 25)  # only MDY is valid
    assert resolve("3.1.27").status == "ambiguous"
    assert resolve("07-07").date == date(2027, 7, 7)  # both readings agree
    assert resolve("10/01/2027").status == "ambiguous"
    # A stated weekday settles the order: 1 Oct 2027 is a Friday, 10 Jan 2027 a Sunday.
    fri = resolve("friday 1/10/2027")
    assert fri.status == "resolved" and fri.date == date(2027, 10, 1)
    assert "order_from_weekday" in fri.flags
    mismatch = resolve("monday 25/12/2026")
    assert mismatch.status == "ambiguous"
    assert "weekday_mismatch" in mismatch.flags


# --- offsets from an anchor -----------------------------------------------------------------


def test_n_days_before_an_anchor() -> None:
    result = resolve("3 days before 5 Jan")
    assert result.status == "resolved"
    assert result.date == date(2027, 1, 2)
    assert "relative_to_anchor" in result.flags
    assert resolve("the day before 1 jan 2027").date == date(2026, 12, 31)
    assert resolve("2 weeks before 20/01/2027").date == date(2027, 1, 6)
    assert resolve("one day after tomorrow").date == date(2026, 12, 25)
    # An ambiguous anchor stays ambiguous, shifted.
    shifted = resolve("2 days before next friday")
    assert dates(shifted) == [date(2026, 12, 23), date(2026, 12, 30)]
    assert shifted.status == "ambiguous"


# --- times and parts of the day -------------------------------------------------------------


def test_times_and_parts_of_day() -> None:
    result = resolve("tomorrow at 3pm")
    assert (result.date, result.start_time) == (date(2026, 12, 24), time(15))
    span = resolve("2-4pm on 28/12")
    assert (span.date, span.start_time, span.end_time) == (date(2026, 12, 28), time(14), time(16))
    morning = resolve("11-1pm friday")
    assert (morning.start_time, morning.end_time) == (time(11), time(13))
    assert resolve("friday 14:30").start_time == time(14, 30)
    assert resolve("friday at noon").start_time == time(12)
    bare = resolve("friday at 3")
    assert bare.status == "ambiguous"
    assert bare.time_candidates == (time(3), time(15))
    assert "time_am_pm_ambiguous" in bare.flags
    evening = resolve("tomorrow evening").to_dict()
    assert evening["part_of_day"] == {"name": "evening", "start": "17:00", "end": "21:00"}
    tonight = resolve("tonight").to_dict()
    assert tonight["date"] == "2026-12-23"
    assert tonight["part_of_day"]["end"] == "24:00"
    assert resolve("monday morning").to_dict()["part_of_day"]["start"] == "08:00"
    assert resolve("friday afternoon").part_of_day == "afternoon"


def test_to_dict_echoes_weekday_and_zone() -> None:
    out = resolve("next monday").to_dict()
    assert out["date"] == "2026-12-28"
    assert out["weekday"] == "Monday"
    assert out["timezone"] == DHAKA
    assert out["status"] == "resolved"


# --- local time helpers ---------------------------------------------------------------------


def test_local_time_helpers_and_offsets() -> None:
    assert local_today(REF, DHAKA) == date(2026, 12, 23)
    start, end = local_day_bounds(date(2026, 12, 24), DHAKA)
    assert start == datetime(2026, 12, 23, 18, tzinfo=UTC)
    assert end == datetime(2026, 12, 24, 18, tzinfo=UTC)
    # DST gap in New York (2027-03-14 02:30 does not exist): normalized forward.
    gap = local_datetime(date(2027, 3, 14), time(2, 30), "America/New_York")
    assert gap.astimezone(UTC) == datetime(2027, 3, 14, 7, 30, tzinfo=UTC)
    assert gap.hour == 3


# --- RRULE subset ---------------------------------------------------------------------------


def test_parse_rrule_subset() -> None:
    rule = parse_rrule("RRULE:FREQ=WEEKLY;BYDAY=MO,WE;COUNT=4")
    assert rule == RRule(freq="WEEKLY", byday=(0, 2), count=4)
    assert parse_rrule(rule.to_string()) == rule
    until = parse_rrule("FREQ=DAILY;UNTIL=20270110")
    assert until.until == date(2027, 1, 10) and until.until_at is None  # local date
    assert parse_rrule(until.to_string()) == until
    instant = parse_rrule("FREQ=DAILY;UNTIL=20270110T013000Z")
    assert instant.until_at == datetime(2027, 1, 10, 1, 30, tzinfo=UTC) and instant.until is None
    assert parse_rrule(instant.to_string()) == instant
    for bad in (
        "FREQ=YEARLY",
        "FREQ=WEEKLY;BYDAY=1MO",
        "FREQ=DAILY;COUNT=2;UNTIL=20270101",
        "FREQ=DAILY;BYHOUR=3",
        "FREQ=WEEKLY;BYMONTHDAY=3",
        "FREQ=DAILY;INTERVAL=0",
        "",
    ):
        with pytest.raises(RRuleError):
            parse_rrule(bad)


def test_occurrences() -> None:
    weekly = occurrences(
        "FREQ=WEEKLY;BYDAY=MO,WE;COUNT=4",
        datetime(2026, 12, 23, 10, 0),
        datetime(2027, 6, 1, tzinfo=UTC),
        DHAKA,
    )
    assert [o.date() for o in weekly] == [
        date(2026, 12, 23),
        date(2026, 12, 28),
        date(2026, 12, 30),
        date(2027, 1, 4),
    ]
    assert all(o.hour == 10 and o.utcoffset() == timedelta(hours=6) for o in weekly)
    daily = occurrences(
        "FREQ=DAILY;INTERVAL=2", datetime(2026, 12, 30, 9), datetime(2027, 1, 5, tzinfo=UTC), DHAKA
    )
    assert [o.day for o in daily] == [30, 1, 3]
    monthly = occurrences(
        "FREQ=MONTHLY;BYMONTHDAY=31",
        datetime(2026, 12, 31, 9),
        datetime(2027, 4, 1, tzinfo=UTC),
        DHAKA,
    )
    assert [o.date() for o in monthly] == [date(2026, 12, 31), date(2027, 1, 31), date(2027, 3, 31)]
    # Wall time survives a DST change.
    ny = occurrences(
        "FREQ=WEEKLY",
        datetime(2027, 3, 7, 9),
        datetime(2027, 3, 20, tzinfo=UTC),
        "America/New_York",
    )
    assert [o.hour for o in ny] == [9, 9]
    assert ny[0].utcoffset() != ny[1].utcoffset()


# --- audit repros: dotted times, midnight, past times ---------------------------------------

# Wednesday 2026-12-23 09:00 in Dhaka.
MORNING = datetime(2026, 12, 23, 3, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("text", "day", "start"),
    [
        ("at 12.30", date(2026, 12, 23), time(12, 30)),
        ("5.30pm", date(2026, 12, 23), time(17, 30)),
        ("5.30 p.m.", date(2026, 12, 23), time(17, 30)),
        ("friday 5.30 pm", date(2026, 12, 25), time(17, 30)),
        ("13.30 friday", date(2026, 12, 25), time(13, 30)),
        ("12.45", date(2026, 12, 23), time(12, 45)),  # not a valid date: only a time
    ],
)
def test_dotted_time_is_a_time(text: str, day: date, start: time) -> None:
    result = resolve(text, now=MORNING)
    assert result.status == "resolved", result
    assert (result.date, result.start_time) == (day, start)
    assert "dot_time_or_date" not in result.flags


def test_dotted_time_after_a_date_word_keeps_am_pm_ambiguity() -> None:
    result = resolve("tomorrow 5.30", now=MORNING)
    assert result.status == "ambiguous"
    assert dates(result) == [date(2026, 12, 24)]
    assert result.time_candidates == (time(5, 30), time(17, 30))


@pytest.mark.parametrize(
    ("text", "as_date", "as_times"),
    [
        ("12.30", date(2026, 12, 30), (time(12, 30),)),
        ("10.15", date(2027, 10, 15), (time(10, 15), time(22, 15))),
    ],
)
def test_bare_dotted_pair_is_date_or_time(
    text: str, as_date: date, as_times: tuple[time, ...]
) -> None:
    result = resolve(text, now=MORNING)
    assert result.status == "ambiguous" and result.date is None
    assert "dot_time_or_date" in result.flags
    assert as_date in dates(result) and date(2026, 12, 23) in dates(result)
    assert result.time_candidates == as_times


def test_dotted_dates_with_a_year_stay_dates() -> None:
    result = resolve("25.12.2026", now=MORNING)
    assert result.status == "resolved" and result.date == date(2026, 12, 25)
    assert result.start_time is None


@pytest.mark.parametrize("text", ["midnight", "12am", "00:00", "tonight at midnight"])
def test_midnight_without_a_date_is_the_next_midnight(text: str) -> None:
    result = resolve(text, now=MORNING)
    assert result.status == "resolved"
    assert (result.date, result.start_time) == (date(2026, 12, 24), time(0))
    assert "time_past" not in result.flags


@pytest.mark.parametrize("text", ["tomorrow midnight", "tomorrow 12am", "midnight tomorrow"])
def test_midnight_with_a_date_is_start_or_end_of_that_day(text: str) -> None:
    result = resolve(text, now=MORNING)
    assert result.status == "ambiguous"
    assert dates(result) == [date(2026, 12, 24), date(2026, 12, 25)]
    assert [c.reading for c in result.candidates] == ["start_of_day", "end_of_day"]
    assert "midnight_start_or_end" in result.flags


def test_explicit_00_00_with_a_date_is_that_day() -> None:
    result = resolve("tomorrow 00:00", now=MORNING)
    assert result.status == "resolved" and result.date == date(2026, 12, 24)


def test_time_past_flag() -> None:
    past = resolve("at 07", now=MORNING)
    assert past.status == "resolved" and "time_past" in past.flags
    later = resolve("at 18:00", now=MORNING)
    assert "time_past" not in later.flags
    other_day = resolve("tomorrow at 07", now=MORNING)
    assert "time_past" not in other_day.flags


# --- RRULE: allow-lists and UNTIL semantics -------------------------------------------------


def test_parse_rrule_allow_lists() -> None:
    assert parse_rrule("FREQ=WEEKLY;INTERVAL=52", max_interval=52).interval == 52
    with pytest.raises(RRuleError, match="INTERVAL"):
        parse_rrule("FREQ=WEEKLY;INTERVAL=53", max_interval=52)
    with pytest.raises(RRuleError, match="COUNT"):
        parse_rrule("FREQ=DAILY;COUNT=3", allow_count=False)
    with pytest.raises(RRuleError, match="FREQ"):
        parse_rrule("FREQ=MONTHLY", freqs=("DAILY", "WEEKLY"))
    with pytest.raises(RRuleError, match="BYDAY"):
        parse_rrule("FREQ=DAILY;BYDAY=MO", byday_freqs=("WEEKLY",))
    with pytest.raises(RRuleError, match="INTERVAL=1"):
        parse_rrule("FREQ=WEEKLY;INTERVAL=2;BYDAY=MO", byday_needs_interval_1=True)
    with pytest.raises(RRuleError, match="BYHOUR"):
        parse_rrule("FREQ=DAILY;BYHOUR=8")
    timed = parse_rrule("FREQ=DAILY;BYHOUR=2;BYMINUTE=30", allow_wall_time=True)
    assert timed.wall_time == time(2, 30)
    assert parse_rrule(timed.to_string(), allow_wall_time=True) == timed


def test_occurrences_until_date_is_the_local_day_and_utc_until_an_instant() -> None:
    start = datetime(2026, 12, 23, 20, 0)
    end = datetime(2027, 1, 31, tzinfo=UTC)
    ny = "America/New_York"
    # A date-only UNTIL includes that whole LOCAL day (20:00 NY on Dec 27 is Dec 28 UTC).
    local = occurrences("FREQ=DAILY;UNTIL=20261227", start, end, ny)
    assert [o.day for o in local] == [23, 24, 25, 26, 27]
    # A UTC UNTIL is an instant: 2026-12-27 00:00Z is Dec 26 19:00 in New York.
    instant = occurrences("FREQ=DAILY;UNTIL=20261227T000000Z", start, end, ny)
    assert [o.day for o in instant] == [23, 24, 25]


def test_occurrences_keep_a_skipped_wall_time_only_on_the_gap_day() -> None:
    found = occurrences(
        "FREQ=DAILY",
        datetime(2026, 3, 7, 2, 30),
        datetime(2026, 3, 11, tzinfo=UTC),
        "America/New_York",
    )
    assert [(o.day, o.hour, o.minute) for o in found] == [
        (7, 2, 30),
        (8, 3, 30),  # 02:30 does not exist on the gap day
        (9, 2, 30),
        (10, 2, 30),
    ]

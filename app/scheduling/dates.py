"""Deterministic date resolution, local-time helpers and the RRULE subset.

Nothing here calls an LLM or the network. ``resolve_expression`` turns a short phrase the
user typed ("next friday evening", "3 days before 5 Jan", "05/06") into a calendar date in
the user's timezone (Asia/Dhaka by default), and says so when the phrase has more than one
sensible reading instead of guessing:

- "next <weekday>" gives both the coming one and the one in the following (Monday-based)
  week when they differ;
- numeric dates whose two parts are both <= 12 give both DMY and MDY readings unless the
  caller knows the order;
- a bare hour 1-11 without am/pm gives both times;
- a missing year means the next occurrence on or after today (flag ``year_assumed``); when
  that puts the date more than ~300 days out (yesterday's date, Feb 29) the phrase is
  ambiguous (flag ``year_far``);
- "H.MM" is a time after "at", next to am/pm or beside a date word; a bare "a.b" that also
  reads as a date is ambiguous (flag ``dot_time_or_date``, both readings listed);
- "midnight"/"00:00" without a date is the next midnight; "<date> midnight" or "<date> 12am"
  is ambiguous between the start and the end of that day (flag ``midnight_start_or_end``);
- a time today that already passed carries the flag ``time_past``.

Weekdays are 0 = Monday (Python ``weekday()``) everywhere. Times of day are local wall
times; nonexistent local times (DST gaps) are normalized with a UTC round trip.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# --- zones and local time ------------------------------------------------------------------------


def zone(name: str | ZoneInfo) -> ZoneInfo:
    """``ZoneInfo`` for an IANA name. ``ValueError`` for unknown names."""
    if isinstance(name, ZoneInfo):
        return name
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"unknown time zone: {name!r}") from None


def valid_zone(name: str) -> bool:
    try:
        zone(name)
    except ValueError:
        return False
    return True


def local_datetime(day: date, at: time, tz: str | ZoneInfo) -> datetime:
    """The aware local datetime of ``day`` at ``at``. A wall time that does not exist (DST
    gap) is moved forward by the gap; an ambiguous one takes the first occurrence."""
    tzinfo = zone(tz)
    aware = datetime.combine(day, at.replace(tzinfo=None)).replace(tzinfo=tzinfo, fold=0)
    return aware.astimezone(UTC).astimezone(tzinfo)


def to_utc(day: date, at: time, tz: str | ZoneInfo) -> datetime:
    return local_datetime(day, at, tz).astimezone(UTC)


def as_utc(value: datetime) -> datetime:
    """Aware UTC (naive values are UTC: SQLite drops tzinfo)."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def local_day_bounds(day: date, tz: str | ZoneInfo) -> tuple[datetime, datetime]:
    """[start, end) of a local day, in UTC."""
    return to_utc(day, time(0), tz), to_utc(day + timedelta(days=1), time(0), tz)


def local_today(now: datetime, tz: str | ZoneInfo) -> date:
    return as_utc(now).astimezone(zone(tz)).date()


def fmt_local(value: datetime, tz: str | ZoneInfo) -> str:
    """'Wed 2026-12-23 14:00' in ``tz``."""
    local = as_utc(value).astimezone(zone(tz))
    return local.strftime("%a %Y-%m-%d %H:%M")


def fmt_day(day: date) -> str:
    """'Wed 2026-12-23'."""
    return day.strftime("%a %Y-%m-%d")


def hhmm(value: time) -> str:
    return value.strftime("%H:%M")


# --- date resolution -----------------------------------------------------------------------------

WEEKDAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_WEEKDAY_ALIASES: dict[str, int] = {}
for _index, _name in enumerate(WEEKDAY_NAMES):
    _WEEKDAY_ALIASES[_name] = _index
    _WEEKDAY_ALIASES[_name[:3]] = _index
for _alias, _index in (("tues", 1), ("tue", 1), ("weds", 2), ("thur", 3), ("thurs", 3)):
    _WEEKDAY_ALIASES[_alias] = _index

_MONTHS: dict[str, int] = {}
for _index, _name in enumerate(calendar.month_name):
    if _name:
        _MONTHS[_name.lower()] = _index
        _MONTHS[_name[:3].lower()] = _index
_MONTHS["sept"] = 9

_NUMBER_WORDS = {
    "a": 1,
    "an": 1,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "fourteen": 14,
    "twenty": 20,
    "thirty": 30,
}

# Parts of the day (local, [start, end)); "night" ends at midnight.
PARTS_OF_DAY: dict[str, tuple[time, time | None]] = {
    "morning": (time(8, 0), time(12, 0)),
    "afternoon": (time(12, 0), time(17, 0)),
    "evening": (time(17, 0), time(21, 0)),
    "night": (time(21, 0), None),
}

MAX_EXPRESSION_CHARS = 80
# An assumed year that puts a date more than this many days out makes it ambiguous.
YEAR_FAR_DAYS = 300
MAX_OFFSET_DAYS = 366 * 2

DateOrderValue = Literal["dmy", "mdy"]
ResolutionStatus = Literal["resolved", "ambiguous", "unresolved"]


@dataclass(frozen=True, slots=True)
class DateCandidate:
    date: date
    reading: str  # e.g. "coming", "following_week", "dmy", "mdy", "today"


@dataclass(frozen=True, slots=True)
class ResolvedDate:
    """The outcome of resolving one phrase. ``date`` is set only when ``status`` is
    ``resolved``; ambiguous phrases list every reading in ``candidates``."""

    text: str
    status: ResolutionStatus
    date: date | None
    candidates: tuple[DateCandidate, ...]
    timezone: str
    start_time: time | None = None
    end_time: time | None = None
    time_candidates: tuple[time, ...] = ()
    part_of_day: str | None = None
    flags: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        part: dict[str, str] | None = None
        if self.part_of_day is not None:
            start, end = PARTS_OF_DAY[self.part_of_day]
            part = {
                "name": self.part_of_day,
                "start": hhmm(start),
                "end": hhmm(end) if end is not None else "24:00",
            }
        return {
            "text": self.text,
            "status": self.status,
            "date": self.date.isoformat() if self.date else None,
            "weekday": self.date.strftime("%A") if self.date else None,
            "candidates": [
                {"date": c.date.isoformat(), "weekday": c.date.strftime("%A"), "reading": c.reading}
                for c in self.candidates
            ],
            "start_time": hhmm(self.start_time) if self.start_time else None,
            "end_time": hhmm(self.end_time) if self.end_time else None,
            "time_candidates": [hhmm(t) for t in self.time_candidates],
            "part_of_day": part,
            "timezone": self.timezone,
            "flags": list(self.flags),
        }


@dataclass(slots=True)
class _DateParse:
    candidates: list[DateCandidate]
    flags: set[str] = field(default_factory=set)


class _Unrecognized(Exception):
    pass


_ORDINAL = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)\b")
_SPACES = re.compile(r"\s+")
_MERIDIEM = r"(a\.?m\.?|p\.?m\.?)"
_TIME_RANGE = re.compile(
    rf"(?:\bfrom\s+)?\b(\d{{1,2}})(?::(\d{{2}}))?\s*{_MERIDIEM}?\s*(?:-|\u2013|\bto\b|\buntil\b|\btill\b)"
    rf"\s*(\d{{1,2}})(?::(\d{{2}}))?\s*{_MERIDIEM}?(?![\w/.-])"
)
_TIME_COLON = re.compile(rf"(?:\bat\s+)?\b(\d{{1,2}}):(\d{{2}})\s*{_MERIDIEM}?(?![\w/.-])")
_TIME_MERIDIEM = re.compile(rf"(?:\bat\s+)?\b(\d{{1,2}})\s*{_MERIDIEM}(?![\w])")
_TIME_AT_BARE = re.compile(r"\bat\s+(\d{1,2})(?![\w/.:-])")
# "H.MM" (dot separator): a time after "at", next to am/pm or beside a date word; a bare
# "a.b" with no year may be a date or a time (flag ``dot_time_or_date``).
_TIME_DOT = re.compile(
    rf"(?<![\d./-])(\bat\s+)?\b(\d{{1,2}})\.(\d{{2}})(?:\s*{_MERIDIEM})?(?![\w/-]|\.\d)"
)
_NOON = re.compile(r"\b(?:at\s+)?(noon|midday|midnight)\b")
_FILLER = re.compile(r"\b(?:on|at|by|the|of|due|in the|this coming)\b")


def _norm(text: str) -> str:
    value = text.strip().lower().replace(",", " ")
    value = _ORDINAL.sub(r"\1", value)
    return _SPACES.sub(" ", value).strip(" .")


def _meridiem(raw: str | None) -> str | None:
    if raw is None:
        return None
    return "am" if raw.startswith("a") else "pm"


def _apply_meridiem(hour: int, meridiem: str | None) -> int:
    if meridiem == "am":
        return 0 if hour == 12 else hour
    if meridiem == "pm":
        return hour if hour == 12 else hour + 12
    return hour


def _make_time(hour: int, minute: int) -> time:
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise _Unrecognized
    return time(hour, minute)


@dataclass(slots=True)
class _TimeParse:
    start: time | None = None
    end: time | None = None
    candidates: tuple[time, ...] = ()
    flags: set[str] = field(default_factory=set)
    # "midnight" or "12am" (not "00:00"): with a date it may mean that day's start or end.
    midnight_word: bool = False
    # A bare "a.b" that may also be a date: the time reading(s); the text is left for dates.
    dot_times: tuple[time, ...] = ()


def _bare_hour(hour: int, minute: int, raw_hour: str, parse: _TimeParse) -> time | None:
    """A time without am/pm. 13-23 or a leading zero is a 24-hour time; 12 is noon; 0 is
    midnight; 1-11 is ambiguous (both readings are returned as candidates)."""
    if hour >= 13 or hour == 0 or raw_hour.startswith("0") or hour == 12:
        return _make_time(hour, minute)
    parse.candidates = (_make_time(hour, minute), _make_time(hour + 12, minute))
    parse.flags.add("time_am_pm_ambiguous")
    return None


def _extract_time(text: str) -> tuple[str, _TimeParse]:
    parse = _TimeParse()
    match = _TIME_RANGE.search(text)
    if match and (match.group(2) or match.group(3) or match.group(5) or match.group(6)):
        h1, m1, mer1, h2, m2, mer2 = match.groups()
        first_mer, second_mer = _meridiem(mer1), _meridiem(mer2)
        minute1, minute2 = int(m1 or 0), int(m2 or 0)
        hour2 = int(h2)
        if second_mer is None and first_mer is None:
            end = _bare_hour(hour2, minute2, h2, parse)
            if end is None:
                parse.candidates = ()
                parse.flags.add("time_am_pm_ambiguous")
                return (text[: match.start()] + " " + text[match.end() :]).strip(), parse
            hour1 = int(h1)
            start = _make_time(hour1, minute1)
        else:
            end = _make_time(_apply_meridiem(hour2, second_mer), minute2)
            hour1 = int(h1)
            if first_mer is None:
                start = _make_time(_apply_meridiem(hour1, second_mer), minute1)
                if start >= end and second_mer == "pm":
                    start = _make_time(_apply_meridiem(hour1, "am"), minute1)
            else:
                start = _make_time(_apply_meridiem(hour1, first_mer), minute1)
        if end <= start:
            parse.flags.add("end_before_start")
        parse.start, parse.end = start, end
        return (text[: match.start()] + " " + text[match.end() :]).strip(), parse
    dotted = _dot_time(text, parse)
    if dotted is not None:
        return dotted, parse
    for pattern in (_TIME_COLON, _TIME_MERIDIEM):
        match = pattern.search(text)
        if match is None:
            continue
        groups = match.groups()
        hour = int(groups[0])
        minute = int(groups[1]) if pattern is _TIME_COLON else 0
        meridiem = _meridiem(groups[2] if pattern is _TIME_COLON else groups[1])
        if meridiem is not None:
            if not 1 <= hour <= 12:
                raise _Unrecognized
            parse.start = _make_time(_apply_meridiem(hour, meridiem), minute)
            parse.midnight_word = parse.start == time(0)
        else:
            parse.start = _bare_hour(hour, minute, groups[0], parse)
        return (text[: match.start()] + " " + text[match.end() :]).strip(), parse
    match = _NOON.search(text)
    if match:
        parse.start = time(12, 0) if match.group(1) in ("noon", "midday") else time(0, 0)
        parse.midnight_word = match.group(1) == "midnight"
        return (text[: match.start()] + " " + text[match.end() :]).strip(), parse
    match = _TIME_AT_BARE.search(text)
    if match:
        parse.start = _bare_hour(int(match.group(1)), 0, match.group(1), parse)
        return (text[: match.start()] + " " + text[match.end() :]).strip(), parse
    return text, parse


def _could_be_date(a: int, b: int) -> bool:
    """Whether "a.b" reads as a valid day and month in either order (leap year allowed)."""
    for month, day in ((b, a), (a, b)):
        try:
            date(2028, month, day)
        except ValueError:
            continue
        return True
    return False


def _dot_time(text: str, parse: _TimeParse) -> str | None:
    """Handle "H.MM". Returns the rest of the text when it is taken as a time, ``None`` when
    there is no dotted time (or it is left as a possible date: ``parse.dot_times`` is set)."""
    match = _TIME_DOT.search(text)
    if match is None:
        return None
    at, raw_hour, raw_minute, raw_meridiem = match.groups()
    hour, minute = int(raw_hour), int(raw_minute)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    rest = (text[: match.start()] + " " + text[match.end() :]).strip()
    meridiem = _meridiem(raw_meridiem)
    if meridiem is not None:
        if not 1 <= hour <= 12:
            raise _Unrecognized
        parse.start = _make_time(_apply_meridiem(hour, meridiem), minute)
        parse.midnight_word = parse.start == time(0)
        return rest
    beside_date = bool(_strip_filler(rest))
    if at or beside_date or not _could_be_date(hour, minute):
        parse.start = _bare_hour(hour, minute, raw_hour, parse)
        return rest
    # A bare "a.b": a date or a time. Keep the text for the date parser and remember both.
    probe = _TimeParse()
    single = _bare_hour(hour, minute, raw_hour, probe)
    parse.dot_times = (single,) if single is not None else probe.candidates
    parse.flags.add("dot_time_or_date")
    return None


def _extract_part_of_day(text: str) -> tuple[str, str | None, bool]:
    """(rest, part, is_tonight)."""
    if re.search(r"\btonight\b", text):
        return re.sub(r"\btonight\b", " ", text).strip(), "night", True
    for part in PARTS_OF_DAY:
        pattern = rf"\b(?:in the |this )?{part}\b"
        if re.search(pattern, text):
            return re.sub(pattern, " ", text).strip(), part, False
    return text, None, False


def _number(token: str) -> int:
    if token.isdigit():
        return int(token)
    if token in _NUMBER_WORDS:
        return _NUMBER_WORDS[token]
    raise _Unrecognized


def _weekday(token: str) -> int | None:
    return _WEEKDAY_ALIASES.get(token.strip("."))


def _single(day: date, reading: str = "only") -> _DateParse:
    return _DateParse([DateCandidate(day, reading)])


def _next_occurrence(today: date, month: int, day: int) -> date | None:
    """The next ``month``/``day`` on or after today (this year or next)."""
    for year in (today.year, today.year + 1, today.year + 2):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if candidate >= today:
            return candidate
    return None


def _ymd(year: int | None, month: int, day: int, today: date, flags: set[str]) -> date | None:
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    if year is None:
        found = _next_occurrence(today, month, day)
        if found is not None:
            flags.add("year_assumed")
            # The assumed year puts the date far out (e.g. yesterday's date -> next year, or
            # Feb 29 skipping to the next leap year): never resolve that silently.
            if (found - today).days > YEAR_FAR_DAYS or found.year - today.year >= 2:
                flags.add("year_far")
        return found
    if year < 100:
        year += 2000
    try:
        return date(year, month, day)
    except ValueError:
        return None


_NUMERIC = re.compile(r"^(\d{1,4})[/.-](\d{1,2})(?:[/.-](\d{2,4}))?$")
_DAY_MONTH = re.compile(r"^(\d{1,2}) ([a-z]+)\.?(?: (\d{4}))?$")
_MONTH_DAY = re.compile(r"^([a-z]+)\.? (\d{1,2})(?: (\d{4}))?$")
_REL_IN = re.compile(r"^(?:in )?(\w+) (day|days|week|weeks)(?: from (?:now|today))?$")
_REL_AFTER = re.compile(r"^after (\w+) (day|days|week|weeks)$")
_OFFSET = re.compile(r"^(?:(\w+) )?(day|days|week|weeks) (before|after|prior to) (.+)$")


def _numeric(
    match: re.Match[str], today: date, order: DateOrderValue | None, flags: set[str]
) -> _DateParse:
    first, second, third = match.groups()
    if len(first) == 4:  # ISO-like YYYY-MM-DD
        if third is None:
            raise _Unrecognized
        found = _ymd(int(first), int(second), int(third), today, flags)
        if found is None:
            flags.add("invalid_date")
            return _DateParse([], flags)
        return _DateParse([DateCandidate(found, "iso")], flags)
    a, b = int(first), int(second)
    year = int(third) if third else None
    readings: list[tuple[str, int, int]] = []
    if order == "dmy":
        readings = [("dmy", b, a)]
    elif order == "mdy":
        readings = [("mdy", a, b)]
    elif a > 12 and b <= 12:
        readings = [("dmy", b, a)]
    elif b > 12 and a <= 12:
        readings = [("mdy", a, b)]
    elif a == b:
        readings = [("dmy", b, a)]
    else:
        readings = [("dmy", b, a), ("mdy", a, b)]
    candidates: list[DateCandidate] = []
    for reading, month, day in readings:
        found = _ymd(year, month, day, today, flags)
        if found is not None:
            candidates.append(DateCandidate(found, reading))
    if not candidates:
        flags.add("invalid_date")
    elif len(candidates) > 1:
        flags.add("date_order_ambiguous")
    return _DateParse(candidates, flags)


def _weekday_phrase(text: str, today: date, flags: set[str]) -> _DateParse | None:
    words = text.split()
    t = today.weekday()
    if len(words) == 3 and words[1:] == ["after", "next"]:
        w = _weekday(words[0])
        if w is None:
            return None
        coming = (w - t) % 7 or 7
        return _single(today + timedelta(days=coming + 7), "after_next")
    if len(words) == 1:
        w = _weekday(words[0])
        if w is None:
            return None
        days = (w - t) % 7
        if days == 0:
            flags.add("weekday_is_today")
            return _DateParse(
                [DateCandidate(today, "today"), DateCandidate(today + timedelta(7), "next_week")]
            )
        return _single(today + timedelta(days=days), "coming")
    if len(words) == 2:
        modifier, w = words[0], _weekday(words[1])
        if w is None:
            return None
        if modifier in ("this", "coming", "upcoming"):
            days = (w - t) % 7
            if days == 0 and modifier != "this":
                days = 7
            return _single(today + timedelta(days=days), "coming")
        if modifier == "next":
            soonest = today + timedelta(days=(w - t) % 7 or 7)
            following = today + timedelta(days=(7 - t) + w)
            if soonest == following:
                return _single(soonest, "next")
            flags.add("next_weekday_ambiguous")
            return _DateParse(
                [DateCandidate(soonest, "coming"), DateCandidate(following, "following_week")]
            )
        if modifier in ("last", "previous"):
            return _single(today - timedelta(days=(t - w) % 7 or 7), "last")
    return None


def _parse_date(
    text: str, today: date, order: DateOrderValue | None, flags: set[str], depth: int = 0
) -> _DateParse:
    text = text.strip()
    if text in ("", "today", "now"):
        return _single(today, "today")
    if text in ("tomorrow", "tmrw", "tmr", "tomorow"):
        return _single(today + timedelta(days=1), "tomorrow")
    if text in ("day after tomorrow", "the day after tomorrow", "overmorrow"):
        return _single(today + timedelta(days=2), "day_after_tomorrow")
    if text == "yesterday":
        return _single(today - timedelta(days=1), "yesterday")
    for pattern in (_REL_IN, _REL_AFTER):
        match = pattern.match(text)
        if match:
            amount = _number(match.group(1))
            days = amount * (7 if match.group(2).startswith("week") else 1)
            if days > MAX_OFFSET_DAYS:
                raise _Unrecognized
            return _single(today + timedelta(days=days), "relative")
    match = _OFFSET.match(text)
    if match and depth < 2:
        amount = _number(match.group(1)) if match.group(1) else 1
        days = amount * (7 if match.group(2).startswith("week") else 1)
        if days > MAX_OFFSET_DAYS:
            raise _Unrecognized
        sign = 1 if match.group(3) == "after" else -1
        anchor = _parse_date(_strip_filler(match.group(4)), today, order, flags, depth + 1)
        flags.add("relative_to_anchor")
        return _DateParse(
            [
                DateCandidate(c.date + timedelta(days=sign * days), c.reading)
                for c in anchor.candidates
            ]
        )
    weekday = _weekday_phrase(text, today, flags)
    if weekday is not None:
        return weekday
    # An absolute date, optionally led by a weekday name ("friday 25 dec").
    words = text.split(" ", 1)
    stated_weekday = _weekday(words[0]) if len(words) == 2 else None
    body = words[1] if stated_weekday is not None else text
    parsed = _absolute(body, today, order, flags)
    if stated_weekday is not None and parsed.candidates:
        matching = [c for c in parsed.candidates if c.date.weekday() == stated_weekday]
        if not matching:
            flags.add("weekday_mismatch")
        elif len(matching) < len(parsed.candidates):
            flags.discard("date_order_ambiguous")
            flags.add("order_from_weekday")
            parsed = _DateParse(matching)
    return parsed


def _absolute(text: str, today: date, order: DateOrderValue | None, flags: set[str]) -> _DateParse:
    match = _NUMERIC.match(text)
    if match:
        return _numeric(match, today, order, flags)
    for pattern, day_group, month_group in ((_DAY_MONTH, 1, 2), (_MONTH_DAY, 2, 1)):
        match = pattern.match(text)
        if match and match.group(month_group) in _MONTHS:
            month = _MONTHS[match.group(month_group)]
            year = int(match.group(3)) if match.group(3) else None
            found = _ymd(year, month, int(match.group(day_group)), today, flags)
            if found is None:
                flags.add("invalid_date")
                return _DateParse([])
            return _single(found, "text")
    raise _Unrecognized


def _strip_filler(text: str) -> str:
    return _SPACES.sub(" ", _FILLER.sub(" ", text)).strip()


def resolve_expression(
    text: str,
    *,
    now: datetime,
    tz: str | ZoneInfo,
    date_order: DateOrderValue | str | None = None,
) -> ResolvedDate:
    """Resolve one phrase against ``now`` in ``tz``. Never raises for odd input: an
    unrecognized phrase comes back ``unresolved`` with the flag ``unrecognized``."""
    tzinfo = zone(tz)
    tz_name = str(tzinfo.key)
    order: DateOrderValue | None = None
    if date_order == "dmy":
        order = "dmy"
    elif date_order == "mdy":
        order = "mdy"
    today = local_today(now, tzinfo)
    original = text[:MAX_EXPRESSION_CHARS]
    flags: set[str] = set()
    try:
        rest = _norm(original)
        rest, time_parse = _extract_time(rest)
        flags |= time_parse.flags
        rest, part, tonight = _extract_part_of_day(rest)
        rest = _strip_filler(rest)
        if not rest and time_parse.start is None and not time_parse.candidates and part is None:
            raise _Unrecognized
        date_assumed = not rest and (time_parse.start is not None or bool(time_parse.candidates))
        if date_assumed and not tonight:
            flags.add("date_assumed_today")
        parsed = _parse_date(rest, today, order, flags)
    except _Unrecognized:
        return ResolvedDate(
            text=original,
            status="unresolved",
            date=None,
            candidates=(),
            timezone=tz_name,
            flags=("unrecognized",),
        )
    flags |= parsed.flags
    # Unique candidates, in order.
    seen: set[date] = set()
    candidates: list[DateCandidate] = []
    for candidate in parsed.candidates:
        if candidate.date not in seen:
            seen.add(candidate.date)
            candidates.append(candidate)
    start_time, time_candidates = time_parse.start, time_parse.candidates
    if time_parse.dot_times:
        if candidates:
            # "12.30": a date (as parsed) or a time today; list both, resolve neither.
            if today not in seen:
                candidates.append(DateCandidate(today, "dot_time_today"))
            time_candidates = time_parse.dot_times
        else:  # no valid date reading: it is a time today
            flags -= {"invalid_date", "dot_time_or_date"}
            flags.add("date_assumed_today")
            candidates = [DateCandidate(today, "today")]
            if len(time_parse.dot_times) == 1:
                start_time = time_parse.dot_times[0]
            else:
                time_candidates = time_parse.dot_times
                flags.add("time_am_pm_ambiguous")
    if start_time == time(0) and time_parse.end is None:
        if date_assumed or (tonight and not rest):
            # "midnight" / "00:00" with no date: the next midnight, never today's 00:00.
            flags.discard("date_assumed_today")
            flags.add("date_assumed_next_midnight")
            candidates = [DateCandidate(today + timedelta(days=1), "next_midnight")]
        elif time_parse.midnight_word and candidates:
            # "friday midnight" / "friday 12am": the start or the end of that day.
            flags.add("midnight_start_or_end")
            both: list[DateCandidate] = []
            for c in candidates:
                for day, reading in (
                    (c.date, "start_of_day"),
                    (c.date + timedelta(1), "end_of_day"),
                ):
                    if all(b.date != day for b in both):
                        both.append(DateCandidate(day, reading))
            candidates = both
    if any(c.date < today for c in candidates):
        flags.add("past_date")
    if start_time is not None and any(c.date == today for c in candidates):
        if local_datetime(today, start_time, tzinfo) < as_utc(now):
            flags.add("time_past")
    if not candidates:
        status: ResolutionStatus = "unresolved"
    elif (
        len(candidates) > 1
        or time_candidates
        or flags & {"weekday_mismatch", "end_before_start", "year_far", "dot_time_or_date"}
    ):
        status = "ambiguous"
    else:
        status = "resolved"
    return ResolvedDate(
        text=original,
        status=status,
        date=candidates[0].date if status == "resolved" else None,
        candidates=tuple(candidates),
        timezone=tz_name,
        start_time=start_time,
        end_time=time_parse.end,
        time_candidates=time_candidates,
        part_of_day=part,
        flags=tuple(sorted(flags)),
    )


# --- RRULE subset --------------------------------------------------------------------------------

RRULE_DAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
Freq = Literal["DAILY", "WEEKLY", "MONTHLY"]
ALL_FREQS: tuple[Freq, ...] = ("DAILY", "WEEKLY", "MONTHLY")
MAX_OCCURRENCES = 1000
MAX_RRULE_CHARS = 200
MAX_RRULE_INTERVAL = 366


class RRuleError(ValueError):
    """The rule is outside the supported subset (or outside a feature's allow-list)."""


@dataclass(frozen=True, slots=True)
class RRule:
    """Supported: FREQ=DAILY|WEEKLY|MONTHLY; INTERVAL; BYDAY (weekday codes only, no numeric
    prefix); BYMONTHDAY 1..31 (MONTHLY); COUNT 1..1000 or UNTIL, not both; BYHOUR/BYMINUTE
    (one value each, only where a feature allows it: the intended local wall time).

    UNTIL semantics: a date-only ``UNTIL=YYYYMMDD`` is ``until`` -- the end of that LOCAL day,
    inclusive (an occurrence whose local date is <= ``until`` counts). ``UNTIL=...T...Z`` is
    ``until_at`` -- a UTC instant (an occurrence at or before it counts)."""

    freq: Freq
    interval: int = 1
    byday: tuple[int, ...] = ()
    bymonthday: tuple[int, ...] = ()
    count: int | None = None
    until: date | None = None  # local date, inclusive
    until_at: datetime | None = None  # aware UTC instant, inclusive
    byhour: int | None = None
    byminute: int | None = None

    @property
    def wall_time(self) -> time | None:
        """The stored local wall time (BYHOUR/BYMINUTE), if any."""
        if self.byhour is None:
            return None
        return time(self.byhour, self.byminute or 0)

    def allows(self, moment: datetime, tz: str | ZoneInfo) -> bool:
        """True when ``moment`` (aware) is not past UNTIL (either form)."""
        if self.until is not None and as_utc(moment).astimezone(zone(tz)).date() > self.until:
            return False
        return self.until_at is None or as_utc(moment) <= self.until_at

    def to_string(self) -> str:
        parts = [f"FREQ={self.freq}"]
        if self.interval != 1:
            parts.append(f"INTERVAL={self.interval}")
        if self.byday:
            parts.append("BYDAY=" + ",".join(RRULE_DAYS[d] for d in self.byday))
        if self.bymonthday:
            parts.append("BYMONTHDAY=" + ",".join(str(d) for d in self.bymonthday))
        if self.byhour is not None:
            parts.append(f"BYHOUR={self.byhour}")
        if self.byminute is not None:
            parts.append(f"BYMINUTE={self.byminute}")
        if self.count is not None:
            parts.append(f"COUNT={self.count}")
        if self.until is not None:
            parts.append("UNTIL=" + self.until.strftime("%Y%m%d"))
        if self.until_at is not None:
            parts.append("UNTIL=" + self.until_at.strftime("%Y%m%dT%H%M%SZ"))
        return ";".join(parts)


def _int_in(raw: str, low: int, high: int, key: str) -> int:
    if not raw.isdigit() or not low <= int(raw) <= high:
        raise RRuleError(f"{key} must be a whole number from {low} to {high}.")
    return int(raw)


def _join_or(items: tuple[str, ...]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " or " + items[-1]


def parse_rrule(
    rule: str,
    *,
    freqs: tuple[Freq, ...] = ALL_FREQS,
    max_interval: int = MAX_RRULE_INTERVAL,
    allow_count: bool = True,
    byday_freqs: tuple[Freq, ...] = ("DAILY", "WEEKLY"),
    byday_needs_interval_1: bool = False,
    allow_wall_time: bool = False,
) -> RRule:
    """Parse the supported RRULE subset; the one parser behind tasks, reminders and
    scheduling. Each feature narrows it with an allow-list:

    - ``freqs``: allowed FREQ values;
    - ``max_interval``: the largest INTERVAL;
    - ``allow_count``: whether COUNT is accepted;
    - ``byday_freqs``: the FREQ values BYDAY may be combined with;
    - ``byday_needs_interval_1``: BYDAY only with INTERVAL=1;
    - ``allow_wall_time``: whether BYHOUR/BYMINUTE (one value each) are accepted.

    ``RRuleError`` (a ``ValueError``) with a user-facing message otherwise."""
    raw = rule.strip()
    if raw.upper().startswith("RRULE:"):
        raw = raw[6:].strip()
    if not raw or len(raw) > MAX_RRULE_CHARS:
        raise RRuleError("The repeat rule is empty or too long.")
    values: dict[str, str] = {}
    for part in raw.split(";"):
        if not part.strip():
            continue
        key, sep, value = part.partition("=")
        key = key.strip().upper()
        if not sep or not key or not value.strip():
            raise RRuleError(f"Malformed repeat rule part {part.strip()[:20]!r}.")
        if key in values:
            raise RRuleError(f"{key} is given twice in the repeat rule.")
        values[key] = value.strip().upper()
    allowed = ["FREQ", "INTERVAL", "BYDAY", "UNTIL"]
    if "MONTHLY" in freqs:
        allowed.append("BYMONTHDAY")
    if allow_count:
        allowed.append("COUNT")
    if allow_wall_time:
        allowed += ["BYHOUR", "BYMINUTE"]
    unknown = set(values) - set(allowed)
    if unknown:
        raise RRuleError(
            f"Unsupported repeat rule part {', '.join(sorted(unknown))}: "
            f"use {_join_or(tuple(allowed))}."
        )
    freq = values.get("FREQ")
    if freq not in freqs:
        raise RRuleError(f"FREQ must be {_join_or(freqs)}.")
    interval = _int_in(values.get("INTERVAL", "1"), 1, max_interval, "INTERVAL")
    byday: tuple[int, ...] = ()
    if "BYDAY" in values:
        if freq not in byday_freqs:
            raise RRuleError(f"BYDAY is supported only with FREQ={_join_or(byday_freqs)}.")
        if byday_needs_interval_1 and interval != 1:
            raise RRuleError("BYDAY is supported only with INTERVAL=1.")
        try:
            byday = tuple(sorted({RRULE_DAYS.index(d.strip()) for d in values["BYDAY"].split(",")}))
        except ValueError:
            raise RRuleError("BYDAY takes MO, TU, WE, TH, FR, SA or SU.") from None
    bymonthday: tuple[int, ...] = ()
    if "BYMONTHDAY" in values:
        if freq != "MONTHLY":
            raise RRuleError("BYMONTHDAY is supported only with FREQ=MONTHLY.")
        bymonthday = tuple(
            sorted(
                {_int_in(d.strip(), 1, 31, "BYMONTHDAY") for d in values["BYMONTHDAY"].split(",")}
            )
        )
    byhour = _int_in(values["BYHOUR"], 0, 23, "BYHOUR") if "BYHOUR" in values else None
    byminute = _int_in(values["BYMINUTE"], 0, 59, "BYMINUTE") if "BYMINUTE" in values else None
    if byminute is not None and byhour is None:
        raise RRuleError("BYMINUTE needs BYHOUR.")
    count = _int_in(values["COUNT"], 1, MAX_OCCURRENCES, "COUNT") if "COUNT" in values else None
    until: date | None = None
    until_at: datetime | None = None
    if "UNTIL" in values:
        if count is not None:
            raise RRuleError("Use either UNTIL or COUNT, not both.")
        text = values["UNTIL"]
        try:
            if re.fullmatch(r"\d{8}", text):
                until = datetime.strptime(text, "%Y%m%d").date()
            elif re.fullmatch(r"\d{8}T\d{6}Z", text):
                until_at = datetime.strptime(text, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
            else:
                raise ValueError
        except ValueError:
            raise RRuleError(
                "UNTIL must be a date like 20270131 or a UTC time like 20270131T180000Z."
            ) from None
    return RRule(
        freq=freq,
        interval=interval,
        byday=byday,
        bymonthday=bymonthday,
        count=count,
        until=until,
        until_at=until_at,
        byhour=byhour,
        byminute=byminute,
    )


def _add_months(year: int, month: int, months: int) -> tuple[int, int]:
    index = year * 12 + (month - 1) + months
    return index // 12, index % 12 + 1


def occurrences(
    rule: str | RRule, start_local: datetime, until: datetime, tz: str | ZoneInfo
) -> list[datetime]:
    """Occurrences of ``rule`` with DTSTART ``start_local`` (naive = local wall time in
    ``tz``), up to and including ``until`` (aware) and the rule's own UNTIL, as aware
    datetimes in ``tz``. Every occurrence is computed from the intended local wall time (the
    rule's BYHOUR/BYMINUTE, else DTSTART's), so a DST change never shifts it. COUNT counts
    from DTSTART. At most MAX_OCCURRENCES results."""
    parsed = parse_rrule(rule) if isinstance(rule, str) else rule
    tzinfo = zone(tz)
    start = (
        start_local.astimezone(tzinfo)
        if start_local.tzinfo is not None
        else local_datetime(start_local.date(), start_local.time(), tzinfo)
    )
    wall = parsed.wall_time or (
        start_local.time().replace(tzinfo=None)
        if start_local.tzinfo is None
        else start.time().replace(tzinfo=None)
    )
    limit = as_utc(until)
    if parsed.until_at is not None:
        limit = min(limit, parsed.until_at)
    if parsed.until is not None:
        limit = min(limit, as_utc(local_day_bounds(parsed.until, tzinfo)[1]) - timedelta(seconds=1))
    result: list[datetime] = []
    emitted = 0

    def emit(day: date) -> bool:
        """False once the series is over."""
        nonlocal emitted
        if day < start.date():
            return True
        moment = local_datetime(day, wall, tzinfo)
        if as_utc(moment) > limit or not parsed.allows(moment, tzinfo):
            return False
        if parsed.count is not None and emitted >= parsed.count:
            return False
        emitted += 1
        result.append(moment)
        return len(result) < MAX_OCCURRENCES

    first = start.date()
    for period in range(100_000):
        if parsed.freq == "DAILY":
            day = first + timedelta(days=period * parsed.interval)
            if parsed.byday and day.weekday() not in parsed.byday:
                if local_datetime(day, wall, tzinfo).astimezone(UTC) > limit:
                    break
                continue
            if not emit(day):
                break
        elif parsed.freq == "WEEKLY":
            week_start = (
                first - timedelta(days=first.weekday()) + timedelta(weeks=period * parsed.interval)
            )
            if local_datetime(week_start, time(0), tzinfo).astimezone(UTC) > limit:
                break
            days = parsed.byday or (first.weekday(),)
            if not all(emit(week_start + timedelta(days=d)) for d in days):
                break
        else:
            year, month = _add_months(first.year, first.month, period * parsed.interval)
            if local_datetime(date(year, month, 1), time(0), tzinfo).astimezone(UTC) > limit:
                break
            stop = False
            for monthday in parsed.bymonthday or (first.day,):
                if monthday > calendar.monthrange(year, month)[1]:
                    continue
                if not emit(date(year, month, monthday)):
                    stop = True
                    break
            if stop:
                break
    return result

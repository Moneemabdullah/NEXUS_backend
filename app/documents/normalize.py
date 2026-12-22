"""Deterministic normalization of extracted items: dates re-parsed from the printed text,
day/month order from document evidence, course codes, requirement flags and dedupe keys.

Pure functions, no I/O. The model's own date reading (``date_iso``) is only used when the
printed text is missing; the printed ``date_text`` always wins.

Flags (stored on ``document_import_items.flags``):

* ``date_order_ambiguous`` — a numeric date reads differently as DMY and MDY; ``candidates``
  holds both readings. Resolved by ``set_import_date_order`` or an explicit date.
* ``date_unreadable`` — a printed date that could not be parsed.
* ``weekday_mismatch`` — the printed weekday does not match the date.
* ``date_missing`` / ``weekday_missing`` / ``time_missing`` — a required field is missing
  (exams, events and shifts need a start time unless the user says "date only").
* ``past_date`` — the date is before today.
* ``low_confidence`` — the model reported confidence below 0.6.
* ``unreadable`` — neither a title, a course code nor a course name was read.
* ``year_missing`` — the year was not printed and was inferred (the only non-blocking flag).
"""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, time, timedelta
from typing import Any

from app.documents.schema import ExtractedItem, parse_time
from app.domain.dedupe import dedupe_identity, schedule_dedupe_key
from app.models.enums import DateOrder, ImportItemStatus, ImportItemType

LOW_CONFIDENCE = 0.6
# A date without a year is placed in the current year unless that is more than this far in
# the past, in which case it is next year's.
YEAR_INFERENCE_LOOKBACK = timedelta(days=60)

DATE_ORDER_AMBIGUOUS = "date_order_ambiguous"
DATE_UNREADABLE = "date_unreadable"
WEEKDAY_MISMATCH = "weekday_mismatch"
DATE_MISSING = "date_missing"
WEEKDAY_MISSING = "weekday_missing"
TIME_MISSING = "time_missing"
PAST_DATE = "past_date"
LOW_CONFIDENCE_FLAG = "low_confidence"
UNREADABLE = "unreadable"
YEAR_MISSING = "year_missing"

NON_BLOCKING_FLAGS = frozenset({YEAR_MISSING})
# Flags that come from reading the printed date; kept until the date is changed.
DATE_FLAGS = frozenset({DATE_ORDER_AMBIGUOUS, DATE_UNREADABLE, WEEKDAY_MISMATCH, YEAR_MISSING})
# Flags recomputed from the item's fields every time.
REQUIREMENT_FLAGS = frozenset({DATE_MISSING, WEEKDAY_MISSING, TIME_MISSING, PAST_DATE, UNREADABLE})

# Types that are a point in time and need a start time unless marked date-only.
TIMED_TYPES = frozenset({ImportItemType.EXAM, ImportItemType.EVENT, ImportItemType.WORK_SHIFT})

_COURSE_CODE = re.compile(r"^([A-Z]{2,5})[ -]?(\d{3,4}[A-Z]?)$")
_COURSE_CODE_SEARCH = re.compile(r"\b([A-Z]{2,5})[ -]?(\d{3,4}[A-Z]?)\b")
_NUMERIC_DATE = re.compile(r"\b(\d{1,4})\s*[./-]\s*(\d{1,2})(?:\s*[./-]\s*(\d{2,4}))?\b")
_ORDINAL = r"(\d{1,2})(?:st|nd|rd|th)?"
_MONTHS = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}
_MONTH_RE = "|".join(sorted(_MONTHS, key=len, reverse=True))
_DAY_MONTH = re.compile(
    rf"\b{_ORDINAL}\s*(?:of\s+)?({_MONTH_RE})\.?(?:,?\s*'?(\d{{4}}|\d{{2}}))?\b", re.IGNORECASE
)
_MONTH_DAY = re.compile(
    rf"\b({_MONTH_RE})\.?\s+{_ORDINAL}(?:,?\s*'?(\d{{4}}|\d{{2}}))?\b", re.IGNORECASE
)
_WEEKDAYS = {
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
_WEEKDAY_RE = re.compile(
    r"\b(" + "|".join(sorted(_WEEKDAYS, key=len, reverse=True)) + r")\b\.?", re.IGNORECASE
)
_SPACES = re.compile(r"\s+")


# --- small parsers -------------------------------------------------------------------------


def normalize_course_code(raw: str | None) -> str | None:
    """``"cse-101"`` → ``"CSE 101"``; anything not matching the course-code shape → None."""
    if not raw:
        return None
    text = _SPACES.sub(" ", raw.strip().upper())
    match = _COURSE_CODE.match(text)
    return f"{match.group(1)} {match.group(2)}" if match else None


def find_course_code(*texts: str | None) -> str | None:
    """The first course-code-shaped token in ``texts`` (titles often carry the code)."""
    for text in texts:
        if text and (match := _COURSE_CODE_SEARCH.search(text.upper())):
            return f"{match.group(1)} {match.group(2)}"
    return None


def parse_weekday(text: str | None) -> int | None:
    """0 = Monday … 6 = Sunday, from an English weekday name or abbreviation."""
    if not text:
        return None
    match = _WEEKDAY_RE.search(text)
    return _WEEKDAYS[match.group(1).lower()] if match else None


@dataclass(frozen=True)
class DateReading:
    """How a printed date can be read. ``fixed`` is a single unambiguous (year?, month, day);
    otherwise ``dmy``/``mdy`` hold the valid readings of a numeric date."""

    fixed: tuple[int | None, int, int] | None = None
    dmy: tuple[int | None, int, int] | None = None
    mdy: tuple[int | None, int, int] | None = None

    @property
    def readable(self) -> bool:
        return self.fixed is not None or self.dmy is not None or self.mdy is not None

    @property
    def ambiguous(self) -> bool:
        return self.fixed is None and self.dmy is not None and self.mdy is not None

    @property
    def evidence(self) -> DateOrder:
        """The order this date proves on its own (a part above 12), else unknown."""
        if self.fixed is None and self.dmy is not None and self.mdy is None:
            return DateOrder.DMY
        if self.fixed is None and self.mdy is not None and self.dmy is None:
            return DateOrder.MDY
        return DateOrder.UNKNOWN


def _year(raw: str | None) -> int | None:
    if raw is None:
        return None
    value = int(raw)
    return value + 2000 if value < 100 else value


def _valid(year: int | None, month: int, day: int) -> bool:
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return False
    try:
        date(year or 2000, month, day)  # 2000 is a leap year: 29 Feb is valid without a year
    except ValueError:
        return False
    return True


def read_date(text: str | None) -> DateReading:
    """Parse a printed date: ISO ``2027-01-12``, numeric ``12/01/2027`` (DMY or MDY), or a
    textual month (``12 Jan 2027``, ``January 12``)."""
    if not text:
        return DateReading()
    if match := _DAY_MONTH.search(text):
        day, month, year = int(match.group(1)), _MONTHS[match.group(2).lower()], match.group(3)
        if _valid(_year(year), month, day):
            return DateReading(fixed=(_year(year), month, day))
    if match := _MONTH_DAY.search(text):
        month, day, year = _MONTHS[match.group(1).lower()], int(match.group(2)), match.group(3)
        if _valid(_year(year), month, day):
            return DateReading(fixed=(_year(year), month, day))
    match = _NUMERIC_DATE.search(text)
    if match is None:
        return DateReading()
    first, second, third = match.group(1), int(match.group(2)), match.group(3)
    if len(first) == 4:  # ISO-like year first: YYYY-MM-DD
        if third is None:
            return DateReading()
        year, month, day = int(first), second, int(third)
        return DateReading(fixed=(year, month, day)) if _valid(year, month, day) else DateReading()
    if len(first) == 3:
        return DateReading()
    a, b, year_value = int(first), second, _year(third)
    if third is not None and len(third) == 3:
        return DateReading()
    dmy = (year_value, b, a) if _valid(year_value, b, a) else None
    mdy = (year_value, a, b) if _valid(year_value, a, b) else None
    if dmy is not None and mdy is not None and a == b:
        return DateReading(fixed=dmy)
    return DateReading(dmy=dmy, mdy=mdy)


def resolve_year(parts: tuple[int | None, int, int], today: date) -> tuple[date | None, bool]:
    """A concrete date for (year?, month, day) and whether the year was inferred."""
    year, month, day = parts
    if year is not None:
        try:
            return date(year, month, day), False
        except ValueError:
            return None, False
    for candidate_year in (today.year, today.year + 1):
        try:
            candidate = date(candidate_year, month, day)
        except ValueError:
            continue
        if candidate >= today - YEAR_INFERENCE_LOOKBACK:
            return candidate, True
    return None, True


def document_order(readings: Iterable[DateReading]) -> DateOrder:
    """The day/month order the document proves (a numeric part above 12), or unknown when
    there is no evidence or the evidence conflicts."""
    seen = {reading.evidence for reading in readings} - {DateOrder.UNKNOWN}
    return seen.pop() if len(seen) == 1 else DateOrder.UNKNOWN


@dataclass(frozen=True)
class DateResolution:
    date: date | None
    flags: frozenset[str]
    candidates: tuple[dict[str, Any], ...] = ()


def resolve_date(
    date_text: str | None,
    printed_weekday: int | None,
    order: DateOrder,
    today: date,
    *,
    fallback_iso: str | None = None,
) -> DateResolution:
    """The item's date from its printed text, with the date flags and candidate readings.

    Order of evidence for a DMY/MDY ambiguity: the printed weekday (when exactly one reading
    matches it), then ``order`` (the document's evidence or the user's choice); otherwise the
    item is flagged ``date_order_ambiguous`` with both readings as candidates.
    """
    reading = read_date(date_text)
    if not reading.readable and date_text is None and fallback_iso:
        reading = read_date(fallback_iso)
    if not reading.readable:
        return DateResolution(None, frozenset({DATE_UNREADABLE}) if date_text else frozenset())
    flags: set[str] = set()
    chosen: tuple[int | None, int, int] | None = reading.fixed
    if chosen is None and not reading.ambiguous:
        chosen = reading.dmy or reading.mdy
    if chosen is None:
        assert reading.dmy is not None and reading.mdy is not None
        dmy_date, dmy_inferred = resolve_year(reading.dmy, today)
        mdy_date, mdy_inferred = resolve_year(reading.mdy, today)
        matches = [
            parts
            for parts, resolved in ((reading.dmy, dmy_date), (reading.mdy, mdy_date))
            if printed_weekday is not None
            and resolved is not None
            and resolved.weekday() == printed_weekday
        ]
        if len(matches) == 1:
            chosen = matches[0]
        elif order == DateOrder.DMY:
            chosen = reading.dmy
        elif order == DateOrder.MDY:
            chosen = reading.mdy
        else:
            candidates = tuple(
                {"order": name, "date": resolved.isoformat()}
                for name, resolved in (("dmy", dmy_date), ("mdy", mdy_date))
                if resolved is not None
            )
            flags.add(DATE_ORDER_AMBIGUOUS)
            if dmy_inferred or mdy_inferred:
                flags.add(YEAR_MISSING)
            return DateResolution(None, frozenset(flags), candidates)
    resolved, inferred = resolve_year(chosen, today)
    if resolved is None:
        return DateResolution(None, frozenset({DATE_UNREADABLE}))
    if inferred:
        flags.add(YEAR_MISSING)
    if printed_weekday is not None and resolved.weekday() != printed_weekday:
        flags.add(WEEKDAY_MISMATCH)
    return DateResolution(resolved, frozenset(flags))


# --- items ---------------------------------------------------------------------------------


@dataclass
class NormalizedItem:
    """One item ready to be stored as a ``DocumentImportItem``."""

    position: int
    item_type: ImportItemType
    title: str | None
    course_code: str | None
    course_name: str | None
    date: date | None
    weekday: int | None
    start_time: time | None
    end_time: time | None
    all_day: bool
    location: str | None
    section: str | None
    date_text: str | None
    confidence: float
    flags: list[str] = field(default_factory=list)
    candidates: list[dict[str, Any]] = field(default_factory=list)
    status: ImportItemStatus = ImportItemStatus.NEEDS_CLARIFICATION
    dedupe_key: str | None = None


def requirement_flags(
    item_type: ImportItemType,
    *,
    has_label: bool,
    item_date: date | None,
    weekday: int | None,
    start_time: time | None,
    end_time: time | None,
    all_day: bool,
    date_flags: Iterable[str],
    today: date,
) -> set[str]:
    """Flags derived from the fields alone (recomputed after every edit)."""
    flags: set[str] = set()
    date_problem = bool({DATE_ORDER_AMBIGUOUS, DATE_UNREADABLE} & set(date_flags))
    if not has_label:
        flags.add(UNREADABLE)
    if item_type == ImportItemType.CLASS_SLOT:
        if weekday is None:
            flags.add(WEEKDAY_MISSING)
        if start_time is None or end_time is None or end_time <= start_time:
            flags.add(TIME_MISSING)
        return flags
    if item_date is None:
        if not date_problem:
            flags.add(DATE_MISSING)
    elif item_date < today:
        flags.add(PAST_DATE)
    if item_type in TIMED_TYPES and not all_day and start_time is None:
        flags.add(TIME_MISSING)
    return flags


def blocking(flags: Iterable[str]) -> bool:
    return any(flag not in NON_BLOCKING_FLAGS for flag in flags)


def status_for(flags: Iterable[str]) -> ImportItemStatus:
    return ImportItemStatus.NEEDS_CLARIFICATION if blocking(flags) else ImportItemStatus.READY


def dedupe_key(
    item_type: ImportItemType,
    *,
    course_code: str | None,
    title: str | None,
    course_name: str | None,
    item_date: date | None,
    weekday: int | None,
    start_time: time | None,
) -> str | None:
    """The shared schedule key (``app.domain.dedupe``): type | course code or casefolded
    title | date, the same key ``ScheduleItemService`` gives an item saved in chat.

    A class slot keys on its weekday and start time, so a course that meets twice on the
    same day (lecture + lab) yields two slots. The section is not part of the key. None
    until the item has an identity and a date or weekday."""
    identity = dedupe_identity(course_code, title, course_name)
    if identity is None:
        return None
    if item_type == ImportItemType.CLASS_SLOT:
        if weekday is None or start_time is None:
            return None
        return schedule_dedupe_key(item_type.value, identity, f"w{weekday}", start_time)
    if item_date is None:
        return None
    return schedule_dedupe_key(item_type.value, identity, item_date)


def finalize(item: NormalizedItem, date_flags: Iterable[str], today: date) -> NormalizedItem:
    """Recompute requirement flags, status and dedupe key from the item's fields."""
    kept = {flag for flag in date_flags if flag in DATE_FLAGS}
    if item.confidence < LOW_CONFIDENCE and LOW_CONFIDENCE_FLAG in item.flags:
        kept.add(LOW_CONFIDENCE_FLAG)
    kept |= requirement_flags(
        item.item_type,
        has_label=bool(item.title or item.course_code or item.course_name),
        item_date=item.date,
        weekday=item.weekday,
        start_time=item.start_time,
        end_time=item.end_time,
        all_day=item.all_day,
        date_flags=kept,
        today=today,
    )
    item.flags = sorted(kept)
    item.status = status_for(item.flags)
    item.dedupe_key = dedupe_key(
        item.item_type,
        course_code=item.course_code,
        title=item.title,
        course_name=item.course_name,
        item_date=item.date,
        weekday=item.weekday,
        start_time=item.start_time,
    )
    return item


def normalize_items(
    extracted: Sequence[ExtractedItem], *, date_order: DateOrder, today: date
) -> tuple[list[NormalizedItem], DateOrder]:
    """Normalize the model's items. Returns them (positions 1..n) and the day/month order
    used: ``date_order`` when the user chose one, else the document's own evidence."""
    readings = [read_date(item.date_text) for item in extracted]
    order = date_order if date_order != DateOrder.UNKNOWN else document_order(readings)
    items: list[NormalizedItem] = []
    for position, raw in enumerate(extracted, start=1):
        item_type = ImportItemType(raw.item_type)
        printed_weekday = parse_weekday(raw.weekday)
        if printed_weekday is None:
            printed_weekday = parse_weekday(raw.date_text)
        course_code = normalize_course_code(raw.course_code) or find_course_code(
            raw.course_code, raw.title, raw.course_name
        )
        start, end = parse_time(raw.start_time), parse_time(raw.end_time)
        if item_type == ImportItemType.CLASS_SLOT:
            resolution = DateResolution(None, frozenset())
            weekday = printed_weekday
        else:
            resolution = resolve_date(
                raw.date_text, printed_weekday, order, today, fallback_iso=raw.date_iso
            )
            weekday = resolution.date.weekday() if resolution.date else printed_weekday
        all_day = raw.all_day and item_type != ImportItemType.CLASS_SLOT
        item = NormalizedItem(
            position=position,
            item_type=item_type,
            title=raw.title,
            course_code=course_code,
            course_name=raw.course_name,
            date=resolution.date,
            weekday=weekday,
            start_time=None if all_day else start,
            end_time=None if all_day else end,
            all_day=all_day,
            location=raw.location,
            section=raw.section,
            date_text=raw.date_text,
            confidence=round(raw.confidence, 3),
            flags=[LOW_CONFIDENCE_FLAG] if raw.confidence < LOW_CONFIDENCE else [],
            candidates=list(resolution.candidates),
        )
        items.append(finalize(item, resolution.flags, today))
    return items, order

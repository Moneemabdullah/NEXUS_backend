"""Deadline intelligence: derives ``extracted_deadlines`` from synced records. (Workstream G)

Contract:
- VERIFIED (confidence 1.0, extractor "classroom_due_date"): every non-removed COURSEWORK
  record with due_at (due_has_time copied), unless submission_state is TURNED_IN/RETURNED
  (then an existing open deadline becomes... left as is but excluded from ``upcoming``).
- INFERRED (extractor "calendar_deadline_event"): non-cancelled CalendarEvents with category
  DEADLINE; confidence 0.8 when category_source == "calendar" (user said this calendar is
  deadlines), 0.6 when from keywords. due_at = event start (all-day -> 23:59 local of that
  day, due_has_time False).
- INFERRED (extractor "email_date_pattern"): stored EMAIL records whose subject/snippet
  mention a deadline keyword AND a date found by ``extract_dates`` (pure, deterministic:
  ISO dates, "24 Dec", "Dec 24", "24/12", weekday names, "tomorrow", "tonight", optional time
  "11:59 PM"/"23:59"), resolved relative to the email's received time in the user's
  timezone; confidence 0.3-0.7 (higher with explicit date + time + keyword adjacency). Dates
  in the past relative to the email are ignored. Never VERIFIED.
- Upsert on (user_id, source, source_external_id, extractor); updates due/title/confidence
  when the source changed; never changes a DISMISSED or CONFIRMED status; deletes OPEN
  inferred rows whose source no longer yields them. Idempotent: running twice changes
  nothing.
- No LLM calls here (AI analysis of emails happens in the agent through tools).

Implementation notes:
- ``extract_dates`` is conservative: it prefers missing a deadline over inventing one.
  Numeric dates are read as day/month ("24/12" = 24 December), the convention of the default
  locale (Bangladesh); an impossible month (e.g. "12/24") is ignored rather than swapped.
  A date without a year is its next occurrence on/after the reference date. A weekday name is
  its next occurrence on/after the reference date ("next Friday": strictly after). A date
  without a time means 23:59 local (``has_time`` False), like Classroom due dates.
- OPEN VERIFIED rows whose coursework was removed or lost its due date are also deleted
  (a deleted assignment is not a deadline); turned-in coursework keeps its row untouched.
- Scan window: ``refresh`` only reads emails received within GMAIL_SYNC_LOOKBACK_DAYS and
  calendar events starting at most CALENDAR_SCAN_LOOKBACK_DAYS ago, and only reconciles the
  deadlines derived from those (plus all coursework). A deadline whose source fell out of the
  window is left as is, never deleted for that reason.
- Retention (``prune``, run by ``refresh``): email records older than the lookback plus
  EMAIL_RETENTION_MARGIN_DAYS are deleted with their derived deadlines, unless one of those
  deadlines is still due in the future; weather_cache rows expired for more than
  WEATHER_CACHE_RETENTION are deleted.
- Concurrent refreshes are tolerated: a lost race (IntegrityError on insert, StaleDataError on
  an update/delete of a row another refresh changed) rolls back; the other result stands.
"""

import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import ColumnElement, and_, delete, exists, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from app.core.config import Settings
from app.core.errors import NotFoundError
from app.core.logging import get_logger
from app.integrations.types import DeadlineItem
from app.models import (
    CalendarEvent,
    DataSource,
    DeadlineStatus,
    DeadlineVerification,
    EventCategory,
    ExternalRecord,
    ExternalRecordType,
    ExtractedDeadline,
    UserProfile,
    WeatherCache,
)
from app.utils.time import ensure_aware

logger = get_logger(__name__)

EXTRACTOR_CLASSROOM = "classroom_due_date"
EXTRACTOR_CALENDAR = "calendar_deadline_event"
EXTRACTOR_EMAIL = "email_date_pattern"

TURNED_IN_STATES = frozenset({"TURNED_IN", "RETURNED"})

# How far back ``refresh`` looks at calendar events (deadline events already past by more
# than this are not re-derived; their deadlines are kept as they are).
CALENDAR_SCAN_LOOKBACK_DAYS = 30
# Email records are kept this long past GMAIL_SYNC_LOOKBACK_DAYS before ``prune`` drops them.
EMAIL_RETENTION_MARGIN_DAYS = 7
# Expired weather_cache rows still serve as a stale fallback for this long.
WEATHER_CACHE_RETENTION = timedelta(days=1)
# Bound for one ``IN (...)`` list.
_IN_CHUNK = 500

_TITLE_LIMIT = 500
_DESCRIPTION_LIMIT = 300


# --- timezone helpers ---------------------------------------------------------------------------


def safe_zone(name: str | None, fallback: str) -> ZoneInfo:
    for candidate in (name, fallback):
        if not candidate:
            continue
        try:
            return ZoneInfo(candidate)
        except (ZoneInfoNotFoundError, ValueError):
            continue
    return ZoneInfo("UTC")


async def user_timezone(session: AsyncSession, settings: Settings, user_id: uuid.UUID) -> str:
    """UserProfile.timezone when valid, else settings.default_timezone."""
    tz = await session.scalar(select(UserProfile.timezone).where(UserProfile.user_id == user_id))
    if tz:
        try:
            ZoneInfo(tz)
            return tz
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return settings.default_timezone


# --- pure date extraction -----------------------------------------------------------------------


class DateMatch(NamedTuple):
    due_at: datetime  # aware
    has_time: bool
    confidence: float
    matched_text: str


_MONTHS: dict[str, int] = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

_MON = (
    r"(?P<mon>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
)
_YEAR = r"(?:,?\s+(?P<year>\d{4}))?"
_ORD = r"(?:st|nd|rd|th)?"
_NB = r"(?<![\w/.-])"  # not preceded by a word char or date separator
_NA = r"(?![\w/])"  # not followed by a word char or slash

_ISO_RE = re.compile(_NB + r"(?P<year>\d{4})-(?P<month>\d{1,2})-(?P<day>\d{1,2})(?![\d-])")
_DAY_MON_RE = re.compile(
    _NB + r"(?P<day>\d{1,2})" + _ORD + r"\s+(?:of\s+)?" + _MON + _YEAR + _NA, re.IGNORECASE
)
_MON_DAY_RE = re.compile(
    r"(?<![\w])" + _MON + r"\s+(?P<day>\d{1,2})" + _ORD + _YEAR + _NA, re.IGNORECASE
)
_NUMERIC_RE = re.compile(
    _NB + r"(?P<day>\d{1,2})/(?P<month>\d{1,2})(?:/(?P<year>\d{4}|\d{2}))?(?![\d/])"
)
_RELATIVE_RE = re.compile(r"\b(?P<rel>today|tonight|tomorrow|tmrw|tmr)\b", re.IGNORECASE)
_WEEKDAY_RE = re.compile(
    r"\b(?P<next>next\s+)?(?P<wd>monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
    re.IGNORECASE,
)

_TIME = (
    r"(?:(?P<h>\d{1,2})(?:[:.](?P<m>[0-5]\d))?\s*(?P<ap>a\.?m\.?|p\.?m\.?)(?![a-z])"
    r"|(?P<h24>[01]?\d|2[0-3]):(?P<m24>[0-5]\d)(?!\d)"
    r"|(?P<word>midnight|noon|midday))"
)
_TIME_AFTER_RE = re.compile(r"^[\s,]*(?:T|at|by|before|until|till|@|-)?\s*" + _TIME, re.IGNORECASE)
_TIME_BEFORE_RE = re.compile(_TIME + r"\s*(?:,|on|at|by)?\s*$", re.IGNORECASE)

# Any of these near a date makes it more likely to be a deadline.
_KEYWORD_NEAR_RE = re.compile(
    r"\b(deadline|due|submit|submission|submissions|last\s+date|last\s+day|cut-?off|closes?"
    r"|expires?|by|until|before)\b",
    re.IGNORECASE,
)
# An email must mention one of these to be considered at all.
DEADLINE_KEYWORD_RE = re.compile(
    r"\b(deadlines?|due|submit|submission|submissions|last\s+date|last\s+day|cut-?off"
    r"|closes|closing\s+date|expires?)\b",
    re.IGNORECASE,
)

_BASE_ISO = 0.5
_BASE_DAY_MONTH = 0.45
_BASE_RELATIVE = 0.45
_BASE_NUMERIC = 0.35
_BASE_WEEKDAY = 0.35
_BONUS_TIME = 0.1
_BONUS_KEYWORD = 0.1
_MIN_CONFIDENCE = 0.3
_MAX_CONFIDENCE = 0.7


@dataclass
class _Candidate:
    start: int
    end: int
    day: date
    base: float
    default_time: time | None = None  # e.g. "tonight" without a time


def _time_from(match: re.Match[str]) -> time | None:
    if match.group("word"):
        word = match.group("word").lower()
        return time(23, 59) if word == "midnight" else time(12, 0)
    if match.group("h24") is not None:
        return time(int(match.group("h24")), int(match.group("m24")))
    hour = int(match.group("h"))
    minute = int(match.group("m") or 0)
    if not 1 <= hour <= 12:
        return None
    pm = match.group("ap").lower().startswith("p")
    if hour == 12:
        hour = 0
    return time(hour + 12 if pm else hour, minute)


def _find_time(text: str, start: int, end: int) -> tuple[time | None, int, int]:
    """A time right after (preferred) or right before the date span."""
    after = _TIME_AFTER_RE.match(text[end : end + 30])
    if after:
        parsed = _time_from(after)
        if parsed is not None:
            return parsed, start, end + after.end()
    window_start = max(0, start - 30)
    before = _TIME_BEFORE_RE.search(text[window_start:start])
    if before:
        parsed = _time_from(before)
        if parsed is not None:
            return parsed, window_start + before.start(), end
    return None, start, end


def _resolve_year(month: int, day: int, year: str | None, ref_date: date) -> date | None:
    if year is not None:
        value = int(year)
        if value < 100:
            value += 2000
        try:
            return date(value, month, day)
        except ValueError:
            return None
    for candidate_year in (ref_date.year, ref_date.year + 1):
        try:
            candidate = date(candidate_year, month, day)
        except ValueError:
            continue
        if candidate >= ref_date:
            return candidate
    return None


def _month_number(name: str) -> int:
    return _MONTHS[name.lower()[:3]]


def extract_dates(text: str, *, reference: datetime, timezone: str) -> list[DateMatch]:
    """Dates mentioned in ``text``, resolved relative to ``reference`` in ``timezone``.

    Deterministic and conservative; every result has confidence in [0.3, 0.7] and lies at or
    after ``reference``. Sorted by position in the text; one result per distinct due time.
    """
    if not text:
        return []
    zone = safe_zone(timezone, "UTC")
    ref_local = ensure_aware(reference).astimezone(zone)
    ref_date = ref_local.date()
    candidates: list[_Candidate] = []
    taken: list[tuple[int, int]] = []

    def free(start: int, end: int) -> bool:
        return all(end <= s or start >= e for s, e in taken)

    def add(match: re.Match[str], day: date | None, base: float, dt: time | None = None) -> None:
        if day is None or not free(match.start(), match.end()):
            return
        taken.append((match.start(), match.end()))
        candidates.append(_Candidate(match.start(), match.end(), day, base, dt))

    for m in _ISO_RE.finditer(text):
        add(m, _resolve_year(int(m["month"]), int(m["day"]), m["year"], ref_date), _BASE_ISO)
    for m in _DAY_MON_RE.finditer(text):
        base = _BASE_ISO if m["year"] else _BASE_DAY_MONTH
        add(m, _resolve_year(_month_number(m["mon"]), int(m["day"]), m["year"], ref_date), base)
    for m in _MON_DAY_RE.finditer(text):
        base = _BASE_ISO if m["year"] else _BASE_DAY_MONTH
        add(m, _resolve_year(_month_number(m["mon"]), int(m["day"]), m["year"], ref_date), base)
    for m in _NUMERIC_RE.finditer(text):
        day_n, month_n = int(m["day"]), int(m["month"])
        if not (1 <= month_n <= 12 and 1 <= day_n <= 31):
            continue
        add(m, _resolve_year(month_n, day_n, m["year"], ref_date), _BASE_NUMERIC)
    for m in _RELATIVE_RE.finditer(text):
        rel = m["rel"].lower()
        if rel in ("today", "tonight"):
            add(m, ref_date, _BASE_RELATIVE, time(23, 59) if rel == "tonight" else None)
        else:
            add(m, ref_date + timedelta(days=1), _BASE_RELATIVE)
    for m in _WEEKDAY_RE.finditer(text):
        target = _WEEKDAYS.index(m["wd"].lower())
        ahead = (target - ref_date.weekday()) % 7
        if m["next"] and ahead == 0:
            ahead = 7
        add(m, ref_date + timedelta(days=ahead), _BASE_WEEKDAY)

    results: dict[datetime, DateMatch] = {}
    order: dict[datetime, int] = {}
    for cand in candidates:
        found_time, span_start, span_end = _find_time(text, cand.start, cand.end)
        has_time = found_time is not None
        local_time = found_time or cand.default_time or time(23, 59)
        due_local = datetime.combine(cand.day, local_time, tzinfo=zone)
        due = due_local.astimezone(UTC)
        if due < ensure_aware(reference):
            continue  # in the past relative to the reference
        confidence = cand.base + (_BONUS_TIME if has_time else 0.0)
        near = text[max(0, span_start - 30) : span_start] + " " + text[span_end : span_end + 15]
        if _KEYWORD_NEAR_RE.search(near):
            confidence += _BONUS_KEYWORD
        confidence = round(min(max(confidence, _MIN_CONFIDENCE), _MAX_CONFIDENCE), 2)
        matched = text[span_start:span_end].strip()
        current = results.get(due)
        if current is None or confidence > current.confidence:
            results[due] = DateMatch(due, has_time, confidence, matched)
            order.setdefault(due, cand.start)
    return [results[k] for k in sorted(results, key=lambda k: order[k])]


def best_date(matches: list[DateMatch]) -> DateMatch | None:
    """Highest confidence; ties -> earliest due."""
    if not matches:
        return None
    return sorted(matches, key=lambda m: (-m.confidence, m.due_at))[0]


# --- service --------------------------------------------------------------------------------------


@dataclass
class _Desired:
    source: DataSource
    source_external_id: str
    extractor: str
    title: str
    description: str | None
    due_at: datetime
    due_has_time: bool
    confidence: float
    verification: DeadlineVerification
    url: str | None
    external_record_id: uuid.UUID | None = None
    calendar_event_id: uuid.UUID | None = None

    @property
    def key(self) -> tuple[str, str, str]:
        return (str(self.source), self.source_external_id, self.extractor)


def _row_key(row: ExtractedDeadline) -> tuple[str, str, str]:
    return (str(row.source), row.source_external_id, row.extractor)


def _clip(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value if len(value) <= limit else value[: limit - 1] + "…"


def to_deadline_item(row: ExtractedDeadline) -> DeadlineItem:
    return DeadlineItem(
        id=row.id,
        source=str(row.source.value if isinstance(row.source, DataSource) else row.source),
        source_external_id=row.source_external_id,
        external_record_id=row.external_record_id,
        calendar_event_id=row.calendar_event_id,
        extractor=row.extractor,
        title=row.title,
        description=row.description,
        due_at=ensure_aware(row.due_at),
        due_has_time=row.due_has_time,
        confidence=row.confidence,
        verification=row.verification,
        status=row.status,
        extracted_at=ensure_aware(row.extracted_at),
        url=row.url,
    )


def submission_state(record: ExternalRecord) -> str | None:
    data: dict[str, Any] = record.data or {}
    value = data.get("submission_state")
    return str(value) if value else None


class DeadlineService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        user_id: uuid.UUID,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.session = session
        self.settings = settings
        self.user_id = user_id
        self.now = now

    # --- extraction -------------------------------------------------------------------------

    async def _classroom(self) -> tuple[list[_Desired], set[tuple[str, str, str]]]:
        rows = await self.session.scalars(
            select(ExternalRecord).where(
                ExternalRecord.user_id == self.user_id,
                ExternalRecord.source == DataSource.GOOGLE_CLASSROOM,
                ExternalRecord.record_type == ExternalRecordType.COURSEWORK,
                ExternalRecord.removed_at.is_(None),
                ExternalRecord.due_at.is_not(None),
            )
        )
        desired: list[_Desired] = []
        keep: set[tuple[str, str, str]] = set()
        for record in rows.all():
            assert record.due_at is not None
            key = (str(DataSource.GOOGLE_CLASSROOM), record.external_id, EXTRACTOR_CLASSROOM)
            if submission_state(record) in TURNED_IN_STATES:
                keep.add(key)  # left as is; excluded from ``upcoming``
                continue
            course = (record.data or {}).get("course_name")
            desired.append(
                _Desired(
                    source=DataSource.GOOGLE_CLASSROOM,
                    source_external_id=record.external_id,
                    extractor=EXTRACTOR_CLASSROOM,
                    title=_clip(record.title, _TITLE_LIMIT) or "(untitled)",
                    description=_clip(str(course), _DESCRIPTION_LIMIT) if course else None,
                    due_at=ensure_aware(record.due_at),
                    due_has_time=record.due_has_time,
                    confidence=1.0,
                    verification=DeadlineVerification.VERIFIED,
                    url=record.url,
                    external_record_id=record.id,
                )
            )
        return desired, keep

    async def _calendar(self, tz_name: str) -> list[_Desired]:
        rows = await self.session.scalars(
            select(CalendarEvent).where(
                CalendarEvent.user_id == self.user_id,
                CalendarEvent.category == EventCategory.DEADLINE,
                CalendarEvent.status != "cancelled",
                CalendarEvent.starts_at >= self._event_cutoff(),
            )
        )
        desired: list[_Desired] = []
        for event in rows.all():
            starts = ensure_aware(event.starts_at)
            if event.is_all_day:
                zone = safe_zone(event.timezone, tz_name)
                local_day = starts.astimezone(zone).date()
                due = datetime.combine(local_day, time(23, 59), tzinfo=zone).astimezone(UTC)
                has_time = False
            else:
                due, has_time = starts, True
            desired.append(
                _Desired(
                    source=event.source,
                    source_external_id=event.external_id or str(event.id),
                    extractor=EXTRACTOR_CALENDAR,
                    title=_clip(event.title, _TITLE_LIMIT) or "(no title)",
                    description=None,
                    due_at=due,
                    due_has_time=has_time,
                    confidence=0.8 if event.category_source == "calendar" else 0.6,
                    verification=DeadlineVerification.INFERRED,
                    url=event.html_link,
                    calendar_event_id=event.id,
                )
            )
        return desired

    async def _emails(self, tz_name: str) -> list[_Desired]:
        rows = await self.session.scalars(
            select(ExternalRecord).where(
                ExternalRecord.user_id == self.user_id,
                ExternalRecord.record_type == ExternalRecordType.EMAIL,
                ExternalRecord.removed_at.is_(None),
                self._email_in_window(self._email_cutoff()),
            )
        )
        desired: list[_Desired] = []
        for record in rows.all():
            subject = record.title or ""
            snippet = record.summary or ""
            text = f"{subject}\n{snippet}"
            if not DEADLINE_KEYWORD_RE.search(text):
                continue
            reference = ensure_aware(record.occurs_at or record.first_seen_at)
            best = best_date(extract_dates(text, reference=reference, timezone=tz_name))
            if best is None:
                continue
            desired.append(
                _Desired(
                    source=record.source,
                    source_external_id=record.external_id,
                    extractor=EXTRACTOR_EMAIL,
                    title=_clip(subject, _TITLE_LIMIT) or "(no subject)",
                    description=_clip(f'Inferred from an email ("{best.matched_text}")', 300),
                    due_at=best.due_at,
                    due_has_time=best.has_time,
                    confidence=best.confidence,
                    verification=DeadlineVerification.INFERRED,
                    url=record.url,
                    external_record_id=record.id,
                )
            )
        return desired

    # --- scan window ------------------------------------------------------------------------

    def _email_cutoff(self) -> datetime:
        return self.now() - timedelta(days=self.settings.gmail_sync_lookback_days)

    def _event_cutoff(self) -> datetime:
        return self.now() - timedelta(days=CALENDAR_SCAN_LOOKBACK_DAYS)

    @staticmethod
    def _email_in_window(cutoff: datetime) -> ColumnElement[bool]:
        """Received at/after ``cutoff`` (first seen, when the received time is unknown)."""
        return or_(
            ExternalRecord.occurs_at >= cutoff,
            and_(ExternalRecord.occurs_at.is_(None), ExternalRecord.first_seen_at >= cutoff),
        )

    async def _existing_in_scope(self) -> dict[tuple[str, str, str], ExtractedDeadline]:
        """This user's deadlines whose source is inside the scan window: every coursework
        deadline, calendar deadlines of events in the window and email deadlines of emails
        in the window (and orphans / unknown extractors, as before). Only these may be
        deleted by ``refresh``."""
        emails_in_window = select(ExternalRecord.id).where(
            ExternalRecord.user_id == self.user_id,
            ExternalRecord.record_type == ExternalRecordType.EMAIL,
            self._email_in_window(self._email_cutoff()),
        )
        events_in_window = select(CalendarEvent.id).where(
            CalendarEvent.user_id == self.user_id,
            CalendarEvent.starts_at >= self._event_cutoff(),
        )
        rows = await self.session.scalars(
            select(ExtractedDeadline).where(
                ExtractedDeadline.user_id == self.user_id,
                or_(
                    ExtractedDeadline.extractor == EXTRACTOR_CLASSROOM,
                    and_(
                        ExtractedDeadline.extractor == EXTRACTOR_CALENDAR,
                        or_(
                            ExtractedDeadline.calendar_event_id.is_(None),
                            ExtractedDeadline.calendar_event_id.in_(events_in_window),
                        ),
                    ),
                    and_(
                        ExtractedDeadline.extractor == EXTRACTOR_EMAIL,
                        or_(
                            ExtractedDeadline.external_record_id.is_(None),
                            ExtractedDeadline.external_record_id.in_(emails_in_window),
                        ),
                    ),
                    ExtractedDeadline.extractor.not_in(
                        [EXTRACTOR_CLASSROOM, EXTRACTOR_CALENDAR, EXTRACTOR_EMAIL]
                    ),
                ),
            )
        )
        return {_row_key(r): r for r in rows.all()}

    async def _by_keys(
        self, keys: list[tuple[str, str, str]]
    ) -> dict[tuple[str, str, str], ExtractedDeadline]:
        """Rows for desired keys that the scoped load did not return (e.g. a source moved
        into the window while its deadline row points elsewhere): updated, never re-inserted."""
        wanted = set(keys)
        ids = sorted({k[1] for k in keys})
        found: dict[tuple[str, str, str], ExtractedDeadline] = {}
        for start in range(0, len(ids), _IN_CHUNK):
            rows = await self.session.scalars(
                select(ExtractedDeadline).where(
                    ExtractedDeadline.user_id == self.user_id,
                    ExtractedDeadline.source_external_id.in_(ids[start : start + _IN_CHUNK]),
                )
            )
            for row in rows.all():
                key = _row_key(row)
                if key in wanted:
                    found[key] = row
        return found

    # --- retention --------------------------------------------------------------------------

    async def prune(self) -> tuple[int, int]:
        """Delete this user's email records older than the Gmail lookback plus a margin
        (with their derived deadlines) unless a derived deadline is still due in the future,
        and weather_cache rows expired for more than a day (shared, not user data). Returns
        (emails, weather rows) deleted. Commits."""
        now = self.now()
        cutoff = now - timedelta(
            days=self.settings.gmail_sync_lookback_days + EMAIL_RETENTION_MARGIN_DAYS
        )
        still_due = exists().where(
            ExtractedDeadline.external_record_id == ExternalRecord.id,
            ExtractedDeadline.due_at >= now,
        )
        old_emails = (
            await self.session.scalars(
                select(ExternalRecord.id).where(
                    ExternalRecord.user_id == self.user_id,
                    ExternalRecord.record_type == ExternalRecordType.EMAIL,
                    ~self._email_in_window(cutoff),
                    ~still_due,
                )
            )
        ).all()
        emails = 0
        for start in range(0, len(old_emails), _IN_CHUNK):
            chunk = old_emails[start : start + _IN_CHUNK]
            # Explicit, although the FK cascades: SQLite without foreign_keys=ON does not.
            await self.session.execute(
                delete(ExtractedDeadline).where(
                    ExtractedDeadline.user_id == self.user_id,
                    ExtractedDeadline.external_record_id.in_(chunk),
                )
            )
            result = await self.session.execute(
                delete(ExternalRecord).where(
                    ExternalRecord.user_id == self.user_id, ExternalRecord.id.in_(chunk)
                )
            )
            emails += int(result.rowcount or 0)  # type: ignore[attr-defined]
        weather_result = await self.session.execute(
            delete(WeatherCache).where(WeatherCache.expires_at < now - WEATHER_CACHE_RETENTION)
        )
        weather = int(weather_result.rowcount or 0)  # type: ignore[attr-defined]
        await self.session.commit()
        if emails or weather:
            logger.info("deadlines_pruned", emails=emails, weather_cache=weather)
        return emails, weather

    # --- public API -------------------------------------------------------------------------

    async def refresh(self) -> list[uuid.UUID]:
        """Recompute deadlines from the stored records in the scan window; returns ids of NEW
        deadlines. Prunes expired data first. Commits."""
        try:
            await self.prune()
        except (IntegrityError, StaleDataError):  # pragma: no cover - defensive
            await self.session.rollback()
            logger.info("deadlines_prune_conflict")
        tz_name = await user_timezone(self.session, self.settings, self.user_id)
        classroom, keep = await self._classroom()
        desired_list = classroom + await self._calendar(tz_name) + await self._emails(tz_name)
        desired = {d.key: d for d in desired_list}

        existing = await self._existing_in_scope()
        missing = [key for key in desired if key not in existing]
        outside = await self._by_keys(missing) if missing else {}
        now = self.now()
        new_rows: list[ExtractedDeadline] = []
        changed = 0
        removed = 0
        for key, want in desired.items():
            row = existing.get(key) or outside.get(key)
            if row is None:
                row = ExtractedDeadline(
                    user_id=self.user_id,
                    source=want.source,
                    source_external_id=want.source_external_id,
                    extractor=want.extractor,
                    status=DeadlineStatus.OPEN,
                    extracted_at=now,
                )
                self._apply(row, want)
                self.session.add(row)
                new_rows.append(row)
            elif self._differs(row, want):
                self._apply(row, want)  # status is never touched
                row.extracted_at = now
                changed += 1
        for key, row in existing.items():
            if key in desired or key in keep or row.status != DeadlineStatus.OPEN:
                continue
            await self.session.delete(row)
            removed += 1
        if not new_rows and not changed and not removed:
            return []
        try:
            await self.session.flush()
            new_ids = [r.id for r in new_rows]
            await self.session.commit()
        except (IntegrityError, StaleDataError):
            # A concurrent refresh inserted, updated or deleted the same rows; its result
            # stands (the next refresh reconciles anything left over).
            await self.session.rollback()
            logger.info("deadlines_refresh_conflict")
            return []
        logger.info("deadlines_refreshed", created=len(new_ids), updated=changed, removed=removed)
        return new_ids

    @staticmethod
    def _apply(row: ExtractedDeadline, want: _Desired) -> None:
        row.title = want.title
        row.description = want.description
        row.due_at = want.due_at
        row.due_has_time = want.due_has_time
        row.confidence = want.confidence
        row.verification = want.verification
        row.url = want.url
        row.external_record_id = want.external_record_id
        row.calendar_event_id = want.calendar_event_id

    @staticmethod
    def _differs(row: ExtractedDeadline, want: _Desired) -> bool:
        return (
            row.title != want.title
            or row.description != want.description
            or ensure_aware(row.due_at) != want.due_at
            or row.due_has_time != want.due_has_time
            or abs(row.confidence - want.confidence) > 1e-9
            or row.verification != want.verification
            or row.url != want.url
            or row.external_record_id != want.external_record_id
            or row.calendar_event_id != want.calendar_event_id
        )

    async def between(
        self,
        start: datetime | None,
        end: datetime,
        *,
        include_inferred: bool = True,
        min_confidence: float = 0.0,
        limit: int = 50,
    ) -> list[DeadlineItem]:
        """OPEN/CONFIRMED deadlines due in [start, end) (no lower bound when ``start`` is None),
        soonest first, excluding turned-in coursework."""
        query = select(ExtractedDeadline, ExternalRecord).outerjoin(
            ExternalRecord,
            (ExternalRecord.id == ExtractedDeadline.external_record_id)
            & (ExternalRecord.user_id == self.user_id),
        )
        query = query.where(
            ExtractedDeadline.user_id == self.user_id,
            ExtractedDeadline.status.in_([DeadlineStatus.OPEN, DeadlineStatus.CONFIRMED]),
            ExtractedDeadline.due_at < end,
            ExtractedDeadline.confidence >= min_confidence,
        )
        if start is not None:
            query = query.where(ExtractedDeadline.due_at >= start)
        if not include_inferred:
            query = query.where(ExtractedDeadline.verification == DeadlineVerification.VERIFIED)
        query = query.order_by(ExtractedDeadline.due_at, ExtractedDeadline.id)
        items: list[DeadlineItem] = []
        for row, record in (await self.session.execute(query)).all():
            if (
                row.extractor == EXTRACTOR_CLASSROOM
                and record is not None
                and (submission_state(record) in TURNED_IN_STATES or record.removed_at)
            ):
                continue
            items.append(to_deadline_item(row))
            if len(items) >= limit:
                break
        return items

    async def upcoming(
        self,
        *,
        days: int = 14,
        include_inferred: bool = True,
        min_confidence: float = 0.0,
        include_overdue: bool = False,
        limit: int = 50,
    ) -> list[DeadlineItem]:
        """OPEN/CONFIRMED deadlines due within ``days`` (and overdue ones if asked), soonest
        first; excludes turned-in coursework."""
        now = self.now()
        return await self.between(
            None if include_overdue else now,
            now + timedelta(days=days),
            include_inferred=include_inferred,
            min_confidence=min_confidence,
            limit=limit,
        )

    async def set_status(self, deadline_id: uuid.UUID, status: DeadlineStatus) -> DeadlineItem:
        """Dismiss or confirm. NotFoundError for other users' ids. Commits."""
        row = await self.session.scalar(
            select(ExtractedDeadline).where(
                ExtractedDeadline.id == deadline_id, ExtractedDeadline.user_id == self.user_id
            )
        )
        if row is None:
            raise NotFoundError("Deadline not found.")
        if row.status != status:
            row.status = status
            await self.session.flush()
            await self.session.commit()
        return to_deadline_item(row)

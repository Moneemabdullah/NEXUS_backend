"""Pure importance rules, quiet hours and keyword matching for proactive monitoring.

No I/O. Every function takes ``now`` (aware UTC) explicitly so the rules are testable.
Rules (PLAN6 section G):

- calendar new/updated/cancelled: critical when it starts within 2 h and its time changed or it
  was cancelled; high within 48 h under the same condition; normal within 7 days; else low
  (recorded only). A new event is normal within 48 h of an incremental sync, else low (the first
  full sync must not announce the whole calendar).
- conflict with a fixed commitment or class: high within 48 h, else normal.
- new Classroom coursework: normal; high when due within 72 h.
- due date changed: high when the new due is within 7 days, else normal.
- new announcement: low; normal when it mentions exam words or the course code of an
  upcoming exam.
- Gmail: important -> normal; only needs a response -> low.
- new extracted deadline (due within 3 days): verified -> high; inferred with
  confidence >= 0.6 -> normal; anything else is not a candidate (None).
- overdue task: high when priority >= high, else normal. High/urgent task due within 24 h: high.
- weather: rain probability bucket >= 80 -> high; 60-79 -> normal.
"""

import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Literal

from app.models.enums import IMPORTANCE_ORDER, ChangeImportance, ChangeKind, Priority

CALENDAR_WINDOW = timedelta(days=7)
CALENDAR_HIGH_WINDOW = timedelta(hours=48)
CALENDAR_CRITICAL_WINDOW = timedelta(hours=2)
CONFLICT_HIGH_WINDOW = timedelta(hours=48)
COURSEWORK_HIGH_WINDOW = timedelta(hours=72)
DUE_CHANGED_HIGH_WINDOW = timedelta(days=7)
DEADLINE_WINDOW = timedelta(days=3)
DEADLINE_MIN_CONFIDENCE = 0.6
DUE_SOON_WINDOW = timedelta(hours=24)

# Rain probability buckets (percent, inclusive lower bounds). Only buckets >= 60 notify.
PRECIPITATION_BUCKETS: tuple[tuple[int, int], ...] = ((0, 29), (30, 59), (60, 79), (80, 100))
WEATHER_NOTIFY_FLOOR = 60

ANNOUNCEMENT_KEYWORDS = (
    "exam",
    "quiz",
    "midterm",
    "mid-term",
    "final",
    "test",
    "postponed",
    "rescheduled",
    "cancelled",
    "canceled",
)
_ANNOUNCEMENT_RE = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in ANNOUNCEMENT_KEYWORDS) + r")s?\b", re.IGNORECASE
)

OUTDOOR_KEYWORDS = (
    "outdoor",
    "outdoors",
    "hike",
    "hiking",
    "trek",
    "run",
    "running",
    "jog",
    "jogging",
    "cycling",
    "cycle",
    "bike",
    "picnic",
    "football",
    "cricket",
    "soccer",
    "badminton",
    "tennis",
    "park",
    "beach",
    "walk",
    "walking",
    "trip",
    "tour",
    "field trip",
    "garden",
    "gardening",
    "market",
    "bazaar",
    "rooftop",
    "swim",
    "swimming",
    "festival",
    "fair",
    "camping",
    "barbecue",
    "bbq",
)
_OUTDOOR_RE = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in OUTDOOR_KEYWORDS) + r")\b", re.IGNORECASE
)
_CODE_NORMALIZE = re.compile(r"[\s\-_]+")

PRIORITY_RANK: dict[Priority, int] = {
    Priority.LOW: 0,
    Priority.MEDIUM: 1,
    Priority.HIGH: 2,
    Priority.URGENT: 3,
}


def rank(importance: ChangeImportance) -> int:
    return IMPORTANCE_ORDER[importance]


def at_least(importance: ChangeImportance, floor: ChangeImportance) -> bool:
    """Ordered comparison (never alphabetical)."""
    return rank(importance) >= rank(floor)


# --- rules ---------------------------------------------------------------------------------------


def calendar_importance(
    *,
    change_kind: ChangeKind,
    starts_at: datetime,
    ends_at: datetime,
    now: datetime,
    time_changed: bool = False,
    incremental: bool = True,
) -> ChangeImportance:
    if ends_at <= now or starts_at - now > CALENDAR_WINDOW:
        return ChangeImportance.LOW
    until = starts_at - now
    disruptive = change_kind == ChangeKind.CANCELLED or (
        change_kind == ChangeKind.UPDATED and time_changed
    )
    if disruptive:
        if until <= CALENDAR_CRITICAL_WINDOW:
            return ChangeImportance.CRITICAL
        if until <= CALENDAR_HIGH_WINDOW:
            return ChangeImportance.HIGH
        return ChangeImportance.NORMAL
    if change_kind == ChangeKind.NEW:
        if incremental and until <= CALENDAR_HIGH_WINDOW:
            return ChangeImportance.NORMAL
        return ChangeImportance.LOW
    return ChangeImportance.NORMAL


def conflict_importance(starts_at: datetime, now: datetime) -> ChangeImportance:
    return (
        ChangeImportance.HIGH
        if starts_at - now <= CONFLICT_HIGH_WINDOW
        else ChangeImportance.NORMAL
    )


def coursework_importance(due_at: datetime | None, now: datetime) -> ChangeImportance:
    if due_at is not None and now <= due_at <= now + COURSEWORK_HIGH_WINDOW:
        return ChangeImportance.HIGH
    return ChangeImportance.NORMAL


def due_changed_importance(due_at: datetime | None, now: datetime) -> ChangeImportance:
    if due_at is not None and due_at - now <= DUE_CHANGED_HIGH_WINDOW:
        return ChangeImportance.HIGH
    return ChangeImportance.NORMAL


def normalize_course_code(code: str) -> str:
    return _CODE_NORMALIZE.sub("", code).upper()


def mentions_exam_words(text: str) -> bool:
    return _ANNOUNCEMENT_RE.search(text) is not None


def mentions_course_code(text: str, course_codes: frozenset[str]) -> bool:
    if not course_codes:
        return False
    squashed = normalize_course_code(text)
    return any(code and code in squashed for code in course_codes)


def announcement_importance(text: str, exam_course_codes: frozenset[str]) -> ChangeImportance:
    """``exam_course_codes`` are normalized (``normalize_course_code``)."""
    if mentions_exam_words(text) or mentions_course_code(text, exam_course_codes):
        return ChangeImportance.NORMAL
    return ChangeImportance.LOW


def email_importance(*, is_important: bool, needs_response: bool) -> ChangeImportance | None:
    if is_important:
        return ChangeImportance.NORMAL
    if needs_response:
        return ChangeImportance.LOW
    return None


def deadline_importance(
    *, verified: bool, confidence: float, due_at: datetime, now: datetime
) -> ChangeImportance | None:
    if due_at < now or due_at > now + DEADLINE_WINDOW:
        return None
    if verified:
        return ChangeImportance.HIGH
    if confidence >= DEADLINE_MIN_CONFIDENCE:
        return ChangeImportance.NORMAL
    return None


def overdue_importance(priority: Priority) -> ChangeImportance:
    return (
        ChangeImportance.HIGH
        if PRIORITY_RANK[priority] >= PRIORITY_RANK[Priority.HIGH]
        else ChangeImportance.NORMAL
    )


def is_due_soon(
    *, priority: Priority, due_at: datetime | None, progress_percent: int, now: datetime
) -> bool:
    return (
        PRIORITY_RANK[priority] >= PRIORITY_RANK[Priority.HIGH]
        and due_at is not None
        and now < due_at <= now + DUE_SOON_WINDOW
        and progress_percent < 100
    )


def precipitation_bucket(probability: int | None) -> int | None:
    """Index into PRECIPITATION_BUCKETS, or None when unknown."""
    if probability is None:
        return None
    value = max(0, min(100, probability))
    for index, (low, high) in enumerate(PRECIPITATION_BUCKETS):
        if low <= value <= high:
            return index
    return None  # pragma: no cover - the buckets cover 0..100


def bucket_label(index: int) -> str:
    low, high = PRECIPITATION_BUCKETS[index]
    return f"{low}-{high}"


def weather_importance(bucket: int) -> ChangeImportance | None:
    low, _ = PRECIPITATION_BUCKETS[bucket]
    if low >= 80:
        return ChangeImportance.HIGH
    if low >= WEATHER_NOTIFY_FLOOR:
        return ChangeImportance.NORMAL
    return None


def is_outdoor_text(*texts: str | None) -> bool:
    return any(t and _OUTDOOR_RE.search(t) for t in texts)


# --- quiet hours ---------------------------------------------------------------------------------


def in_quiet_hours(local: time, start: time, end: time) -> bool:
    """True inside [start, end) in local wall time; the window may wrap midnight. An empty
    window (start == end) means no quiet hours."""
    if start == end:
        return False
    if start < end:
        return start <= local < end
    return local >= start or local < end


# --- dispatcher (one entry point for callers that hold a signal) ---------------------------------

SignalKind = Literal[
    "calendar",
    "conflict",
    "coursework",
    "due_changed",
    "announcement",
    "email",
    "deadline",
    "overdue",
    "weather",
]


@dataclass(frozen=True, slots=True)
class Signal:
    """Inputs of ``classify``; only the fields of the given ``kind`` are read."""

    kind: SignalKind
    now: datetime
    change_kind: ChangeKind = ChangeKind.NEW
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    due_at: datetime | None = None
    time_changed: bool = False
    incremental: bool = True
    text: str = ""
    exam_course_codes: frozenset[str] = frozenset()
    is_important: bool = False
    needs_response: bool = False
    verified: bool = False
    confidence: float = 0.0
    priority: Priority = Priority.MEDIUM
    bucket: int = 0


def classify(signal: Signal) -> ChangeImportance | None:
    """Importance of one candidate; None means "not a candidate at all"."""
    s = signal
    if s.kind == "calendar":
        assert s.starts_at is not None and s.ends_at is not None
        return calendar_importance(
            change_kind=s.change_kind,
            starts_at=s.starts_at,
            ends_at=s.ends_at,
            now=s.now,
            time_changed=s.time_changed,
            incremental=s.incremental,
        )
    if s.kind == "conflict":
        assert s.starts_at is not None
        return conflict_importance(s.starts_at, s.now)
    if s.kind == "coursework":
        return coursework_importance(s.due_at, s.now)
    if s.kind == "due_changed":
        return due_changed_importance(s.due_at, s.now)
    if s.kind == "announcement":
        return announcement_importance(s.text, s.exam_course_codes)
    if s.kind == "email":
        return email_importance(is_important=s.is_important, needs_response=s.needs_response)
    if s.kind == "deadline":
        assert s.due_at is not None
        return deadline_importance(
            verified=s.verified, confidence=s.confidence, due_at=s.due_at, now=s.now
        )
    if s.kind == "overdue":
        return overdue_importance(s.priority)
    return weather_importance(s.bucket)

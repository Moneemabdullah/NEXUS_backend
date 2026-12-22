"""Pure reminder timing: target times, offsets, day-offset snapping, defaults, recurrence.

Nothing here does I/O. Every ``datetime`` in and out is timezone-aware; results are UTC.
Local wall times are resolved with ``zoneinfo``; a nonexistent local time (DST gap) is
normalized by a UTC round trip, an ambiguous one takes the first occurrence (``fold=0``).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.models.enums import ReminderKind
from app.models.reminders import MAX_REMINDER_OFFSET_MINUTES, MAX_REMINDER_OFFSETS
from app.scheduling.dates import RRule, RRuleError, parse_rrule

MINUTES_PER_DAY = 24 * 60
# A reminder computed slightly in the past at creation means "now" (clock skew, slow turns).
PAST_GRACE = timedelta(minutes=5)
# Notifications more than this late get a "(late — was due HH:MM)" prefix.
LATE_NOTICE = timedelta(minutes=10)

# D.2 code defaults (minutes before the target). ``AUTO_KINDS`` are created automatically by
# ``ReminderService.apply_defaults``; EVENT only when the user has an enabled preference row.
DEFAULT_OFFSETS: dict[ReminderKind, tuple[int, ...]] = {
    ReminderKind.EXAM: (3 * MINUTES_PER_DAY, MINUTES_PER_DAY, 120),
    ReminderKind.ASSIGNMENT: (MINUTES_PER_DAY, 180),
    ReminderKind.MEETING: (30,),
    ReminderKind.WORK_SHIFT: (30,),
    ReminderKind.CLASS: (),
    ReminderKind.TASK: (),
    ReminderKind.EVENT: (60,),
    ReminderKind.PREPARATION: (),
    ReminderKind.RECURRING: (),
    ReminderKind.CUSTOM: (),
}
AUTO_KINDS = frozenset(
    {ReminderKind.EXAM, ReminderKind.ASSIGNMENT, ReminderKind.MEETING, ReminderKind.WORK_SHIFT}
)
# Kinds that get automatic reminders only when the user created an enabled preference row.
AUTO_KINDS_WITH_PREF = frozenset({ReminderKind.EVENT})


class TimingError(ValueError):
    """An invalid reminder time request. ``code`` is a stable machine-readable reason."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def local_to_utc(day: date, wall: time, tz: ZoneInfo) -> datetime:
    """The UTC instant of local ``day`` at ``wall`` in ``tz`` (DST gaps normalized)."""
    local = datetime.combine(day, wall.replace(tzinfo=None), tzinfo=tz)
    # Round trip through UTC: a wall time inside a DST gap becomes a real instant.
    return local.astimezone(UTC)


def is_whole_days(offset_minutes: int) -> bool:
    return offset_minutes >= MINUTES_PER_DAY and offset_minutes % MINUTES_PER_DAY == 0


def validate_offsets(offsets: Sequence[int]) -> tuple[int, ...]:
    """At most 5 distinct offsets, each 0..40320 minutes; returned sorted, largest first."""
    if len(offsets) > MAX_REMINDER_OFFSETS:
        raise TimingError(
            "too_many_offsets", f"At most {MAX_REMINDER_OFFSETS} reminder offsets are allowed."
        )
    for value in offsets:
        if isinstance(value, bool) or not 0 <= value <= MAX_REMINDER_OFFSET_MINUTES:
            raise TimingError(
                "offset_out_of_range",
                f"Reminder offsets must be between 0 and {MAX_REMINDER_OFFSET_MINUTES} minutes.",
            )
    return tuple(sorted(set(offsets), reverse=True))


def compute_remind_at(
    target_at: datetime,
    offset_minutes: int,
    *,
    tz: ZoneInfo,
    all_day: bool,
    day_offset_time: time,
) -> datetime:
    """``target_at - offset``, with whole-day offsets snapped to ``day_offset_time``.

    "3 days before" a 14:00 exam is 09:00 local three local days earlier, not 14:00. The
    local date is taken in ``tz`` (not UTC), so a 00:30 target keeps its own local date.
    Defensively, if the snapped time is not before the target, the exact offset is used.
    ``all_day`` targets are already anchored at the default hour of their date, so they
    follow the same rule.
    """
    del all_day  # all-day targets are already anchored at the default hour (see target_at)
    target_utc = target_at.astimezone(UTC)
    exact = target_utc - timedelta(minutes=offset_minutes)
    if not is_whole_days(offset_minutes):
        return exact
    days = offset_minutes // MINUTES_PER_DAY
    local_date = target_utc.astimezone(tz).date() - timedelta(days=days)
    snapped = local_to_utc(local_date, day_offset_time, tz)
    return snapped if snapped < target_utc else exact


def all_day_target(day: date, tz: ZoneInfo, default_hour: int) -> datetime:
    """The target instant of an all-day or time-unknown item: ``default_hour``:00 local."""
    return local_to_utc(day, time(default_hour, 0), tz)


def default_offsets(kind: ReminderKind, prefs_row: object | None) -> tuple[int, ...]:
    """The user's offsets for ``kind``: the preference row's (empty when disabled), else the
    D.2 code defaults. ``prefs_row`` is a ``ReminderPreference`` or None."""
    if prefs_row is not None:
        if not getattr(prefs_row, "enabled", True):
            return ()
        raw = getattr(prefs_row, "offsets_minutes", None) or []
        try:
            return validate_offsets([int(v) for v in raw])
        except (TimingError, TypeError, ValueError):
            return DEFAULT_OFFSETS.get(kind, ())
    return DEFAULT_OFFSETS.get(kind, ())


def check_not_past(remind_at: datetime, now: datetime) -> datetime:
    """``remind_at`` itself, ``now`` when it is at most 5 minutes in the past, else an error."""
    if remind_at >= now:
        return remind_at
    if now - remind_at <= PAST_GRACE:
        return now
    raise TimingError("reminder_in_past", "That reminder time has already passed.")


def resolve_local(value: datetime, tz: ZoneInfo) -> datetime:
    """An absolute time from the user: naive values are local wall time in ``tz``."""
    if value.tzinfo is None:
        return local_to_utc(value.date(), value.time(), tz)
    return value.astimezone(UTC)


def format_local(value: datetime, tz: ZoneInfo) -> str:
    """``Tue 2026-12-24 09:00`` in ``tz``: weekday, date and time, for tools and messages."""
    return value.astimezone(tz).strftime("%a %Y-%m-%d %H:%M")


# --- recurrence (RRULE subset) -----------------------------------------------------------------
# The one parser is ``app.scheduling.dates.parse_rrule``; reminders narrow it deliberately:
# FREQ=DAILY|WEEKLY, INTERVAL 1..30, BYDAY only with FREQ=WEEKLY;INTERVAL=1 (the next
# occurrence is computed from the previous one alone), no COUNT. BYHOUR/BYMINUTE carry the
# intended local wall time, so a DST gap never shifts later occurrences. A date-only UNTIL is
# the end of that local day (inclusive); UNTIL=...T...Z is a UTC instant.

MAX_INTERVAL = 30
ReminderRule = RRule


def parse_rule(rule: str) -> RRule:
    """The reminder subset of the shared RRULE parser. ``TimingError`` otherwise."""
    try:
        return parse_rrule(
            rule,
            freqs=("DAILY", "WEEKLY"),
            max_interval=MAX_INTERVAL,
            allow_count=False,
            byday_freqs=("WEEKLY",),
            byday_needs_interval_1=True,
            allow_wall_time=True,
        )
    except RRuleError as exc:
        raise TimingError("invalid_recurrence_rule", str(exc)) from None


def with_wall_time(rule: RRule, at: datetime, tz: ZoneInfo) -> RRule:
    """``rule`` with BYHOUR/BYMINUTE set from ``at``'s local wall time (kept if present)."""
    if rule.byhour is not None:
        return rule
    local = at.astimezone(tz)
    return replace(rule, byhour=local.hour, byminute=local.minute)


def _matches_day(rule: RRule, day: date) -> bool:
    return not rule.byday or day.weekday() in rule.byday


def next_occurrence(rule: RRule, previous: datetime, tz: ZoneInfo) -> datetime | None:
    """The occurrence after ``previous``, or None past UNTIL. The wall time is the rule's
    BYHOUR/BYMINUTE (else ``previous``'s local time) and is resolved to UTC for each day, so
    a time skipped by a DST gap moves forward on the gap day only."""
    local = previous.astimezone(tz)
    wall = rule.wall_time or local.time().replace(tzinfo=None)
    day = local.date()
    if rule.freq == "DAILY":
        day += timedelta(days=rule.interval)
    elif rule.byday:
        day += timedelta(days=1)
        while day.weekday() not in rule.byday:
            day += timedelta(days=1)
    else:
        day += timedelta(weeks=rule.interval)
    at = local_to_utc(day, wall, tz)
    return at if rule.allows(at, tz) else None


def first_occurrence(rule: RRule, start: datetime, tz: ZoneInfo) -> datetime | None:
    """The first occurrence at or after ``start`` (aligned to BYDAY and the wall time), or
    None when that is past UNTIL. ``start`` itself is kept when it already matches."""
    local = start.astimezone(tz)
    day = local.date()
    wall = rule.wall_time
    if wall is None or wall == local.time().replace(tzinfo=None, second=0, microsecond=0):
        candidate = start.astimezone(UTC)
        wall = local.time().replace(tzinfo=None)
    else:
        candidate = local_to_utc(day, wall, tz)
    if _matches_day(rule, day) and candidate >= start:
        return candidate if rule.allows(candidate, tz) else None
    if _matches_day(rule, day):
        return next_occurrence(rule, candidate, tz)
    # Not a BYDAY weekday (WEEKLY;BYDAY only): the next matching day at the wall time.
    probe = day + timedelta(days=1)
    while not _matches_day(rule, probe):
        probe += timedelta(days=1)
    at = local_to_utc(probe, wall, tz)
    return at if rule.allows(at, tz) else None

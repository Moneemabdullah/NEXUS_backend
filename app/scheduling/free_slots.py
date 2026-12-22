"""Free time on a local day: the search window minus every busy interval.

The default window is the day's focus window from the planning preferences (a weekday
override replaces it; an override of ``null`` means "no planning that day", so there is no
default window and the caller must name one). Busy time includes Calendar events, schedule
items, class slots, personal time and breaks. Today never offers time before ``now``
(rounded up to 5 minutes).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.domain.contracts import Interval, PlanningPrefs
from app.scheduling.conflicts import busy_intervals, local_span, planning_prefs, user_timezone
from app.scheduling.dates import as_utc, local_today

MAX_SLOTS = 10


@dataclass(frozen=True, slots=True)
class FreeSlot:
    start: datetime  # aware UTC
    end: datetime

    @property
    def minutes(self) -> int:
        return int((self.end - self.start).total_seconds() // 60)


@dataclass(frozen=True, slots=True)
class FreeSlotResult:
    day: date
    timezone: str
    window_start: datetime | None
    window_end: datetime | None
    slots: tuple[FreeSlot, ...]
    busy: tuple[Interval, ...]
    note: str | None = None


def free_windows(
    window_start: datetime,
    window_end: datetime,
    busy: Iterable[Interval],
    min_minutes: int,
) -> list[FreeSlot]:
    """Gaps of at least ``min_minutes`` in [window_start, window_end) not covered by any
    busy interval (pure)."""
    cursor = as_utc(window_start)
    end = as_utc(window_end)
    gaps: list[FreeSlot] = []
    for interval in sorted(busy, key=lambda i: (i.start, i.end)):
        if interval.end <= cursor:
            continue
        if interval.start >= end:
            break
        if interval.start > cursor:
            gaps.append(FreeSlot(cursor, min(interval.start, end)))
        cursor = max(cursor, interval.end)
        if cursor >= end:
            break
    if cursor < end:
        gaps.append(FreeSlot(cursor, end))
    need = timedelta(minutes=min_minutes)
    return [gap for gap in gaps if gap.end - gap.start >= need]


def round_up_5(value: datetime) -> datetime:
    value = as_utc(value).replace(second=0, microsecond=0) + (
        timedelta(minutes=1) if value.second or value.microsecond else timedelta(0)
    )
    remainder = value.minute % 5
    return value if remainder == 0 else value + timedelta(minutes=5 - remainder)


def focus_window(prefs: PlanningPrefs, day: date) -> tuple[time, time] | None:
    """The focus window of ``day`` (weekday override first); None means no planning."""
    if day.weekday() in prefs.weekday_overrides:
        override = prefs.weekday_overrides[day.weekday()]
        return None if override is None else (override.start, override.end)
    return prefs.focus_start, prefs.focus_end


async def find_free_slots(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    day: date,
    duration_minutes: int,
    *,
    window_start: time | None = None,
    window_end: time | None = None,
    tz: str | None = None,
    now: datetime | None = None,
    limit: int = MAX_SLOTS,
) -> FreeSlotResult:
    """Free windows of at least ``duration_minutes`` on the local ``day``."""
    tz = tz or await user_timezone(session, settings, user_id)
    current = as_utc(now or datetime.now(UTC))
    prefs = await planning_prefs(session, user_id)
    default = focus_window(prefs, day)
    if window_start is None or window_end is None:
        if default is None and window_start is None and window_end is None:
            return FreeSlotResult(
                day=day,
                timezone=tz,
                window_start=None,
                window_end=None,
                slots=(),
                busy=(),
                note="No planning window on this weekday (preference); give a window.",
            )
        fallback = default or (time(9, 0), time(21, 0))
        window_start = window_start or fallback[0]
        window_end = window_end if window_end is not None else fallback[1]
    start, end = local_span(day, window_start, window_end, tz)
    if day < local_today(current, tz):
        return FreeSlotResult(day, tz, start, end, (), (), note="That day is in the past.")
    start = max(start, round_up_5(current))
    if end <= start:
        return FreeSlotResult(day, tz, start, end, (), (), note="The window has already passed.")
    busy = await busy_intervals(
        session,
        settings,
        user_id,
        start,
        end,
        include_personal_time=True,
        include_breaks=True,
        prefs=prefs,
        tz=tz,
    )
    slots = free_windows(start, end, busy, duration_minutes)[: max(1, limit)]
    return FreeSlotResult(day, tz, start, end, tuple(slots), tuple(busy))

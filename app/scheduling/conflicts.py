"""Busy time from every source, and conflict checks.

Sources (all user-scoped, all as ``Interval``; ``fixed=True`` means a commitment the planner
never moves):

- stored Calendar events: not cancelled, timed (all-day events are informational);
- schedule items: tentative/confirmed with a known time (``busy`` blocks included). An item
  with a known start but no end occupies one minute (NEXUS never invents a duration);
- class slots of the active routine(s), expanded per local date within the term;
- personal time from the planning preferences (optional) and breaks (optional).

Intervals are half-open ``[start, end)``: touching intervals are not conflicts.

``busy_intervals`` only reads the database. ``conflict_report(refresh=True)`` (the
``check_conflicts`` agent tool) first asks ``SyncCoordinator.ensure_fresh("calendar")`` on a
side session; past the synced horizon it asks Google's freeBusy endpoint live. Neither step
ever raises: a failure becomes a note so the caller can say the check may be incomplete.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.logging import get_logger
from app.domain.contracts import Interval, PlanningPrefs, TimeWindowJSON
from app.integrations.types import SourceStatus
from app.models.calendar import CalendarEvent
from app.models.enums import ScheduleItemStatus
from app.models.planning import PlanningPreferences
from app.models.scheduling import ScheduleItem
from app.models.user import UserProfile
from app.scheduling.dates import as_utc, local_datetime, valid_zone, zone
from app.scheduling.routines import class_occurrences

logger = get_logger(__name__)

ExcludeSet = frozenset[tuple[str, uuid.UUID]]
MAX_ROWS = 2000
REFRESH_BUDGET_SECONDS = 10.0
POINT_ITEM = timedelta(minutes=1)
ACTIVE_ITEM_STATUSES = (ScheduleItemStatus.TENTATIVE, ScheduleItemStatus.CONFIRMED)


async def user_timezone(session: AsyncSession, settings: Settings, user_id: uuid.UUID) -> str:
    """UserProfile.timezone when it is a valid IANA name, else DEFAULT_TIMEZONE."""
    tz = await session.scalar(select(UserProfile.timezone).where(UserProfile.user_id == user_id))
    return tz if tz and valid_zone(tz) else settings.default_timezone


async def planning_prefs(
    session: AsyncSession, user_id: uuid.UUID, *, fallback_on_error: bool = True
) -> PlanningPrefs:
    """The user's planning preferences, or the defaults (seeded from the workday)."""
    row = await session.scalar(
        select(PlanningPreferences).where(PlanningPreferences.user_id == user_id)
    )
    if row is not None:
        try:
            return PlanningPrefs.from_row(row)
        except ValueError:
            if not fallback_on_error:
                raise
            logger.warning("scheduling.invalid_planning_preferences")
    profile = await session.scalar(select(UserProfile).where(UserProfile.user_id == user_id))
    if profile is None:
        return PlanningPrefs.defaults()
    return PlanningPrefs.defaults(profile.workday_start, profile.workday_end)


def window_intervals(
    windows: tuple[TimeWindowJSON, ...],
    start: datetime,
    end: datetime,
    tz: str,
    kind: str,
) -> list[Interval]:
    """Recurring local windows (personal time, breaks) overlapping [start, end)."""
    if not windows:
        return []
    tzinfo = zone(tz)
    start_utc, end_utc = as_utc(start), as_utc(end)
    day = start_utc.astimezone(tzinfo).date() - timedelta(days=1)
    last = end_utc.astimezone(tzinfo).date() + timedelta(days=1)
    result: list[Interval] = []
    while day <= last:
        for window in windows:
            if day.weekday() not in window.weekdays:
                continue
            w_start = as_utc(local_datetime(day, window.start, tzinfo))
            w_end = as_utc(local_datetime(day, window.end, tzinfo))
            if w_start < end_utc and start_utc < w_end:
                result.append(
                    Interval(
                        start=w_start,
                        end=w_end,
                        kind="personal_time" if kind == "personal_time" else "break",
                        fixed=True,
                        ref_type=kind,
                        label=window.label,
                    )
                )
        day += timedelta(days=1)
    return result


def item_interval(item: ScheduleItem) -> Interval | None:
    """The busy span of a schedule item, or None when it is not busy time (all-day, time
    unknown, done or cancelled)."""
    if item.status not in ACTIVE_ITEM_STATUSES or item.all_day or not item.time_known:
        return None
    start = as_utc(item.starts_at)
    end = as_utc(item.ends_at) if item.ends_at is not None else start + POINT_ITEM
    if end <= start:
        end = start + POINT_ITEM
    return Interval(
        start=start,
        end=end,
        kind="schedule_item",
        fixed=True,
        ref_type="schedule_item",
        ref_id=item.id,
        label=item.title,
    )


async def busy_intervals(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    start: datetime,
    end: datetime,
    *,
    exclude: ExcludeSet = frozenset(),
    include_personal_time: bool = True,
    include_breaks: bool = False,
    prefs: PlanningPrefs | None = None,
    tz: str | None = None,
) -> list[Interval]:
    """Every busy interval overlapping [start, end), sorted by (start, end). Database only.

    ``exclude`` holds ``(ref_type, ref_id)`` pairs to leave out, e.g.
    ``("calendar_event", id)``, ``("schedule_item", id)``, ``("class_slot", id)``."""
    start_utc, end_utc = as_utc(start), as_utc(end)
    if end_utc <= start_utc:
        return []
    result: list[Interval] = []

    events = await session.scalars(
        select(CalendarEvent)
        .where(
            CalendarEvent.user_id == user_id,
            CalendarEvent.status != "cancelled",
            CalendarEvent.is_all_day.is_(False),
            CalendarEvent.starts_at < end_utc,
            CalendarEvent.ends_at > start_utc,
        )
        .order_by(CalendarEvent.starts_at, CalendarEvent.id)
        .limit(MAX_ROWS)
    )
    for event in events:
        if ("calendar_event", event.id) in exclude:
            continue
        ev_start, ev_end = as_utc(event.starts_at), as_utc(event.ends_at)
        if ev_end <= ev_start:
            continue
        result.append(
            Interval(
                start=ev_start,
                end=ev_end,
                kind="calendar_event",
                fixed=True,
                ref_type="calendar_event",
                ref_id=event.id,
                label=event.title,
            )
        )

    items = await session.scalars(
        select(ScheduleItem)
        .where(
            ScheduleItem.user_id == user_id,
            ScheduleItem.status.in_(ACTIVE_ITEM_STATUSES),
            ScheduleItem.time_known.is_(True),
            ScheduleItem.all_day.is_(False),
            ScheduleItem.starts_at < end_utc,
            or_(
                ScheduleItem.ends_at > start_utc,
                ScheduleItem.starts_at >= start_utc - POINT_ITEM,
            ),
        )
        .order_by(ScheduleItem.starts_at, ScheduleItem.id)
        .limit(MAX_ROWS)
    )
    for item in items:
        if ("schedule_item", item.id) in exclude:
            continue
        interval = item_interval(item)
        if interval is not None and interval.overlaps(start_utc, end_utc):
            result.append(interval)

    for occurrence in await class_occurrences(session, user_id, start_utc, end_utc):
        if ("class_slot", occurrence.slot_id) in exclude:
            continue
        result.append(
            Interval(
                start=occurrence.starts_at,
                end=occurrence.ends_at,
                kind="class_slot",
                fixed=True,
                ref_type="class_slot",
                ref_id=occurrence.slot_id,
                label=occurrence.label,
            )
        )

    if include_personal_time or include_breaks:
        if prefs is None:
            prefs = await planning_prefs(session, user_id)
        if tz is None:
            tz = await user_timezone(session, settings, user_id)
        if include_personal_time:
            result += window_intervals(prefs.personal_time, start_utc, end_utc, tz, "personal_time")
        if include_breaks:
            result += window_intervals(prefs.breaks, start_utc, end_utc, tz, "break")

    result.sort(key=lambda i: (i.start, i.end, i.kind, str(i.ref_id)))
    return result


@dataclass(frozen=True, slots=True)
class ConflictReport:
    """Overlapping busy intervals plus how complete the check was."""

    intervals: tuple[Interval, ...]
    calendar_status: SourceStatus | None = None
    free_busy_checked: bool = False
    notes: tuple[str, ...] = field(default_factory=tuple)


async def refresh_calendar(
    session: AsyncSession, settings: Settings, user_id: uuid.UUID, now: Callable[[], datetime]
) -> SourceStatus | None:
    """``ensure_fresh("calendar")`` on a side session (sync commits). Never raises."""
    from app.integrations.side_session import side_session
    from app.integrations.sync import SyncCoordinator

    try:
        async with side_session(session) as side:
            return await SyncCoordinator(side, settings, user_id, now=now).ensure_fresh(
                "calendar", budget_seconds=REFRESH_BUDGET_SECONDS
            )
    except Exception as exc:
        logger.info("scheduling.calendar_refresh_failed", error_type=type(exc).__name__)
        return SourceStatus(
            source="google_calendar", freshness="error", error_code="refresh_failed"
        )


async def stored_calendar_status(
    session: AsyncSession, settings: Settings, user_id: uuid.UUID, now: Callable[[], datetime]
) -> SourceStatus | None:
    """The Calendar source's freshness from stored sync state (no network). Never raises."""
    from app.integrations.context.daily import service_status

    try:
        return await service_status(session, settings, user_id, now(), "calendar")
    except Exception as exc:
        logger.info("scheduling.calendar_status_failed", error_type=type(exc).__name__)
        return None


async def _free_busy(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    start: datetime,
    end: datetime,
    now: Callable[[], datetime],
) -> list[tuple[datetime, datetime]] | None:
    """Live busy times from Google, or None when they could not be read."""
    from app.integrations.google.calendar import CalendarService
    from app.integrations.google.http import GoogleApiClient
    from app.integrations.side_session import side_session

    try:
        async with (
            side_session(session) as side,
            GoogleApiClient(side, settings, user_id, now=now) as client,
        ):
            service = CalendarService(side, settings, user_id, now=now)
            free_busy = getattr(service, "free_busy", None)
            if free_busy is None:
                return None
            busy: list[tuple[datetime, datetime]] = await free_busy(client, start, end)
            return busy
    except Exception as exc:
        logger.info("scheduling.free_busy_failed", error_type=type(exc).__name__)
        return None


async def conflict_report(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    start: datetime,
    end: datetime,
    *,
    exclude: ExcludeSet = frozenset(),
    now: Callable[[], datetime] | None = None,
    refresh: bool = True,
    include_personal_time: bool = True,
) -> ConflictReport:
    """Busy intervals overlapping [start, end), plus Google freeBusy beyond the synced
    horizon when Google is connected. With ``refresh`` a stale Calendar is synced first
    (``ensure_fresh`` on a side session); without it only the stored state is read."""
    clock = now or (lambda: datetime.now(UTC))
    start_utc, end_utc = as_utc(start), as_utc(end)
    notes: list[str] = []
    status: SourceStatus | None = None
    if refresh:
        status = await refresh_calendar(session, settings, user_id, clock)
    else:
        status = await stored_calendar_status(session, settings, user_id, clock)
    if status is not None:
        if status.freshness == "missing_scope":
            notes.append("Google Calendar is connected without calendar access: not checked.")
        elif status.freshness not in ("fresh", "not_connected"):
            notes.append("Google Calendar data may be out of date (sync not fresh).")
    intervals = [
        i
        for i in await busy_intervals(
            session,
            settings,
            user_id,
            start_utc,
            end_utc,
            exclude=exclude,
            include_personal_time=include_personal_time,
        )
        if i.overlaps(start_utc, end_utc)
    ]
    free_busy_checked = False
    horizon = clock() + timedelta(days=settings.calendar_sync_future_days)
    connected = status is not None and status.freshness not in ("not_connected", "missing_scope")
    if end_utc > horizon and connected:
        live = await _free_busy(session, settings, user_id, max(start_utc, horizon), end_utc, clock)
        if live is None:
            notes.append(
                "Google Calendar beyond the synced window could not be checked "
                f"(after {horizon.date().isoformat()})."
            )
        else:
            free_busy_checked = True
            for busy_start, busy_end in live:
                b_start, b_end = as_utc(busy_start), as_utc(busy_end)
                if b_start < end_utc and start_utc < b_end:
                    intervals.append(
                        Interval(
                            start=b_start,
                            end=b_end,
                            kind="calendar_event",
                            fixed=True,
                            ref_type="free_busy",
                        )
                    )
            intervals.sort(key=lambda i: (i.start, i.end, i.kind, str(i.ref_id)))
    return ConflictReport(
        intervals=tuple(intervals),
        calendar_status=status,
        free_busy_checked=free_busy_checked,
        notes=tuple(notes),
    )


async def check_conflicts(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    start: datetime,
    end: datetime,
    *,
    exclude: ExcludeSet = frozenset(),
    refresh: bool = False,
    now: Callable[[], datetime] | None = None,
) -> list[Interval]:
    """Busy intervals overlapping [start, end) (touching is not overlapping), with live
    freeBusy past the synced horizon when Google is connected. Each result has ``start``,
    ``end``, ``kind``, ``label``, ``ref_type`` and ``ref_id`` (``ref_type="free_busy"`` and no
    label for live Google busy time). ``refresh=True`` first syncs a stale Calendar; the
    default reads stored events only (safe inside approval previews). Never raises for
    Google problems."""
    report = await conflict_report(
        session, settings, user_id, start, end, exclude=exclude, refresh=refresh, now=now
    )
    return list(report.intervals)


def overlap_minutes(interval: Interval, start: datetime, end: datetime) -> int:
    seconds = (min(interval.end, as_utc(end)) - max(interval.start, as_utc(start))).total_seconds()
    return max(0, int(seconds // 60))


def local_span(day: date, start: time, end: time | None, tz: str) -> tuple[datetime, datetime]:
    """UTC [start, end) of local times on ``day``; ``end`` None or <= start means midnight."""
    starts = as_utc(local_datetime(day, start, tz))
    if end is None or end <= start:
        ends = as_utc(local_datetime(day + timedelta(days=1), time(0), tz))
    else:
        ends = as_utc(local_datetime(day, end, tz))
    return starts, ends

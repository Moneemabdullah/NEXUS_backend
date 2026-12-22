"""The merged agenda: schedule items, stored Calendar events and class meetings for local
dates ``start``..``end`` (inclusive), sorted by start.

Titles from Calendar events and from document-derived items are untrusted text; each entry
carries ``untrusted`` so callers can label (and, for tools, not persist) them. Read-only.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.calendar import CalendarEvent
from app.models.enums import DataSource, ScheduleItemStatus, Verification
from app.models.scheduling import ScheduleItem
from app.scheduling.conflicts import user_timezone
from app.scheduling.dates import as_utc, hhmm, local_day_bounds, zone
from app.scheduling.routines import class_occurrences

MAX_AGENDA_DAYS = 31
MAX_ENTRIES = 500

AgendaSource = Literal["schedule_item", "calendar_event", "class_slot"]


@dataclass(frozen=True, slots=True)
class AgendaEntry:
    source: AgendaSource
    id: uuid.UUID
    # Schedule item kind, "event" for Calendar events, "class" for class meetings.
    kind: str
    title: str
    starts_at: datetime  # aware UTC
    ends_at: datetime | None
    all_day: bool
    time_known: bool
    local_date: date
    timezone: str
    status: str
    location: str | None = None
    course_code: str | None = None
    fixed: bool = False
    untrusted: bool = False
    verification: str | None = None
    occurrence_date: date | None = None

    def to_dict(self) -> dict[str, Any]:
        tz = zone(self.timezone)
        local_start = self.starts_at.astimezone(tz)
        local_end = self.ends_at.astimezone(tz) if self.ends_at is not None else None
        timed = self.time_known and not self.all_day
        return {
            "id": str(self.id),
            "source": self.source,
            "kind": self.kind,
            "title": self.title,
            "starts_at": self.starts_at.isoformat(),
            "ends_at": self.ends_at.isoformat() if self.ends_at is not None else None,
            "date": self.local_date.isoformat(),
            "weekday": self.local_date.strftime("%A"),
            "start_local": hhmm(local_start.time()) if timed else None,
            "end_local": hhmm(local_end.time()) if timed and local_end is not None else None,
            "all_day": self.all_day,
            "time_known": self.time_known,
            "timezone": self.timezone,
            "status": self.status,
            "location": self.location,
            "course_code": self.course_code,
            "fixed": self.fixed,
            "untrusted": self.untrusted,
            "verification": self.verification,
            "occurrence_date": self.occurrence_date.isoformat() if self.occurrence_date else None,
        }


def item_is_untrusted(item: ScheduleItem) -> bool:
    """Document-derived text is untrusted until the user confirmed it."""
    return item.source == DataSource.DOCUMENT or item.verification == Verification.EXTRACTED


def item_entry(item: ScheduleItem, tz: str) -> AgendaEntry:
    item_tz = item.timezone or tz
    try:
        zone(item_tz)
    except ValueError:
        item_tz = tz
    starts = as_utc(item.starts_at)
    return AgendaEntry(
        source="schedule_item",
        id=item.id,
        kind=item.kind.value,
        title=item.title,
        starts_at=starts,
        ends_at=as_utc(item.ends_at) if item.ends_at is not None else None,
        all_day=item.all_day,
        time_known=item.time_known,
        local_date=starts.astimezone(zone(item_tz)).date(),
        timezone=item_tz,
        status=item.status.value,
        location=item.location,
        course_code=item.course_code,
        fixed=item.is_fixed_commitment,
        untrusted=item_is_untrusted(item),
        verification=item.verification.value,
    )


async def agenda(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    start: date,
    end: date,
    *,
    kinds: Sequence[str] | None = None,
    include_cancelled: bool = False,
    tz: str | None = None,
) -> list[AgendaEntry]:
    """Every commitment on local dates ``start``..``end`` (inclusive, at most 31 days).
    ``kinds`` filters by entry kind (schedule item kinds, "event", "class")."""
    if end < start:
        raise ValueError("end must not be before start")
    if (end - start).days >= MAX_AGENDA_DAYS:
        raise ValueError(f"the agenda spans at most {MAX_AGENDA_DAYS} days")
    tz = tz or await user_timezone(session, settings, user_id)
    window_start, _ = local_day_bounds(start, tz)
    _, window_end = local_day_bounds(end, tz)
    wanted = set(kinds) if kinds else None
    tzinfo = zone(tz)
    entries: list[AgendaEntry] = []

    item_query = select(ScheduleItem).where(
        ScheduleItem.user_id == user_id,
        ScheduleItem.starts_at < window_end,
        or_(ScheduleItem.ends_at > window_start, ScheduleItem.starts_at >= window_start),
    )
    if not include_cancelled:
        item_query = item_query.where(ScheduleItem.status != ScheduleItemStatus.CANCELLED)
    for item in await session.scalars(
        item_query.order_by(ScheduleItem.starts_at, ScheduleItem.id).limit(MAX_ENTRIES)
    ):
        if wanted is None or item.kind.value in wanted:
            entries.append(item_entry(item, tz))

    if wanted is None or "event" in wanted:
        event_query = select(CalendarEvent).where(
            CalendarEvent.user_id == user_id,
            CalendarEvent.starts_at < window_end,
            or_(CalendarEvent.ends_at > window_start, CalendarEvent.starts_at >= window_start),
        )
        if not include_cancelled:
            event_query = event_query.where(CalendarEvent.status != "cancelled")
        for event in await session.scalars(
            event_query.order_by(CalendarEvent.starts_at, CalendarEvent.id).limit(MAX_ENTRIES)
        ):
            starts = as_utc(event.starts_at)
            local_date = starts.astimezone(tzinfo).date()
            if event.is_all_day:
                # All-day events are stored as UTC midnights of their dates.
                local_date = starts.date()
            entries.append(
                AgendaEntry(
                    source="calendar_event",
                    id=event.id,
                    kind="event",
                    title=event.title,
                    starts_at=starts,
                    ends_at=as_utc(event.ends_at),
                    all_day=event.is_all_day,
                    time_known=True,
                    local_date=local_date,
                    timezone=tz,
                    status=event.status,
                    location=event.location,
                    fixed=not event.is_all_day,
                    untrusted=event.source != DataSource.MANUAL,
                )
            )

    if wanted is None or "class" in wanted:
        for occurrence in await class_occurrences(session, user_id, window_start, window_end):
            label = occurrence.label
            if occurrence.section:
                label = f"{label} ({occurrence.section})"
            entries.append(
                AgendaEntry(
                    source="class_slot",
                    id=occurrence.slot_id,
                    kind="class",
                    title=label,
                    starts_at=occurrence.starts_at,
                    ends_at=occurrence.ends_at,
                    all_day=False,
                    time_known=True,
                    local_date=occurrence.occurrence_date,
                    timezone=occurrence.timezone,
                    status="confirmed",
                    location=occurrence.room,
                    course_code=occurrence.course_code,
                    fixed=True,
                    untrusted=True,
                    occurrence_date=occurrence.occurrence_date,
                )
            )

    entries = [e for e in entries if start <= e.local_date <= end or _spans(e, start)]
    entries.sort(key=lambda e: (e.starts_at, e.all_day is False, e.source, str(e.id)))
    return entries[:MAX_ENTRIES]


def _spans(entry: AgendaEntry, start: date) -> bool:
    """A multi-day entry that began before ``start`` but is still running."""
    return entry.local_date < start and entry.ends_at is not None and entry.ends_at.date() >= start


def day_window(start: date, days: int) -> tuple[date, date]:
    return start, start + timedelta(days=max(1, days) - 1)

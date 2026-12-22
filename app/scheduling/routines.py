"""Weekly class routines: lookups and expansion of class slots into dated occurrences.

A routine applies between ``term_start`` and ``term_end`` (inclusive; an open end means
"always"). Only ``active`` routines count as busy time. Slot times are local wall times in
the routine's timezone; occurrences are computed per local date, so a DST change moves the
UTC instant, not the wall time.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.errors import NotFoundError
from app.models.enums import ClassSlotType, RoutineStatus
from app.models.scheduling import ClassRoutine, ClassSlot
from app.scheduling.dates import as_utc, local_datetime, zone

MAX_EXPANSION_DAYS = 400


@dataclass(frozen=True, slots=True)
class SlotOccurrence:
    """One dated meeting of a class slot. ``starts_at``/``ends_at`` are aware UTC."""

    slot_id: uuid.UUID
    routine_id: uuid.UUID
    occurrence_date: date
    starts_at: datetime
    ends_at: datetime
    weekday: int
    start_time: time
    end_time: time
    course_code: str | None
    course_name: str | None
    section: str | None
    room: str | None
    slot_type: ClassSlotType
    timezone: str

    @property
    def label(self) -> str:
        parts = [p for p in (self.course_code, self.course_name) if p]
        return " ".join(parts) if parts else "Class"


def routine_covers(routine: ClassRoutine, day: date) -> bool:
    if routine.term_start is not None and day < routine.term_start:
        return False
    return routine.term_end is None or day <= routine.term_end


def expand_slots(
    routine: ClassRoutine,
    slots: Iterable[ClassSlot],
    start: date,
    end: date,
) -> list[SlotOccurrence]:
    """Occurrences of ``slots`` on the local dates ``start``..``end`` (inclusive) within the
    routine's term, sorted by start. Pure: no I/O."""
    if end < start:
        return []
    end = min(end, start + timedelta(days=MAX_EXPANSION_DAYS))
    by_weekday: dict[int, list[ClassSlot]] = {}
    for slot in slots:
        by_weekday.setdefault(slot.weekday, []).append(slot)
    tz = zone(routine.timezone)
    result: list[SlotOccurrence] = []
    day = start
    while day <= end:
        if routine_covers(routine, day):
            for slot in by_weekday.get(day.weekday(), ()):
                starts = local_datetime(day, slot.start_time, tz)
                ends = local_datetime(day, slot.end_time, tz)
                if slot.end_time <= slot.start_time:
                    # An overnight slot (e.g. 22:00-02:00): it ends on the next local day.
                    # A zero-length slot (end == start) is not a meeting and is skipped.
                    if slot.end_time == slot.start_time:
                        continue
                    ends = local_datetime(day + timedelta(days=1), slot.end_time, tz)
                if ends <= starts:
                    continue
                result.append(
                    SlotOccurrence(
                        slot_id=slot.id,
                        routine_id=routine.id,
                        occurrence_date=day,
                        starts_at=as_utc(starts),
                        ends_at=as_utc(ends),
                        weekday=slot.weekday,
                        start_time=slot.start_time,
                        end_time=slot.end_time,
                        course_code=slot.course_code,
                        course_name=slot.course_name,
                        section=slot.section,
                        room=slot.room,
                        slot_type=slot.slot_type,
                        timezone=routine.timezone,
                    )
                )
        day += timedelta(days=1)
    result.sort(key=lambda o: (o.starts_at, o.ends_at, str(o.slot_id)))
    return result


async def active_routines(session: AsyncSession, user_id: uuid.UUID) -> list[ClassRoutine]:
    """The user's active routines with their slots loaded (normally at most one)."""
    rows = await session.scalars(
        select(ClassRoutine)
        .where(ClassRoutine.user_id == user_id, ClassRoutine.status == RoutineStatus.ACTIVE)
        .options(selectinload(ClassRoutine.slots))
        .order_by(ClassRoutine.created_at.desc(), ClassRoutine.id)
    )
    return list(rows.all())


async def list_routines(
    session: AsyncSession, user_id: uuid.UUID, *, statuses: Sequence[RoutineStatus] | None = None
) -> list[ClassRoutine]:
    query = (
        select(ClassRoutine)
        .where(ClassRoutine.user_id == user_id)
        .options(selectinload(ClassRoutine.slots))
        .order_by(ClassRoutine.created_at.desc(), ClassRoutine.id)
    )
    if statuses:
        query = query.where(ClassRoutine.status.in_(list(statuses)))
    return list((await session.scalars(query)).all())


async def get_routine(
    session: AsyncSession, user_id: uuid.UUID, routine_id: uuid.UUID | None = None
) -> ClassRoutine:
    """A routine by id, or the most recent active one. ``NotFoundError`` otherwise (other
    users' routines are never found)."""
    query = (
        select(ClassRoutine)
        .where(ClassRoutine.user_id == user_id)
        .options(selectinload(ClassRoutine.slots))
    )
    if routine_id is not None:
        query = query.where(ClassRoutine.id == routine_id)
    else:
        query = query.where(ClassRoutine.status == RoutineStatus.ACTIVE).order_by(
            ClassRoutine.created_at.desc(), ClassRoutine.id
        )
    routine = (await session.scalars(query.limit(1))).first()
    if routine is None:
        raise NotFoundError(
            "Class routine not found." if routine_id is not None else "No active class routine."
        )
    return routine


async def class_occurrences(
    session: AsyncSession,
    user_id: uuid.UUID,
    start: datetime,
    end: datetime,
) -> list[SlotOccurrence]:
    """Occurrences of the active routines' slots overlapping [start, end) (aware)."""
    start_utc, end_utc = as_utc(start), as_utc(end)
    if end_utc <= start_utc:
        return []
    result: list[SlotOccurrence] = []
    for routine in await active_routines(session, user_id):
        tz = zone(routine.timezone)
        first = start_utc.astimezone(tz).date() - timedelta(days=1)
        last = end_utc.astimezone(tz).date() + timedelta(days=1)
        for occurrence in expand_slots(routine, routine.slots, first, last):
            if occurrence.starts_at < end_utc and start_utc < occurrence.ends_at:
                result.append(occurrence)
    result.sort(key=lambda o: (o.starts_at, o.ends_at, str(o.slot_id)))
    return result

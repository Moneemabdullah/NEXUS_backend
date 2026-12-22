"""Schedule API schemas: agenda entries, schedule items, conflicts and class routines."""

from __future__ import annotations

import datetime as dt
import uuid
from datetime import datetime, time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.domain.contracts import Interval
from app.models.enums import (
    ClassSlotType,
    DataSource,
    RoutineStatus,
    ScheduleItemKind,
    ScheduleItemStatus,
    Verification,
)
from app.models.scheduling import ClassRoutine, ClassSlot, ScheduleItem
from app.scheduling.agenda import AgendaEntry
from app.scheduling.dates import as_utc, valid_zone

ItemStatusInput = Literal["tentative", "confirmed", "done", "cancelled"]


class AgendaItemRead(BaseModel):
    """One commitment of the merged agenda. ``untrusted`` titles come from Google Calendar
    or a document: display them as data."""

    id: uuid.UUID
    source: Literal["schedule_item", "calendar_event", "class_slot"]
    kind: str
    title: str
    starts_at: datetime
    ends_at: datetime | None
    date: dt.date
    weekday: str
    start_local: str | None
    end_local: str | None
    all_day: bool
    time_known: bool
    timezone: str
    status: str
    location: str | None
    course_code: str | None
    fixed: bool
    untrusted: bool
    verification: str | None
    occurrence_date: dt.date | None

    @classmethod
    def of(cls, entry: AgendaEntry) -> AgendaItemRead:
        return cls.model_validate(entry.to_dict())


class AgendaRead(BaseModel):
    start: dt.date
    end: dt.date
    timezone: str
    items: list[AgendaItemRead]
    count: int


class ConflictRead(BaseModel):
    kind: str
    ref_type: str | None
    ref_id: uuid.UUID | None
    title: str | None
    starts_at: datetime
    ends_at: datetime

    @classmethod
    def of(cls, interval: Interval) -> ConflictRead:
        return cls(
            kind=interval.kind,
            ref_type=interval.ref_type,
            ref_id=interval.ref_id,
            title=interval.label,
            starts_at=interval.start,
            ends_at=interval.end,
        )


class ScheduleItemRead(BaseModel):
    id: uuid.UUID
    kind: ScheduleItemKind
    title: str
    course_code: str | None
    course_name: str | None
    starts_at: datetime
    ends_at: datetime | None
    all_day: bool
    time_known: bool
    timezone: str
    location: str | None
    notes: str | None
    status: ScheduleItemStatus
    source: DataSource
    verification: Verification
    confidence: float
    fixed_commitment: bool
    source_import_id: uuid.UUID | None
    calendar_event_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, item: ScheduleItem) -> ScheduleItemRead:
        return cls(
            id=item.id,
            kind=item.kind,
            title=item.title,
            course_code=item.course_code,
            course_name=item.course_name,
            starts_at=as_utc(item.starts_at),
            ends_at=as_utc(item.ends_at) if item.ends_at is not None else None,
            all_day=item.all_day,
            time_known=item.time_known,
            timezone=item.timezone,
            location=item.location,
            notes=item.notes,
            status=item.status,
            source=item.source,
            verification=item.verification,
            confidence=item.confidence,
            fixed_commitment=item.is_fixed_commitment,
            source_import_id=item.source_import_id,
            calendar_event_id=item.calendar_event_id,
            created_at=as_utc(item.created_at),
            updated_at=as_utc(item.updated_at),
        )


def _check_zone(value: str | None) -> str | None:
    if value is not None and not valid_zone(value):
        raise ValueError("unknown time zone; use an IANA name such as Asia/Dhaka")
    return value


class ScheduleItemCreate(BaseModel):
    """A new item in local terms (``timezone`` defaults to the user's)."""

    model_config = ConfigDict(extra="forbid")

    kind: ScheduleItemKind
    title: str | None = Field(default=None, max_length=300)
    course_code: str | None = Field(default=None, max_length=32)
    course_name: str | None = Field(default=None, max_length=200)
    date: dt.date
    start_time: time | None = None
    end_time: time | None = None
    duration_minutes: int | None = Field(default=None, ge=1, le=1440)
    all_day: bool = False
    timezone: str | None = Field(default=None, max_length=64)
    location: str | None = Field(default=None, max_length=300)
    notes: str | None = Field(default=None, max_length=2000)
    status: Literal["tentative", "confirmed"] = "confirmed"

    _zone = field_validator("timezone")(_check_zone)


class ScheduleItemUpdate(BaseModel):
    """Fields to change (omitted = unchanged). The owner API may change fixed commitments."""

    model_config = ConfigDict(extra="forbid")

    kind: ScheduleItemKind | None = None
    title: str | None = Field(default=None, min_length=1, max_length=300)
    course_code: str | None = Field(default=None, max_length=32)
    course_name: str | None = Field(default=None, max_length=200)
    date: dt.date | None = None
    start_time: time | None = None
    end_time: time | None = None
    duration_minutes: int | None = Field(default=None, ge=1, le=1440)
    all_day: bool | None = None
    clear_times: bool = False
    timezone: str | None = Field(default=None, max_length=64)
    location: str | None = Field(default=None, max_length=300)
    notes: str | None = Field(default=None, max_length=2000)
    status: ItemStatusInput | None = None

    _zone = field_validator("timezone")(_check_zone)


class ScheduleItemSaveRead(BaseModel):
    item: ScheduleItemRead
    created: bool
    duplicate: bool
    reactivated: bool
    conflicts: list[ConflictRead]
    warnings: list[str]


class ClassSlotRead(BaseModel):
    id: uuid.UUID
    weekday: int
    weekday_name: str
    start_time: time
    end_time: time
    course_code: str | None
    course_name: str | None
    section: str | None
    room: str | None
    slot_type: ClassSlotType

    @classmethod
    def of(cls, slot: ClassSlot) -> ClassSlotRead:
        return cls(
            id=slot.id,
            weekday=slot.weekday,
            weekday_name=(
                "Monday",
                "Tuesday",
                "Wednesday",
                "Thursday",
                "Friday",
                "Saturday",
                "Sunday",
            )[slot.weekday],
            start_time=slot.start_time,
            end_time=slot.end_time,
            course_code=slot.course_code,
            course_name=slot.course_name,
            section=slot.section,
            room=slot.room,
            slot_type=slot.slot_type,
        )


class ClassRoutineRead(BaseModel):
    id: uuid.UUID
    name: str
    status: RoutineStatus
    term_start: dt.date | None
    term_end: dt.date | None
    timezone: str
    source_import_id: uuid.UUID | None
    slots: list[ClassSlotRead]
    created_at: datetime

    @classmethod
    def of(cls, routine: ClassRoutine) -> ClassRoutineRead:
        return cls(
            id=routine.id,
            name=routine.name,
            status=routine.status,
            term_start=routine.term_start,
            term_end=routine.term_end,
            timezone=routine.timezone,
            source_import_id=routine.source_import_id,
            slots=[ClassSlotRead.of(s) for s in routine.slots],
            created_at=as_utc(routine.created_at),
        )

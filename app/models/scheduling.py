"""Phase 6: the user's own schedule: one-off items (exams, meetings, busy blocks, work
shifts, ...) and weekly class routines.

Timestamps are UTC; ``timezone`` keeps the zone the user meant, and class slots store local
wall times (``Time``) with 0 = Monday.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    SmallInteger,
    String,
    Text,
    Time,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import (
    ClassSlotType,
    DataSource,
    RoutineStatus,
    ScheduleItemKind,
    ScheduleItemStatus,
    Verification,
    enum_type,
)

# A confirmed item of one of these kinds is a fixed commitment: the planner never moves it
# and changing it needs the user's approval.
FIXED_COMMITMENT_KINDS = frozenset(
    {
        ScheduleItemKind.EXAM,
        ScheduleItemKind.MEETING,
        ScheduleItemKind.CLASS,
        ScheduleItemKind.WORK_SHIFT,
    }
)


class ClassRoutine(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A weekly class timetable. At most one is meant to be ``active``; a new import
    supersedes it. An empty term means the routine applies on every week."""

    __tablename__ = "class_routines"
    __table_args__ = (
        CheckConstraint(
            "term_start IS NULL OR term_end IS NULL OR term_end >= term_start",
            name="term_order",
        ),
        Index("ix_class_routines_user_id_status", "user_id", "status"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    term_start: Mapped[date | None] = mapped_column(Date)
    term_end: Mapped[date | None] = mapped_column(Date)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[RoutineStatus] = mapped_column(
        enum_type(RoutineStatus, "routine_status"),
        nullable=False,
        default=RoutineStatus.DRAFT,
        server_default=RoutineStatus.DRAFT.value,
    )
    source_import_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("document_imports.id", ondelete="SET NULL"), index=True
    )

    slots: Mapped[list[ClassSlot]] = relationship(
        back_populates="routine",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="[ClassSlot.weekday, ClassSlot.start_time]",
    )


class ClassSlot(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One weekly class meeting in a routine (local wall times)."""

    __tablename__ = "class_slots"
    __table_args__ = (
        UniqueConstraint("routine_id", "dedupe_key"),
        CheckConstraint("end_time > start_time", name="time_order"),
        CheckConstraint("weekday BETWEEN 0 AND 6", name="weekday_range"),
        Index("ix_class_slots_user_id_weekday", "user_id", "weekday"),
    )

    routine_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("class_routines.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # 0 = Monday (Python weekday()).
    weekday: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    start_time: Mapped[time] = mapped_column(Time, nullable=False)
    end_time: Mapped[time] = mapped_column(Time, nullable=False)
    course_code: Mapped[str | None] = mapped_column(String(32))
    course_name: Mapped[str | None] = mapped_column(String(200))
    section: Mapped[str | None] = mapped_column(String(32))
    room: Mapped[str | None] = mapped_column(String(120))
    slot_type: Mapped[ClassSlotType] = mapped_column(
        enum_type(ClassSlotType, "class_slot_type"),
        nullable=False,
        default=ClassSlotType.LECTURE,
        server_default=ClassSlotType.LECTURE.value,
    )
    dedupe_key: Mapped[str] = mapped_column(String(64), nullable=False)
    # Id of the recurring Google Calendar event created for this slot, if any.
    google_event_id: Mapped[str | None] = mapped_column(String(255))

    routine: Mapped[ClassRoutine] = relationship(back_populates="slots")


class ScheduleItem(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A one-off commitment the user told NEXUS about or imported from a document.

    ``time_known = false`` means only the date is known: ``starts_at`` is the start of that
    local day and ``ends_at`` stays NULL. Such an item is listed but never treated as busy.
    """

    __tablename__ = "schedule_items"
    __table_args__ = (
        UniqueConstraint("user_id", "dedupe_key"),
        CheckConstraint("ends_at IS NULL OR ends_at >= starts_at", name="time_order"),
        CheckConstraint("time_known OR ends_at IS NULL", name="unknown_time_has_no_end"),
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="confidence_range"),
        Index("ix_schedule_items_user_id_starts_at", "user_id", "starts_at"),
        Index("ix_schedule_items_user_id_kind_status", "user_id", "kind", "status"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[ScheduleItemKind] = mapped_column(
        enum_type(ScheduleItemKind, "schedule_item_kind"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    course_code: Mapped[str | None] = mapped_column(String(32))
    course_name: Mapped[str | None] = mapped_column(String(200))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    all_day: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    time_known: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    location: Mapped[str | None] = mapped_column(String(300))
    notes: Mapped[str | None] = mapped_column(Text)
    status: Mapped[ScheduleItemStatus] = mapped_column(
        enum_type(ScheduleItemStatus, "schedule_item_status"),
        nullable=False,
        default=ScheduleItemStatus.TENTATIVE,
        server_default=ScheduleItemStatus.TENTATIVE.value,
    )
    # manual | agent | document in practice.
    source: Mapped[DataSource] = mapped_column(
        enum_type(DataSource, "schedule_item_source"),
        nullable=False,
        default=DataSource.MANUAL,
        server_default=DataSource.MANUAL.value,
    )
    verification: Mapped[Verification] = mapped_column(
        enum_type(Verification, "item_verification"),
        nullable=False,
        default=Verification.USER_STATED,
        server_default=Verification.USER_STATED.value,
    )
    confidence: Mapped[float] = mapped_column(
        Float, nullable=False, default=1.0, server_default=text("1.0")
    )
    source_import_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("document_imports.id", ondelete="SET NULL"), index=True
    )
    dedupe_key: Mapped[str] = mapped_column(String(64), nullable=False)
    calendar_event_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("calendar_events.id", ondelete="SET NULL"), index=True
    )

    @property
    def is_fixed_commitment(self) -> bool:
        """Confirmed exam, meeting, class or work shift (computed, not stored)."""
        return self.kind in FIXED_COMMITMENT_KINDS and self.status == ScheduleItemStatus.CONFIRMED

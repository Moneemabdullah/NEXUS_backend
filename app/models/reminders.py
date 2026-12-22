"""Phase 6: reminders and per-kind reminder preferences.

A reminder is delivered as a REMINDER notification through ``NotificationService`` (the only
delivery path). ``sent`` means Telegram accepted the message, never that it was read.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Time,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, JSONType, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import (
    ReminderDelivery,
    ReminderKind,
    ReminderOrigin,
    ReminderStatus,
    ReminderTargetType,
    enum_type,
)

# Google Calendar's popup limit, also used for NEXUS reminders: 4 weeks.
MAX_REMINDER_OFFSET_MINUTES = 40320
MAX_REMINDER_OFFSETS = 5
REMINDER_ANCHORS = ("start", "due")

# Exactly the foreign key matching target_type is set; a custom reminder has none and needs
# a title.
_TARGET_CHECK = (
    "(target_type = 'task' AND task_id IS NOT NULL AND schedule_item_id IS NULL "
    "AND class_slot_id IS NULL AND calendar_event_id IS NULL) "
    "OR (target_type = 'schedule_item' AND schedule_item_id IS NOT NULL AND task_id IS NULL "
    "AND class_slot_id IS NULL AND calendar_event_id IS NULL) "
    "OR (target_type = 'class_slot' AND class_slot_id IS NOT NULL AND task_id IS NULL "
    "AND schedule_item_id IS NULL AND calendar_event_id IS NULL) "
    "OR (target_type = 'calendar_event' AND calendar_event_id IS NOT NULL AND task_id IS NULL "
    "AND schedule_item_id IS NULL AND class_slot_id IS NULL) "
    "OR (target_type = 'custom' AND task_id IS NULL AND schedule_item_id IS NULL "
    "AND class_slot_id IS NULL AND calendar_event_id IS NULL AND title IS NOT NULL)"
)


class Reminder(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One reminder occurrence. ``dedupe_key`` (unique per user) makes creation idempotent:
    ``rem:<target_type>:<target_id or 'custom'>:<offset or 'at:'+remind_at_iso>``."""

    __tablename__ = "reminders"
    __table_args__ = (
        UniqueConstraint("user_id", "dedupe_key"),
        CheckConstraint(_TARGET_CHECK, name="target_matches_type"),
        CheckConstraint(
            f"offset_minutes IS NULL OR "
            f"(offset_minutes >= 0 AND offset_minutes <= {MAX_REMINDER_OFFSET_MINUTES})",
            name="offset_minutes_range",
        ),
        CheckConstraint("anchor IN ('start', 'due')", name="anchor_values"),
        Index("ix_reminders_status_remind_at", "status", "remind_at"),
        Index("ix_reminders_user_id_remind_at", "user_id", "remind_at"),
        Index("ix_reminders_task_id", "task_id"),
        Index("ix_reminders_schedule_item_id", "schedule_item_id"),
        Index("ix_reminders_calendar_event_id", "calendar_event_id"),
        Index("ix_reminders_class_slot_id", "class_slot_id"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    target_type: Mapped[ReminderTargetType] = mapped_column(
        enum_type(ReminderTargetType, "reminder_target_type"), nullable=False
    )
    task_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"))
    schedule_item_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("schedule_items.id", ondelete="CASCADE")
    )
    class_slot_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("class_slots.id", ondelete="CASCADE")
    )
    calendar_event_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("calendar_events.id", ondelete="CASCADE")
    )
    # The local date of the class meeting, for class_slot targets.
    class_occurrence_date: Mapped[date | None] = mapped_column(Date)
    kind: Mapped[ReminderKind] = mapped_column(
        enum_type(ReminderKind, "reminder_kind"), nullable=False
    )
    # User text; required for custom reminders.
    title: Mapped[str | None] = mapped_column(String(200))
    offset_minutes: Mapped[int | None] = mapped_column(Integer)
    anchor: Mapped[str] = mapped_column(
        String(8), nullable=False, default="start", server_default="start"
    )
    remind_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # The target time remind_at was computed from (detects later changes).
    target_at_snapshot: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recurrence_rule: Mapped[str | None] = mapped_column(String(200))
    origin: Mapped[ReminderOrigin] = mapped_column(
        enum_type(ReminderOrigin, "reminder_origin"),
        nullable=False,
        default=ReminderOrigin.USER,
        server_default=ReminderOrigin.USER.value,
    )
    delivery: Mapped[ReminderDelivery] = mapped_column(
        enum_type(ReminderDelivery, "reminder_delivery"),
        nullable=False,
        default=ReminderDelivery.TELEGRAM,
        server_default=ReminderDelivery.TELEGRAM.value,
    )
    status: Mapped[ReminderStatus] = mapped_column(
        enum_type(ReminderStatus, "reminder_status"),
        nullable=False,
        default=ReminderStatus.SCHEDULED,
        server_default=ReminderStatus.SCHEDULED.value,
    )
    notification_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("notifications.id", ondelete="SET NULL"), index=True
    )
    dedupe_key: Mapped[str] = mapped_column(String(128), nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Short error code of the last failed delivery; never message content.
    last_error: Mapped[str | None] = mapped_column(String(200))


class ReminderPreference(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """The user's default reminder offsets for one kind. A missing row means the code
    defaults (app/reminders/timing.py ``default_offsets``)."""

    __tablename__ = "reminder_preferences"
    __table_args__ = (UniqueConstraint("user_id", "kind"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[ReminderKind] = mapped_column(
        enum_type(ReminderKind, "reminder_kind"), nullable=False
    )
    # At most MAX_REMINDER_OFFSETS ints, each 0..MAX_REMINDER_OFFSET_MINUTES (validated by
    # the service; JSON shape is not checked by the database).
    offsets_minutes: Mapped[list[int]] = mapped_column(
        JSONType, nullable=False, default=list, server_default=text("'[]'")
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    # Local time whole-day offsets snap to.
    day_offset_time: Mapped[time] = mapped_column(
        Time, nullable=False, default=time(9, 0), server_default="09:00:00"
    )

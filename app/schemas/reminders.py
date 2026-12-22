"""Request/response schemas for /api/v1/reminders.

``delivery_status`` "sent_to_telegram" means Telegram accepted the message, never that the
user read it. ``delivery`` says how a scheduled reminder will actually be delivered (see
``ReminderService.delivery_label``).
"""

import uuid
from datetime import date, datetime, time
from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.models import (
    NotificationStatus,
    ReminderKind,
    ReminderOrigin,
    ReminderStatus,
    ReminderTargetType,
)
from app.models.reminders import MAX_REMINDER_OFFSET_MINUTES, MAX_REMINDER_OFFSETS

DeliveryLabelField = Literal[
    "telegram_scheduled", "google_popup", "in_app_only", "automation_not_configured"
]


class ReminderCreate(BaseModel):
    """One reminder: ``offset_minutes`` before the target, or an absolute ``remind_at``.

    Custom reminders (``target_type=custom``) need ``title`` and ``remind_at``; only they may
    repeat (``recurrence_rule``: FREQ=DAILY|WEEKLY with INTERVAL, BYDAY, UNTIL).
    """

    model_config = ConfigDict(extra="forbid")

    target_type: ReminderTargetType
    target_id: uuid.UUID | None = None
    occurrence_date: date | None = Field(
        default=None, description="For class_slot targets: the local date of that class."
    )
    kind: ReminderKind | None = Field(
        default=None, description="Defaults to the kind inferred from the target."
    )
    offset_minutes: int | None = Field(default=None, ge=0, le=MAX_REMINDER_OFFSET_MINUTES)
    remind_at: AwareDatetime | None = None
    title: str | None = Field(default=None, min_length=1, max_length=200)
    recurrence_rule: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def _one_time_source(self) -> Self:
        if (self.offset_minutes is None) == (self.remind_at is None):
            raise ValueError("give exactly one of offset_minutes or remind_at")
        if (self.target_type is ReminderTargetType.CUSTOM) != (self.target_id is None):
            raise ValueError("target_id is required unless target_type is custom")
        return self


class ReminderUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    offset_minutes: int | None = Field(default=None, ge=0, le=MAX_REMINDER_OFFSET_MINUTES)
    remind_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def _one_time_source(self) -> Self:
        if (self.offset_minutes is None) == (self.remind_at is None):
            raise ValueError("give exactly one of offset_minutes or remind_at")
        return self


class ReminderRead(BaseModel):
    id: uuid.UUID
    target_type: ReminderTargetType
    target_id: uuid.UUID | None
    occurrence_date: date | None
    kind: ReminderKind
    title: str | None
    offset_minutes: int | None
    anchor: str
    remind_at: datetime
    remind_at_local: str
    timezone: str
    target_at: datetime | None
    recurrence_rule: str | None
    origin: ReminderOrigin
    channel: str = Field(description="telegram or google_popup")
    status: ReminderStatus
    delivery_status: str = Field(
        description="scheduled, queued_for_telegram, sent_to_telegram (accepted by Telegram, "
        "not necessarily read), failed, delivery_unknown, cancelled, expired or skipped"
    )
    notification_id: uuid.UUID | None
    notification_status: NotificationStatus | None
    sent_at: datetime | None
    cancelled_at: datetime | None
    last_error: str | None
    delivery: DeliveryLabelField
    expected_delay_minutes: int | None
    duplicate: bool = False
    created_at: datetime
    updated_at: datetime


class ReminderPreferenceRead(BaseModel):
    kind: ReminderKind
    offsets_minutes: list[int]
    enabled: bool
    day_offset_time: time
    is_default: bool
    auto_created: bool


class ReminderPreferenceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    offsets_minutes: list[int] = Field(max_length=MAX_REMINDER_OFFSETS)
    enabled: bool = True
    day_offset_time: time | None = None

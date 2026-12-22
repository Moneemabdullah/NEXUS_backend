"""Request/response schemas for notifications."""

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.models import NotificationChannel, NotificationStatus, NotificationType


class NotificationRead(BaseModel):
    """One notification and its delivery state.

    ``status`` "sent" means the channel accepted the message, not that it was read.
    ``delivered_at`` stays null for Telegram (no delivery receipts for bots). The internal
    ``payload`` (e.g. button callback data) is deliberately not exposed.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    channel: NotificationChannel
    notification_type: NotificationType
    title: str
    message: str
    status: NotificationStatus
    attempts: int
    scheduled_at: datetime | None
    next_attempt_at: datetime | None
    sent_at: datetime | None
    delivered_at: datetime | None
    failed_at: datetime | None
    error_summary: str | None
    provider_message_id: str | None
    created_at: datetime
    updated_at: datetime


class NotificationTestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str | None = Field(
        default=None,
        min_length=1,
        max_length=500,
        description="Optional plain-text body (HTML is escaped). Defaults to a fixed text.",
    )

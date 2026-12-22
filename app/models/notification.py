"""Outbound notifications, channel-independent. Telegram is the only channel so far."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, JSONType, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import (
    NotificationChannel,
    NotificationStatus,
    NotificationType,
    enum_type,
)


class Notification(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One message to the user on one channel, with its delivery history.

    ``dedupe_key`` (unique per user when set) makes creation idempotent: creating the same
    notification twice returns the existing row instead of sending again.
    """

    __tablename__ = "notifications"
    __table_args__ = (
        UniqueConstraint("user_id", "dedupe_key"),
        Index("ix_notifications_user_id_created_at", "user_id", text("created_at DESC")),
        Index("ix_notifications_status_next_attempt_at", "status", "next_attempt_at"),
        # Phase 6: resolves a Telegram reply to the notification it answers.
        Index("ix_notifications_user_id_provider_message_id", "user_id", "provider_message_id"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    channel: Mapped[NotificationChannel] = mapped_column(
        enum_type(NotificationChannel, "notification_channel"), nullable=False
    )
    notification_type: Mapped[NotificationType] = mapped_column(
        enum_type(NotificationType, "notification_type"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    # Channel extras that are not secret, e.g. {"approval_id": "..."} for approval buttons.
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONType, nullable=False, default=dict, server_default=text("'{}'")
    )
    status: Mapped[NotificationStatus] = mapped_column(
        enum_type(NotificationStatus, "notification_status"),
        nullable=False,
        default=NotificationStatus.QUEUED,
        server_default=NotificationStatus.QUEUED.value,
    )
    dedupe_key: Mapped[str | None] = mapped_column(String(128))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Telegram gives no delivery receipts for bots, so this stays NULL for Telegram.
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_summary: Mapped[str | None] = mapped_column(Text)
    # Channel-side id of the sent message (Telegram message_id), for later edits.
    provider_message_id: Mapped[str | None] = mapped_column(String(64))

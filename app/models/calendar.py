from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import DataSource, EventCategory, enum_type

if TYPE_CHECKING:
    from app.models.integration import Integration
    from app.models.task import Task
    from app.models.user import User


class CalendarEvent(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "calendar_events"
    __table_args__ = (
        UniqueConstraint("user_id", "source", "external_id"),
        CheckConstraint("ends_at >= starts_at", name="time_order"),
        Index("ix_calendar_events_user_id_starts_at", "user_id", "starts_at"),
        Index("ix_calendar_events_user_id_nexus_key", "user_id", "nexus_key"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    integration_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("integrations.id", ondelete="SET NULL"), index=True
    )
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tasks.id", ondelete="SET NULL"), index=True
    )
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    location: Mapped[str | None] = mapped_column(String(300))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    is_all_day: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    source: Mapped[DataSource] = mapped_column(
        enum_type(DataSource, "calendar_event_source"),
        nullable=False,
        default=DataSource.MANUAL,
        server_default=DataSource.MANUAL.value,
    )
    external_id: Mapped[str | None] = mapped_column(String(255))
    # --- Phase 5: synced Google Calendar events -------------------------------------------
    category: Mapped[EventCategory] = mapped_column(
        enum_type(EventCategory, "event_category"),
        nullable=False,
        default=EventCategory.OTHER,
        server_default=EventCategory.OTHER.value,
    )
    # How the category was decided: "calendar" (user setting), "keyword", "default".
    category_source: Mapped[str] = mapped_column(
        String(16), nullable=False, default="default", server_default="default"
    )
    # Google event status: confirmed, tentative or cancelled.
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="confirmed", server_default="confirmed"
    )
    calendar_id: Mapped[str | None] = mapped_column(String(255))
    html_link: Mapped[str | None] = mapped_column(Text)
    timezone: Mapped[str | None] = mapped_column(String(64))
    recurring_event_id: Mapped[str | None] = mapped_column(String(255))
    external_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # --- Phase 6: controlled Calendar writes ----------------------------------------------
    # Google's etag, sent as If-Match on update/delete.
    etag: Mapped[str | None] = mapped_column(String(64))
    # True when the user organizes the event (only those may be changed by NEXUS).
    organizer_self: Mapped[bool | None] = mapped_column(Boolean)
    # extendedProperties.private.nexus_key of events NEXUS created.
    nexus_key: Mapped[str | None] = mapped_column(String(64))

    user: Mapped[User] = relationship(back_populates="calendar_events")
    integration: Mapped[Integration | None] = relationship(back_populates="calendar_events")
    task: Mapped[Task | None] = relationship()

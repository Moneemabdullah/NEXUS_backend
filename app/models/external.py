"""Phase 5: OAuth state, synchronization state, normalized external records, extracted
deadlines and the weather cache. Every user-owned row is scoped by ``user_id``."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, JSONType, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import (
    DataSource,
    DeadlineStatus,
    DeadlineVerification,
    ExternalRecordType,
    IntegrationProvider,
    enum_type,
)


class OAuthState(UUIDPrimaryKeyMixin, Base):
    """One pending OAuth authorization. Single use, short-lived. Only the SHA-256 of the
    state is stored; the PKCE verifier is encrypted."""

    __tablename__ = "oauth_states"
    __table_args__ = (Index("ix_oauth_states_user_id_created_at", "user_id", "created_at"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[IntegrationProvider] = mapped_column(
        enum_type(IntegrationProvider, "oauth_state_provider"), nullable=False
    )
    state_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    encrypted_code_verifier: Mapped[str] = mapped_column(Text, nullable=False)
    requested_scopes: Mapped[list[str]] = mapped_column(
        JSONType, nullable=False, default=list, server_default=text("'[]'")
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )


class IntegrationSyncState(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Per-resource synchronization bookkeeping, e.g. resource "calendar:<calendar id>",
    "classroom" or "gmail". ``cursor`` holds an incremental token (Calendar syncToken, Gmail
    historyId). ``lease_expires_at`` prevents two requests syncing the same resource."""

    __tablename__ = "integration_sync_states"
    __table_args__ = (UniqueConstraint("integration_id", "resource"),)

    integration_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("integrations.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    resource: Mapped[str] = mapped_column(String(300), nullable=False)
    cursor: Mapped[str | None] = mapped_column(Text)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Short, redacted error code/description of the last failure; cleared on success.
    last_error: Mapped[str | None] = mapped_column(Text)
    consecutive_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    items_synced: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    retry_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ExternalRecord(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A normalized item from an external source (Classroom course/coursework/announcement,
    Gmail message metadata). Full email bodies are never stored here."""

    __tablename__ = "external_records"
    __table_args__ = (
        UniqueConstraint("user_id", "source", "record_type", "external_id"),
        Index("ix_external_records_user_type_due", "user_id", "record_type", "due_at"),
        Index("ix_external_records_user_type_occurs", "user_id", "record_type", "occurs_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    integration_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("integrations.id", ondelete="SET NULL"), index=True
    )
    source: Mapped[DataSource] = mapped_column(
        enum_type(DataSource, "external_record_source"), nullable=False
    )
    record_type: Mapped[ExternalRecordType] = mapped_column(
        enum_type(ExternalRecordType, "external_record_type"), nullable=False
    )
    external_id: Mapped[str] = mapped_column(String(255), nullable=False)
    # E.g. the Classroom course id of a coursework item, or the Gmail thread id.
    parent_external_id: Mapped[str | None] = mapped_column(String(255))
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    # Short normalized text: coursework description / announcement text (truncated) or the
    # Gmail snippet. Never a full email body.
    summary: Mapped[str | None] = mapped_column(Text)
    url: Mapped[str | None] = mapped_column(Text)
    author: Mapped[str | None] = mapped_column(String(320))
    occurs_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # False when the source gave only a date (stored as 23:59 local on that date).
    due_has_time: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # Source state, e.g. coursework "PUBLISHED", course "ACTIVE".
    state: Mapped[str | None] = mapped_column(String(32))
    # Normalized extras: course name, submission state, labels, importance reasons, ...
    data: Mapped[dict[str, Any]] = mapped_column(
        JSONType, nullable=False, default=dict, server_default=text("'{}'")
    )
    external_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # SHA-256 of the normalized content: unchanged items are not rewritten or re-notified.
    content_hash: Mapped[str | None] = mapped_column(String(64))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ExtractedDeadline(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A deadline found in external information. VERIFIED only for explicit source due
    dates; everything else is INFERRED with a confidence below 1."""

    __tablename__ = "extracted_deadlines"
    __table_args__ = (
        UniqueConstraint("user_id", "source", "source_external_id", "extractor"),
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="confidence_range"),
        Index("ix_extracted_deadlines_user_id_due_at", "user_id", "due_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    source: Mapped[DataSource] = mapped_column(
        enum_type(DataSource, "deadline_source"), nullable=False
    )
    source_external_id: Mapped[str] = mapped_column(String(255), nullable=False)
    external_record_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("external_records.id", ondelete="CASCADE"), index=True
    )
    calendar_event_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("calendar_events.id", ondelete="CASCADE"), index=True
    )
    # e.g. "classroom_due_date", "calendar_deadline_event", "email_date_pattern".
    extractor: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    due_has_time: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    verification: Mapped[DeadlineVerification] = mapped_column(
        enum_type(DeadlineVerification, "deadline_verification"), nullable=False
    )
    status: Mapped[DeadlineStatus] = mapped_column(
        enum_type(DeadlineStatus, "deadline_status"),
        nullable=False,
        default=DeadlineStatus.OPEN,
        server_default=DeadlineStatus.OPEN.value,
    )
    extracted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    url: Mapped[str | None] = mapped_column(Text)


class WeatherCache(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Cached Open-Meteo responses (not user data). Shared across serverless instances."""

    __tablename__ = "weather_cache"

    # e.g. "forecast:<sha256 of lat,lon>:Asia/Dhaka:7" or "geocode:<sha256 of the name>";
    # never the location in plaintext (see app/integrations/weather/service.py).
    cache_key: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

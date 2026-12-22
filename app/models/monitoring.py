"""Phase 6: observed external changes (for notify-once monitoring) and daily reports."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, JSONType, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import (
    ChangeImportance,
    ChangeKind,
    ChangeNotifyStatus,
    ChangeSource,
    DailyReportStatus,
    enum_type,
)


class ExternalChange(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One observed change. The unique key (user, entity, kind, fingerprint) means the same
    change is recorded, and so notified, at most once."""

    __tablename__ = "external_changes"
    __table_args__ = (
        UniqueConstraint("user_id", "entity_key", "change_kind", "fingerprint"),
        Index("ix_external_changes_user_id_observed_at", "user_id", text("observed_at DESC")),
        Index("ix_external_changes_user_id_notify_status", "user_id", "notify_status"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    source: Mapped[ChangeSource] = mapped_column(
        enum_type(ChangeSource, "change_source"), nullable=False
    )
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    # A uuid string, "weather:<date>" or "pair:<a>:<b>".
    entity_key: Mapped[str] = mapped_column(String(255), nullable=False)
    # Polymorphic, so no foreign key; housekeeping prunes old rows.
    entity_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    change_kind: Mapped[ChangeKind] = mapped_column(
        enum_type(ChangeKind, "change_kind"), nullable=False
    )
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    importance: Mapped[ChangeImportance] = mapped_column(
        enum_type(ChangeImportance, "change_importance"),
        nullable=False,
        default=ChangeImportance.NORMAL,
        server_default=ChangeImportance.NORMAL.value,
    )
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    notify_status: Mapped[ChangeNotifyStatus] = mapped_column(
        enum_type(ChangeNotifyStatus, "change_notify_status"),
        nullable=False,
        default=ChangeNotifyStatus.PENDING,
        server_default=ChangeNotifyStatus.PENDING.value,
    )
    notification_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("notifications.id", ondelete="SET NULL"), index=True
    )
    digest_key: Mapped[str | None] = mapped_column(String(64))
    # Title <= 120 chars, local times, status, course code. Never bodies or descriptions.
    summary: Mapped[dict[str, Any]] = mapped_column(
        JSONType, nullable=False, default=dict, server_default=text("'{}'")
    )


class DailyReport(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """The deterministic report of one local day (``content`` is a ReportContent)."""

    __tablename__ = "daily_reports"
    __table_args__ = (
        UniqueConstraint("user_id", "report_date"),
        CheckConstraint(
            "planned_minutes >= 0 AND completed_minutes >= 0 AND planned_count >= 0 "
            "AND completed_count >= 0 AND partial_count >= 0 AND incomplete_count >= 0",
            name="counts_non_negative",
        ),
        Index("ix_daily_reports_user_id_report_date", "user_id", text("report_date DESC")),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    report_date: Mapped[date] = mapped_column(Date, nullable=False)
    plan_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("schedules.id", ondelete="SET NULL"), index=True
    )
    status: Mapped[DailyReportStatus] = mapped_column(
        enum_type(DailyReportStatus, "daily_report_status"),
        nullable=False,
        default=DailyReportStatus.DRAFT,
        server_default=DailyReportStatus.DRAFT.value,
    )
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    planned_minutes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    completed_minutes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    planned_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    completed_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    partial_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    incomplete_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    content: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False)
    # Optional AI paraphrase (validated); the report never depends on it.
    summary: Mapped[str | None] = mapped_column(Text)
    notification_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("notifications.id", ondelete="SET NULL"), index=True
    )

"""Phase 6: durable automation. HTTP ticks (Vercel Schedules/Cron, an external pinger)
claim due jobs through database leases; nothing runs in the background.

``automation_ticks`` is a system ledger (not user-owned). Error columns hold redacted
codes and summaries only.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, JSONType, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import (
    AutomationJobType,
    AutomationRunStatus,
    AutomationTrigger,
    enum_type,
)

TICK_STATUSES = ("running", "finished", "throttled", "duplicate")


class AutomationTick(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One authenticated call of the tick endpoint. ``external_execution_id`` is Vercel's
    ``ce-id`` (identical on duplicate deliveries), so a duplicate insert is refused."""

    __tablename__ = "automation_ticks"
    __table_args__ = (
        UniqueConstraint("trigger", "external_execution_id"),
        CheckConstraint(
            "status IN ('running', 'finished', 'throttled', 'duplicate')", name="status_values"
        ),
        Index("ix_automation_ticks_started_at", "started_at"),
    )

    trigger: Mapped[AutomationTrigger] = mapped_column(
        enum_type(AutomationTrigger, "automation_trigger"), nullable=False
    )
    external_execution_id: Mapped[str | None] = mapped_column(String(128))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="running", server_default="running"
    )
    jobs_claimed: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    jobs_succeeded: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    jobs_failed: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    budget_exhausted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )


class AutomationJob(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One recurring job of one user. A tick claims it with a conditional UPDATE of the
    lease (``lease_owner`` = tick id); ``next_run_at`` is recomputed after every run."""

    __tablename__ = "automation_jobs"
    __table_args__ = (
        UniqueConstraint("user_id", "job_type"),
        CheckConstraint("consecutive_failures >= 0", name="consecutive_failures_non_negative"),
        Index("ix_automation_jobs_enabled_next_run_at", "enabled", "next_run_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    job_type: Mapped[AutomationJobType] = mapped_column(
        enum_type(AutomationJobType, "automation_job_type"), nullable=False
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    next_run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # The occurrence being worked on (set when claimed).
    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_owner: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_status: Mapped[AutomationRunStatus | None] = mapped_column(
        enum_type(AutomationRunStatus, "automation_last_status")
    )
    last_error: Mapped[str | None] = mapped_column(String(300))
    consecutive_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    # Local ISO date of the last completed occurrence of a daily job.
    last_completed_key: Mapped[str | None] = mapped_column(String(32))
    # planning_preferences.revision the schedule was computed from.
    prefs_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    # Lower runs first.
    priority: Mapped[int] = mapped_column(SmallInteger, nullable=False)

    runs: Mapped[list[AutomationRun]] = relationship(
        back_populates="job", cascade="all, delete-orphan", passive_deletes=True
    )


class AutomationRun(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One execution of a job (history; pruned after AUTOMATION_RUN_RETENTION_DAYS)."""

    __tablename__ = "automation_runs"
    __table_args__ = (
        CheckConstraint("attempt >= 1", name="attempt_positive"),
        CheckConstraint("items >= 0", name="items_non_negative"),
        Index("ix_automation_runs_user_id_started_at", "user_id", text("started_at DESC")),
        Index("ix_automation_runs_job_id_started_at", "job_id", text("started_at DESC")),
        Index("ix_automation_runs_status_started_at", "status", "started_at"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("automation_jobs.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    job_type: Mapped[AutomationJobType] = mapped_column(
        enum_type(AutomationJobType, "automation_job_type"), nullable=False
    )
    tick_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("automation_ticks.id", ondelete="SET NULL"), index=True
    )
    trigger: Mapped[AutomationTrigger] = mapped_column(
        enum_type(AutomationTrigger, "automation_trigger"), nullable=False
    )
    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Local ISO date for daily jobs; NULL for interval jobs.
    run_key: Mapped[str | None] = mapped_column(String(32))
    attempt: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[AutomationRunStatus] = mapped_column(
        enum_type(AutomationRunStatus, "automation_run_status"),
        nullable=False,
        default=AutomationRunStatus.RUNNING,
        server_default=AutomationRunStatus.RUNNING.value,
    )
    items: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    error_code: Mapped[str | None] = mapped_column(String(64))
    # Redacted; never tokens, message bodies or document contents.
    error_summary: Mapped[str | None] = mapped_column(String(300))
    # Counts and codes only.
    details: Mapped[dict[str, Any]] = mapped_column(
        JSONType, nullable=False, default=dict, server_default=text("'{}'")
    )

    job: Mapped[AutomationJob] = relationship(back_populates="runs")

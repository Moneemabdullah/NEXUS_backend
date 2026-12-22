"""Phase 6: planning preferences and the normalized blocks of a daily plan.

The daily plan header is ``schedules`` (``app.models.schedule.Schedule``, alias
``DailyPlan``). A missing ``planning_preferences`` row means "defaults"
(``app.domain.contracts.PlanningPrefs.defaults``).
"""

from __future__ import annotations

import uuid
from datetime import datetime, time
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Time,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, JSONType, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import (
    ChangeImportance,
    PlanBlockKind,
    PlanBlockSource,
    PlanBlockStatus,
    enum_type,
)

if TYPE_CHECKING:
    from app.models.schedule import Schedule

# Server defaults of the JSON columns (also the code defaults in PlanningPrefs.defaults).
DEFAULT_BREAKS: list[dict[str, Any]] = [
    {"start": "13:00", "end": "14:00", "label": "Lunch", "weekdays": [0, 1, 2, 3, 4, 5, 6]}
]
_DEFAULT_BREAKS_SQL = (
    '\'[{"start": "13:00", "end": "14:00", "label": "Lunch", "weekdays": [0, 1, 2, 3, 4, 5, 6]}]\''
)


def _int(default: int) -> Any:
    return mapped_column(
        Integer, nullable=False, default=default, server_default=text(str(default))
    )


def _bool(default: bool) -> Any:
    value = "true" if default else "false"
    return mapped_column(Boolean, nullable=False, default=default, server_default=text(value))


def _time(default: time) -> Any:
    return mapped_column(
        Time, nullable=False, default=default, server_default=default.strftime("%H:%M:%S")
    )


class PlanningPreferences(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One row per user. Local wall times are in the user's profile timezone. ``revision``
    is bumped on every update (optimistic concurrency, and automation jobs recompute their
    next run when it changes)."""

    __tablename__ = "planning_preferences"
    __table_args__ = (
        CheckConstraint("focus_end > focus_start", name="focus_window_order"),
        CheckConstraint("buffer_minutes BETWEEN 0 AND 60", name="buffer_minutes_range"),
        CheckConstraint("break_minutes BETWEEN 5 AND 60", name="break_minutes_range"),
        CheckConstraint(
            "max_continuous_focus_minutes BETWEEN 30 AND 240",
            name="max_continuous_focus_range",
        ),
        CheckConstraint("min_block_minutes BETWEEN 15 AND 120", name="min_block_minutes_range"),
        CheckConstraint(
            "max_block_minutes >= min_block_minutes AND max_block_minutes <= 240",
            name="max_block_minutes_range",
        ),
        CheckConstraint(
            "max_focus_minutes_per_day BETWEEN 60 AND 720", name="max_focus_per_day_range"
        ),
        CheckConstraint(
            "max_task_minutes_per_day BETWEEN 15 AND 720", name="max_task_per_day_range"
        ),
        CheckConstraint("max_utilization_percent BETWEEN 30 AND 100", name="max_utilization_range"),
        CheckConstraint("planning_horizon_days BETWEEN 1 AND 14", name="horizon_range"),
        CheckConstraint(
            "default_task_minutes BETWEEN 5 AND 720", name="default_task_minutes_range"
        ),
        CheckConstraint(
            "exam_prep_default_minutes BETWEEN 15 AND 6000", name="exam_prep_minutes_range"
        ),
        CheckConstraint("exam_prep_lead_days BETWEEN 1 AND 21", name="exam_prep_lead_days_range"),
        CheckConstraint("max_proactive_per_day BETWEEN 0 AND 50", name="max_proactive_range"),
        CheckConstraint("revision >= 0", name="revision_non_negative"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    focus_start: Mapped[time] = _time(time(9, 0))
    focus_end: Mapped[time] = _time(time(21, 0))
    # {"<0-6>": {"start": "HH:MM", "end": "HH:MM"} | null}; null = no planning that day.
    weekday_overrides: Mapped[dict[str, Any]] = mapped_column(
        JSONType, nullable=False, default=dict, server_default=text("'{}'")
    )
    wake_time: Mapped[time] = _time(time(7, 0))
    sleep_time: Mapped[time] = _time(time(23, 30))
    # [{"start": "HH:MM", "end": "HH:MM", "label": str | null, "weekdays": [0..6]}]
    breaks: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONType,
        nullable=False,
        default=lambda: [dict(b) for b in DEFAULT_BREAKS],
        server_default=text(_DEFAULT_BREAKS_SQL),
    )
    personal_time: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONType, nullable=False, default=list, server_default=text("'[]'")
    )
    buffer_minutes: Mapped[int] = _int(10)
    break_minutes: Mapped[int] = _int(15)
    max_continuous_focus_minutes: Mapped[int] = _int(90)
    min_block_minutes: Mapped[int] = _int(30)
    max_block_minutes: Mapped[int] = _int(90)
    max_focus_minutes_per_day: Mapped[int] = _int(360)
    max_task_minutes_per_day: Mapped[int] = _int(180)
    max_utilization_percent: Mapped[int] = _int(75)
    planning_horizon_days: Mapped[int] = _int(7)
    default_task_minutes: Mapped[int] = _int(60)
    exam_prep_default_minutes: Mapped[int] = _int(360)
    exam_prep_lead_days: Mapped[int] = _int(5)
    exam_prep_exclude_exam_day: Mapped[bool] = _bool(True)
    morning_briefing_enabled: Mapped[bool] = _bool(True)
    morning_briefing_time: Mapped[time] = _time(time(7, 30))
    evening_checkin_enabled: Mapped[bool] = _bool(True)
    evening_checkin_time: Mapped[time] = _time(time(21, 0))
    checkin_only_when_items: Mapped[bool] = _bool(True)
    daily_report_time: Mapped[time] = _time(time(23, 30))
    daily_report_telegram: Mapped[bool] = _bool(False)
    monitoring_enabled: Mapped[bool] = _bool(True)
    monitoring_min_importance: Mapped[ChangeImportance] = mapped_column(
        enum_type(ChangeImportance, "monitoring_min_importance"),
        nullable=False,
        default=ChangeImportance.NORMAL,
        server_default=ChangeImportance.NORMAL.value,
    )
    # May cross midnight (23:00 -> 07:00), so no order CHECK.
    quiet_hours_start: Mapped[time] = _time(time(23, 0))
    quiet_hours_end: Mapped[time] = _time(time(7, 0))
    max_proactive_per_day: Mapped[int] = _int(12)
    auto_track_classroom_assignments: Mapped[bool] = _bool(True)
    revision: Mapped[int] = _int(0)


class PlanBlock(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One block of a daily plan: work on a task, or a break. Only the planner and the
    user's explicit actions write these; commitments are never stored here."""

    __tablename__ = "plan_blocks"
    __table_args__ = (
        UniqueConstraint("plan_id", "kind", "task_id", "starts_at"),
        CheckConstraint("ends_at > starts_at", name="time_order"),
        CheckConstraint("kind = 'break' OR task_id IS NOT NULL", name="task_required"),
        CheckConstraint("planned_minutes >= 0", name="planned_minutes_non_negative"),
        CheckConstraint("move_count >= 0", name="move_count_non_negative"),
        CheckConstraint(
            "actual_minutes IS NULL OR actual_minutes >= 0", name="actual_minutes_non_negative"
        ),
        Index("ix_plan_blocks_user_id_starts_at", "user_id", "starts_at"),
        Index("ix_plan_blocks_plan_id_position", "plan_id", "position"),
        Index("ix_plan_blocks_task_id", "task_id"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    plan_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("schedules.id", ondelete="CASCADE"), nullable=False
    )
    task_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"))
    schedule_item_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("schedule_items.id", ondelete="SET NULL"), index=True
    )
    kind: Mapped[PlanBlockKind] = mapped_column(
        enum_type(PlanBlockKind, "plan_block_kind"), nullable=False
    )
    status: Mapped[PlanBlockStatus] = mapped_column(
        enum_type(PlanBlockStatus, "plan_block_status"),
        nullable=False,
        default=PlanBlockStatus.PROPOSED,
        server_default=PlanBlockStatus.PROPOSED.value,
    )
    source: Mapped[PlanBlockSource] = mapped_column(
        enum_type(PlanBlockSource, "plan_block_source"),
        nullable=False,
        default=PlanBlockSource.ENGINE,
        server_default=PlanBlockSource.ENGINE.value,
    )
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    planned_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    pinned: Mapped[bool] = _bool(False)
    # Codes rendered by app/planning/explain.py, e.g. ["due_soon", "earliest_free_slot"].
    reason_codes: Mapped[list[str]] = mapped_column(
        JSONType, nullable=False, default=list, server_default=text("'[]'")
    )
    explanation: Mapped[str | None] = mapped_column(String(500))
    moved_from_starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    move_count: Mapped[int] = _int(0)
    actual_minutes: Mapped[int | None] = mapped_column(Integer)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    plan: Mapped[Schedule] = relationship(back_populates="plan_blocks")

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import DataSource, Priority, TaskCategory, TaskKind, TaskStatus, enum_type

if TYPE_CHECKING:
    from app.models.project import Project
    from app.models.user import User


class Task(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "tasks"
    __table_args__ = (
        # Idempotent import from external sources; NULL external_id (manual tasks) never collides.
        UniqueConstraint("user_id", "source", "external_id"),
        CheckConstraint(
            "scheduled_end_at IS NULL OR scheduled_start_at IS NULL "
            "OR scheduled_end_at > scheduled_start_at",
            name="scheduled_window_order",
        ),
        CheckConstraint(
            "estimated_minutes IS NULL OR estimated_minutes > 0", name="estimated_minutes_positive"
        ),
        Index("ix_tasks_user_id_status", "user_id", "status"),
        Index("ix_tasks_user_id_due_at", "user_id", "due_at"),
        Index("ix_tasks_user_id_scheduled_start_at", "user_id", "scheduled_start_at"),
        # --- Phase 6 ---
        UniqueConstraint("user_id", "dedupe_key"),
        # One materialized instance per occurrence of a recurring template.
        UniqueConstraint("recurrence_parent_id", "occurrence_date"),
        CheckConstraint("progress_percent BETWEEN 0 AND 100", name="progress_percent_range"),
        CheckConstraint("spent_minutes >= 0", name="spent_minutes_non_negative"),
        CheckConstraint("reschedule_count >= 0", name="reschedule_count_non_negative"),
        CheckConstraint(
            "is_template = false OR recurrence_rule IS NOT NULL", name="template_has_rule"
        ),
        Index("ix_tasks_user_id_kind", "user_id", "kind"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("projects.id", ondelete="SET NULL"), index=True
    )
    parent_task_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), index=True
    )
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[TaskStatus] = mapped_column(
        enum_type(TaskStatus, "task_status"),
        nullable=False,
        default=TaskStatus.TODO,
        server_default=TaskStatus.TODO.value,
    )
    priority: Mapped[Priority] = mapped_column(
        enum_type(Priority, "task_priority"),
        nullable=False,
        default=Priority.MEDIUM,
        server_default=Priority.MEDIUM.value,
    )
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    scheduled_start_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    scheduled_end_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    estimated_minutes: Mapped[int | None] = mapped_column(Integer)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source: Mapped[DataSource] = mapped_column(
        enum_type(DataSource, "task_source"),
        nullable=False,
        default=DataSource.MANUAL,
        server_default=DataSource.MANUAL.value,
    )
    external_id: Mapped[str | None] = mapped_column(String(255))
    # --- Phase 6: planning and intelligent task management --------------------------------
    kind: Mapped[TaskKind] = mapped_column(
        enum_type(TaskKind, "task_kind"),
        nullable=False,
        default=TaskKind.TASK,
        server_default=TaskKind.TASK.value,
    )
    category: Mapped[TaskCategory | None] = mapped_column(enum_type(TaskCategory, "task_category"))
    progress_percent: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default=text("0")
    )
    spent_minutes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    # Earliest start: the planner never schedules the task before this.
    not_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The first due date ever set; never overwritten (rescheduling keeps it).
    original_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Plan-block moves caused by non-completion.
    reschedule_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    last_planned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # exam_prep task -> its exam. use_alter breaks the FK cycle tasks -> schedule_items ->
    # calendar_events -> tasks for metadata sorting (create_all, drop_all, TRUNCATE order).
    schedule_item_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("schedule_items.id", ondelete="SET NULL", use_alter=True), index=True
    )
    # assignment task -> its Classroom coursework.
    external_record_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("external_records.id", ondelete="SET NULL"), index=True
    )
    # Idempotent natural-language creation (see TaskService.dedupe_key).
    dedupe_key: Mapped[str | None] = mapped_column(String(64))
    # A recurring series row: never planned, listed or flagged overdue itself.
    is_template: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # RRULE subset (FREQ=DAILY|WEEKLY; INTERVAL; BYDAY; UNTIL; COUNT).
    recurrence_rule: Mapped[str | None] = mapped_column(String(200))
    # Instance -> its template.
    recurrence_parent_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tasks.id", ondelete="SET NULL")
    )
    occurrence_date: Mapped[date | None] = mapped_column(Date)

    user: Mapped[User] = relationship(back_populates="tasks")
    project: Mapped[Project | None] = relationship(back_populates="tasks")
    parent_task: Mapped[Task | None] = relationship(
        back_populates="subtasks", remote_side="Task.id", foreign_keys=[parent_task_id]
    )
    subtasks: Mapped[list[Task]] = relationship(
        back_populates="parent_task",
        cascade="all, delete-orphan",
        passive_deletes=True,
        foreign_keys=[parent_task_id],
    )


class TaskDependency(UUIDPrimaryKeyMixin, Base):
    """``task_id`` cannot start before ``depends_on_task_id`` is done. Cycles are refused by
    the task service (append-only rows: no updated_at)."""

    __tablename__ = "task_dependencies"
    __table_args__ = (
        UniqueConstraint("task_id", "depends_on_task_id"),
        CheckConstraint("task_id <> depends_on_task_id", name="not_self"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    task_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    depends_on_task_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

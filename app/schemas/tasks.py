"""Request and response models of the tasks API (/api/v1/tasks)."""

import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.models import DataSource, Priority, TaskCategory, TaskKind, TaskStatus
from app.schemas.planning import PlanWarningRead
from app.tasks.service import MAX_BREAKDOWN_STEPS, MAX_DEPENDS_ON


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TaskCreate(_Body):
    title: str = Field(min_length=1, max_length=300)
    description: str | None = Field(default=None, max_length=5000)
    kind: TaskKind = TaskKind.TASK
    category: TaskCategory | None = None
    priority: Priority = Priority.MEDIUM
    due_at: AwareDatetime | None = None
    estimated_minutes: int | None = Field(default=None, gt=0, le=24 * 60)
    not_before: AwareDatetime | None = None
    project_id: uuid.UUID | None = None
    parent_task_id: uuid.UUID | None = None
    schedule_item_id: uuid.UUID | None = None
    external_record_id: uuid.UUID | None = None
    recurrence_rule: str | None = Field(
        default=None,
        max_length=200,
        description="FREQ=DAILY|WEEKLY; INTERVAL; BYDAY; UNTIL=YYYYMMDD or COUNT.",
    )
    depends_on: list[uuid.UUID] = Field(default_factory=list, max_length=MAX_DEPENDS_ON)


class TaskUpdate(_Body):
    """Only the fields present in the body change; null clears a nullable field."""

    title: str | None = Field(default=None, min_length=1, max_length=300)
    description: str | None = Field(default=None, max_length=5000)
    kind: TaskKind | None = None
    category: TaskCategory | None = None
    priority: Priority | None = None
    status: TaskStatus | None = None
    due_at: AwareDatetime | None = None
    estimated_minutes: int | None = Field(default=None, gt=0, le=24 * 60)
    not_before: AwareDatetime | None = None


class TaskProgress(_Body):
    progress_percent: int | None = Field(default=None, ge=0, le=100)
    spent_minutes_delta: int | None = Field(default=None, ge=-24 * 60, le=24 * 60)


class DependencyCreate(_Body):
    depends_on_task_id: uuid.UUID


class DependencyRead(BaseModel):
    task_id: uuid.UUID
    depends_on_task_id: uuid.UUID
    created: bool


class BreakdownStep(_Body):
    title: str = Field(min_length=1, max_length=200)
    estimated_minutes: int | None = Field(default=None, gt=0, le=24 * 60)


class BreakdownRequest(_Body):
    steps: list[BreakdownStep] = Field(min_length=1, max_length=MAX_BREAKDOWN_STEPS)
    sequential: bool = True


class CarryOverRequest(_Body):
    from_date: date | None = None
    to: Literal["tomorrow", "next_free"] = "tomorrow"


class CarryOverRead(BaseModel):
    """What ``POST /tasks/reschedule-unfinished`` carried. Due dates never change."""

    from_date: date
    to: Literal["tomorrow", "next_free"]
    carried_block_ids: list[uuid.UUID]
    task_ids: list[uuid.UUID]
    plan_changed: bool | None = Field(
        default=None, description="None when nothing was carried (no regeneration ran)"
    )
    plan_ids: list[uuid.UUID] = Field(default_factory=list)
    warnings: list[PlanWarningRead] = Field(default_factory=list)
    due_dates_changed: Literal[False] = False


class TaskRead(BaseModel):
    id: uuid.UUID
    title: str
    description: str | None
    status: TaskStatus
    priority: Priority
    kind: TaskKind
    category: TaskCategory | None
    source: DataSource
    due_at: datetime | None
    original_due_at: datetime | None
    overdue: bool
    not_before: datetime | None
    estimated_minutes: int | None
    progress_percent: int
    spent_minutes: int
    remaining_minutes: int
    estimate_assumed: bool
    project_id: uuid.UUID | None
    parent_task_id: uuid.UUID | None
    schedule_item_id: uuid.UUID | None
    external_record_id: uuid.UUID | None
    is_template: bool
    recurrence_rule: str | None
    recurrence_parent_id: uuid.UUID | None
    occurrence_date: date | None
    reschedule_count: int
    completed_at: datetime | None
    created_at: datetime
    updated_at: datetime


class TaskCreated(TaskRead):
    duplicate: bool = False


class TaskDetail(TaskRead):
    depends_on: list[uuid.UUID]
    subtasks: list[TaskRead]

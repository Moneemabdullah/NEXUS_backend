"""Phase 6 task tools: update, progress, dependencies, breakdown and search.

``create_task``, ``list_tasks``, ``update_task_status`` and ``reschedule_task`` stay in
builtin.py (same names, extended arguments); all of them go through ``TaskService``. Every
query is scoped to ``ctx.user_id``; another user's task is simply "not found".
"""

import uuid
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.agent.tools.base import PermissionLevel, ToolContext, ToolSpec
from app.agent.tools.builtin import task_payload, task_payloads, task_service, tool_error
from app.domain.contracts import StepSpec
from app.models import Priority, TaskCategory, TaskKind, TaskStatus
from app.tasks.service import MAX_BREAKDOWN_STEPS, TaskServiceError


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- update_task ----------------------------------------------------------------------------


class UpdateTaskArgs(_Args):
    task_id: uuid.UUID
    title: str | None = Field(default=None, min_length=1, max_length=300)
    description: str | None = Field(default=None, max_length=5000)
    priority: Priority | None = None
    due_at: AwareDatetime | None = Field(
        default=None,
        description="New due date-time (ISO 8601 with offset); pass null explicitly to clear.",
    )
    estimated_minutes: int | None = Field(default=None, gt=0, le=24 * 60)
    category: TaskCategory | None = None
    kind: TaskKind | None = None
    not_before: AwareDatetime | None = Field(
        default=None, description="Earliest start; pass null explicitly to clear."
    )


# Fields that may be cleared by an explicit null; the others ignore null.
_NULLABLE = frozenset({"description", "due_at", "estimated_minutes", "category", "not_before"})


async def update_task(ctx: ToolContext, args: UpdateTaskArgs) -> dict[str, Any]:
    patch: dict[str, Any] = {}
    for name in args.model_fields_set - {"task_id"}:
        value = getattr(args, name)
        if value is None and name not in _NULLABLE:
            continue
        patch[name] = value
    service = task_service(ctx)
    try:
        before = await service.get(args.task_id)
        previous_due = before.due_at.isoformat() if before.due_at else None
        task = await service.update(args.task_id, **patch)
    except TaskServiceError as exc:
        raise tool_error(exc) from None
    return {
        "updated": True,
        "changed_fields": sorted(patch),
        "previous_due_at": previous_due,
        "task": await task_payload(service, task),
    }


# --- record_task_progress -------------------------------------------------------------------


class RecordTaskProgressArgs(_Args):
    task_id: uuid.UUID
    progress_percent: int | None = Field(
        default=None, ge=0, le=100, description="Overall progress now (100 completes it)."
    )
    spent_minutes: int | None = Field(
        default=None,
        ge=1,
        le=24 * 60,
        description="Minutes just spent on it; added to the total spent so far.",
    )
    note: str | None = Field(default=None, max_length=300)


async def record_task_progress(ctx: ToolContext, args: RecordTaskProgressArgs) -> dict[str, Any]:
    service = task_service(ctx)
    try:
        task = await service.record_progress(
            args.task_id,
            progress_percent=args.progress_percent,
            spent_minutes_delta=args.spent_minutes,
        )
    except TaskServiceError as exc:
        raise tool_error(exc) from None
    return {"updated": True, "task": await task_payload(service, task)}


# --- dependencies ---------------------------------------------------------------------------


class TaskDependencyArgs(_Args):
    task_id: uuid.UUID = Field(description="The task that has to wait.")
    depends_on_task_id: uuid.UUID = Field(description="The task that must be done first.")


async def add_task_dependency(ctx: ToolContext, args: TaskDependencyArgs) -> dict[str, Any]:
    service = task_service(ctx)
    try:
        _, created = await service.add_dependency(args.task_id, args.depends_on_task_id)
    except TaskServiceError as exc:
        raise tool_error(exc) from None
    return {
        "added": created,
        "already_existed": not created,
        "task_id": str(args.task_id),
        "depends_on_task_id": str(args.depends_on_task_id),
    }


async def remove_task_dependency(ctx: ToolContext, args: TaskDependencyArgs) -> dict[str, Any]:
    service = task_service(ctx)
    try:
        removed = await service.remove_dependency(args.task_id, args.depends_on_task_id)
    except TaskServiceError as exc:
        raise tool_error(exc) from None
    return {
        "removed": removed,
        "task_id": str(args.task_id),
        "depends_on_task_id": str(args.depends_on_task_id),
    }


# --- break_down_task ------------------------------------------------------------------------


class StepArgs(_Args):
    title: str = Field(min_length=1, max_length=200)
    estimated_minutes: int | None = Field(default=None, gt=0, le=24 * 60)


class BreakDownTaskArgs(_Args):
    task_id: uuid.UUID
    steps: list[StepArgs] = Field(min_length=1, max_length=MAX_BREAKDOWN_STEPS)
    sequential: bool = Field(
        default=True, description="Each step waits for the previous one to be done."
    )


async def break_down_task(ctx: ToolContext, args: BreakDownTaskArgs) -> dict[str, Any]:
    service = task_service(ctx)
    try:
        subtasks = await service.break_down(
            args.task_id,
            [StepSpec(s.title, s.estimated_minutes) for s in args.steps],
            sequential=args.sequential,
        )
    except TaskServiceError as exc:
        raise tool_error(exc) from None
    return {
        "parent_task_id": str(args.task_id),
        "count": len(subtasks),
        "sequential": args.sequential,
        "subtasks": await task_payloads(service, subtasks),
    }


# --- find_tasks -----------------------------------------------------------------------------


class FindTasksArgs(_Args):
    query: str | None = Field(default=None, max_length=100, description="Words in the title.")
    kind: TaskKind | None = None
    status: TaskStatus | None = None
    due_before: AwareDatetime | None = None
    overdue: bool = False
    limit: int = Field(default=10, ge=1, le=10)


async def find_tasks(ctx: ToolContext, args: FindTasksArgs) -> dict[str, Any]:
    service = task_service(ctx)
    tasks = await service.search(
        args.query,
        kind=args.kind,
        status=args.status,
        due_before=args.due_before,
        overdue=args.overdue,
        limit=args.limit,
    )
    rows = await task_payloads(service, tasks)
    keep = (
        "id",
        "title",
        "status",
        "kind",
        "priority",
        "due_at",
        "overdue",
        "progress_percent",
        "remaining_minutes",
        "parent_task_id",
    )
    return {"count": len(rows), "tasks": [{k: row[k] for k in keep} for row in rows]}


# --- registry -------------------------------------------------------------------------------

TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="update_task",
        description=(
            "Change a task's title, description, priority, due date, estimate, category, kind "
            "or earliest start. Only the fields you pass change. original_due_at keeps the "
            "first due date. Classroom assignments keep Classroom's due date."
        ),
        args_model=UpdateTaskArgs,
        handler=update_task,
        permission=PermissionLevel.WRITE,
        access="write",
        returns_untrusted=True,
        action_label="Update a task",
    ),
    ToolSpec(
        name="record_task_progress",
        description=(
            "Record partial progress on a task: overall percent and/or minutes just spent. "
            "100% completes it. Use when the user says they did part of a task."
        ),
        args_model=RecordTaskProgressArgs,
        handler=record_task_progress,
        permission=PermissionLevel.WRITE,
        access="write",
        returns_untrusted=True,
        action_label="Record task progress",
    ),
    ToolSpec(
        name="add_task_dependency",
        description=(
            "Make one task wait for another (task_id cannot start before depends_on_task_id "
            "is done). Circular dependencies are refused."
        ),
        args_model=TaskDependencyArgs,
        handler=add_task_dependency,
        permission=PermissionLevel.WRITE,
        access="write",
        action_label="Add a task dependency",
    ),
    ToolSpec(
        name="remove_task_dependency",
        description="Remove a dependency between two tasks.",
        args_model=TaskDependencyArgs,
        handler=remove_task_dependency,
        permission=PermissionLevel.WRITE,
        access="write",
        action_label="Remove a task dependency",
    ),
    ToolSpec(
        name="break_down_task",
        description=(
            "Split a task into up to 12 subtasks (steps). Sequential steps each wait for the "
            "previous one. Repeating the same breakdown does not duplicate subtasks."
        ),
        args_model=BreakDownTaskArgs,
        handler=break_down_task,
        permission=PermissionLevel.WRITE,
        access="write",
        action_label="Break a task into steps",
    ),
    ToolSpec(
        name="find_tasks",
        description=(
            "Find tasks by words in the title, kind, status, due-before or overdue (at most 10, "
            "with ids). Use it to resolve 'that task' before updating it."
        ),
        args_model=FindTasksArgs,
        handler=find_tasks,
        permission=PermissionLevel.READ,
        access="read",
        returns_untrusted=True,
        action_label="Find tasks",
    ),
)

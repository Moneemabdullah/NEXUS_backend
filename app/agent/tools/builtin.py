"""The built-in database-backed tools. Every query is scoped to ``ctx.user_id``."""

import uuid
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from app.agent.tools.base import PermissionLevel, ToolContext, ToolError, ToolSpec
from app.agent.tools.registry import ToolRegistry
from app.models import Priority, Project, Task, TaskStatus, User, UserProfile


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _task_dict(task: Task) -> dict[str, Any]:
    return {
        "id": str(task.id),
        "title": task.title,
        "description": task.description,
        "status": task.status.value,
        "priority": task.priority.value,
        "due_at": _iso(task.due_at),
        "estimated_minutes": task.estimated_minutes,
        "project_id": str(task.project_id) if task.project_id else None,
        "completed_at": _iso(task.completed_at),
        "created_at": _iso(task.created_at),
    }


# --- get_current_datetime -----------------------------------------------------------------


class CurrentDatetimeArgs(_Args):
    timezone: str | None = Field(
        default=None,
        description="Optional IANA timezone, e.g. 'Asia/Dhaka'. Defaults to the user's timezone.",
        max_length=64,
    )

    @field_validator("timezone")
    @classmethod
    def _known(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError):
                raise ValueError("unknown IANA timezone") from None
        return value


async def get_current_datetime(ctx: ToolContext, args: CurrentDatetimeArgs) -> dict[str, Any]:
    tz_name = args.timezone or ctx.timezone
    local = ctx.now().astimezone(ZoneInfo(tz_name))
    return {
        "timezone": tz_name,
        "iso": local.isoformat(timespec="seconds"),
        "date": local.date().isoformat(),
        "time": local.strftime("%H:%M"),
        "weekday": local.strftime("%A"),
        "utc_offset": local.strftime("%z"),
    }


# --- get_user_profile ---------------------------------------------------------------------


class NoArgs(_Args):
    pass


async def get_user_profile(ctx: ToolContext, args: NoArgs) -> dict[str, Any]:
    user = await ctx.session.get(User, ctx.user_id)
    if user is None:
        raise ToolError("User not found.")
    profile = await ctx.session.scalar(
        select(UserProfile).where(UserProfile.user_id == ctx.user_id)
    )
    return {
        "display_name": user.display_name,
        "email": user.email,
        "profile": None
        if profile is None
        else {
            "timezone": profile.timezone,
            "locale": profile.locale,
            "workday_start": profile.workday_start.isoformat(timespec="minutes"),
            "workday_end": profile.workday_end.isoformat(timespec="minutes"),
            "autonomy_level": profile.autonomy_level.value,
        },
        "note": None if profile is not None else "No profile has been set up yet.",
    }


# --- create_task --------------------------------------------------------------------------


class CreateTaskArgs(_Args):
    title: str = Field(min_length=1, max_length=300)
    description: str | None = Field(default=None, max_length=5000)
    priority: Priority = Priority.MEDIUM
    due_at: AwareDatetime | None = Field(
        default=None, description="Due date-time in ISO 8601 with a UTC offset."
    )
    estimated_minutes: int | None = Field(default=None, gt=0, le=24 * 60)
    project_id: uuid.UUID | None = None


async def create_task(ctx: ToolContext, args: CreateTaskArgs) -> dict[str, Any]:
    if args.project_id is not None:
        owned = await ctx.session.scalar(
            select(Project.id).where(Project.id == args.project_id, Project.user_id == ctx.user_id)
        )
        if owned is None:
            raise ToolError("Project not found.")
    task = Task(
        user_id=ctx.user_id,
        title=args.title.strip(),
        description=args.description,
        priority=args.priority,
        due_at=args.due_at,
        estimated_minutes=args.estimated_minutes,
        project_id=args.project_id,
    )
    ctx.session.add(task)
    await ctx.session.flush()
    await ctx.session.refresh(task)
    return {"created": True, "task": _task_dict(task)}


# --- list_tasks ---------------------------------------------------------------------------


PENDING_TASK_STATUSES = (TaskStatus.TODO, TaskStatus.IN_PROGRESS, TaskStatus.BLOCKED)


class ListTasksArgs(_Args):
    status: TaskStatus | None = Field(default=None, description="Filter by status.")
    pending: bool = Field(
        default=False,
        description="Only unfinished tasks (todo, in_progress, blocked). Ignored if status is set.",
    )
    limit: int = Field(default=20, ge=1, le=50)


async def list_tasks(ctx: ToolContext, args: ListTasksArgs) -> dict[str, Any]:
    query = select(Task).where(Task.user_id == ctx.user_id)
    if args.status is not None:
        query = query.where(Task.status == args.status)
    elif args.pending:
        query = query.where(Task.status.in_(PENDING_TASK_STATUSES))
    query = query.order_by(Task.due_at.asc().nulls_last(), Task.created_at.desc()).limit(args.limit)
    tasks = (await ctx.session.scalars(query)).all()
    return {"count": len(tasks), "tasks": [_task_dict(t) for t in tasks]}


# --- update_task_status -------------------------------------------------------------------


class UpdateTaskStatusArgs(_Args):
    task_id: uuid.UUID
    status: TaskStatus


async def update_task_status(ctx: ToolContext, args: UpdateTaskStatusArgs) -> dict[str, Any]:
    task = await ctx.session.scalar(
        select(Task).where(Task.id == args.task_id, Task.user_id == ctx.user_id)
    )
    if task is None:  # also the answer for another user's task: no existence leak
        raise ToolError("Task not found.")
    previous = task.status
    task.status = args.status
    if args.status == TaskStatus.DONE and task.completed_at is None:
        task.completed_at = ctx.now()
    elif args.status != TaskStatus.DONE:
        task.completed_at = None
    await ctx.session.flush()
    await ctx.session.refresh(task)
    return {"updated": True, "previous_status": previous.value, "task": _task_dict(task)}


# --- reschedule_task ----------------------------------------------------------------------


class RescheduleTaskArgs(_Args):
    task_id: uuid.UUID
    due_at: AwareDatetime | None = Field(
        description="New due date-time in ISO 8601 with a UTC offset, or null to clear it."
    )


async def reschedule_task(ctx: ToolContext, args: RescheduleTaskArgs) -> dict[str, Any]:
    task = await ctx.session.scalar(
        select(Task).where(Task.id == args.task_id, Task.user_id == ctx.user_id)
    )
    if task is None:  # also the answer for another user's task: no existence leak
        raise ToolError("Task not found.")
    previous = _iso(task.due_at)
    task.due_at = args.due_at
    await ctx.session.flush()
    await ctx.session.refresh(task)
    return {"updated": True, "previous_due_at": previous, "task": _task_dict(task)}


# --- registry -----------------------------------------------------------------------------

BUILTIN_TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="get_current_datetime",
        description="Get the current date and time in the user's timezone (or a given one).",
        args_model=CurrentDatetimeArgs,
        handler=get_current_datetime,
        permission=PermissionLevel.READ,
        access="read",
        timeout_seconds=2,
        action_label="Read the current date and time",
    ),
    ToolSpec(
        name="get_user_profile",
        description="Get the user's basic profile: name, email, timezone and working hours.",
        args_model=NoArgs,
        handler=get_user_profile,
        permission=PermissionLevel.READ,
        access="read",
        action_label="Read your profile",
    ),
    ToolSpec(
        name="create_task",
        description="Create a task for the user. Only call this when the user asked for it.",
        args_model=CreateTaskArgs,
        handler=create_task,
        permission=PermissionLevel.WRITE,
        access="write",
        action_label="Create a task",
    ),
    ToolSpec(
        name="list_tasks",
        description="List the user's tasks, soonest due first, optionally filtered by status.",
        args_model=ListTasksArgs,
        handler=list_tasks,
        permission=PermissionLevel.READ,
        access="read",
        action_label="List your tasks",
    ),
    ToolSpec(
        name="update_task_status",
        description="Change the status of one of the user's tasks (use list_tasks to find ids).",
        args_model=UpdateTaskStatusArgs,
        handler=update_task_status,
        permission=PermissionLevel.WRITE,
        access="write",
        action_label="Update a task's status",
    ),
    ToolSpec(
        name="reschedule_task",
        description="Change or clear the due date of one of the user's tasks.",
        args_model=RescheduleTaskArgs,
        handler=reschedule_task,
        permission=PermissionLevel.WRITE,
        access="write",
        action_label="Reschedule a task",
    ),
)


def build_default_registry() -> ToolRegistry:
    """Built-in tools plus the read-only integration tools (Google, weather, daily context)."""
    from app.agent.tools.integrations import INTEGRATION_TOOLS

    return ToolRegistry((*BUILTIN_TOOLS, *INTEGRATION_TOOLS))

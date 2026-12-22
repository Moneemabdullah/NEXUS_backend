"""The built-in database-backed tools. Every query is scoped to ``ctx.user_id``."""

import uuid
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from app.agent.tools.base import PermissionLevel, ToolContext, ToolError, ToolSpec
from app.agent.tools.registry import ToolRegistry
from app.domain.contracts import PlanningPrefs, TaskCreate
from app.models import (
    DataSource,
    Priority,
    Task,
    TaskCategory,
    TaskKind,
    TaskStatus,
    User,
    UserProfile,
)
from app.tasks.service import MAX_DEPENDS_ON, PENDING_STATUSES, TaskService, TaskServiceError


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _task_dict(task: Task, *, prefs: PlanningPrefs, overdue: bool) -> dict[str, Any]:
    remaining, assumed = TaskService.remaining_minutes(task, prefs)
    return {
        "id": str(task.id),
        "title": task.title,
        "description": task.description,
        "status": task.status.value,
        "priority": task.priority.value,
        "kind": task.kind.value,
        "category": task.category.value if task.category else None,
        "due_at": _iso(task.due_at),
        "original_due_at": _iso(task.original_due_at),
        "overdue": overdue,
        "not_before": _iso(task.not_before),
        "estimated_minutes": task.estimated_minutes,
        "progress_percent": task.progress_percent,
        "spent_minutes": task.spent_minutes,
        "remaining_minutes": remaining,
        "estimate_assumed": assumed,
        "project_id": str(task.project_id) if task.project_id else None,
        "parent_task_id": str(task.parent_task_id) if task.parent_task_id else None,
        "schedule_item_id": str(task.schedule_item_id) if task.schedule_item_id else None,
        "external_record_id": str(task.external_record_id) if task.external_record_id else None,
        "source": task.source.value,
        "is_template": task.is_template,
        "recurrence_rule": task.recurrence_rule,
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


# --- tasks: shared helpers -----------------------------------------------------------------


def task_service(ctx: ToolContext) -> TaskService:
    """The task service for this call: the caller's user, clock and timezone. Tools never
    commit; the turn's savepoint does."""
    return TaskService(ctx.session, ctx.settings, ctx.user_id, now=ctx.now, timezone=ctx.timezone)


async def task_payload(service: TaskService, task: Task) -> dict[str, Any]:
    return _task_dict(task, prefs=await service.prefs(), overdue=service.is_overdue(task))


async def task_payloads(service: TaskService, tasks: list[Task]) -> list[dict[str, Any]]:
    prefs = await service.prefs()
    return [_task_dict(t, prefs=prefs, overdue=service.is_overdue(t)) for t in tasks]


def tool_error(exc: TaskServiceError) -> ToolError:
    return ToolError(exc.message)


# --- create_task --------------------------------------------------------------------------


class CreateTaskArgs(_Args):
    title: str = Field(min_length=1, max_length=300)
    description: str | None = Field(default=None, max_length=5000)
    priority: Priority = Priority.MEDIUM
    due_at: AwareDatetime | None = Field(
        default=None, description="Due date-time in ISO 8601 with a UTC offset."
    )
    estimated_minutes: int | None = Field(
        default=None, gt=0, le=24 * 60, description="The user's estimate; never invent one."
    )
    project_id: uuid.UUID | None = None
    kind: TaskKind = Field(
        default=TaskKind.TASK,
        description="task, assignment, exam_prep (link schedule_item_id to the exam), "
        "preparation, personal or work.",
    )
    category: TaskCategory | None = None
    not_before: AwareDatetime | None = Field(
        default=None, description="Earliest start (ISO 8601 with offset)."
    )
    schedule_item_id: uuid.UUID | None = Field(
        default=None, description="The exam or event this task prepares for."
    )
    external_record_id: uuid.UUID | None = Field(
        default=None, description="A Classroom coursework id (from the Classroom tools)."
    )
    parent_task_id: uuid.UUID | None = None
    recurrence_rule: str | None = Field(
        default=None,
        max_length=200,
        description="Makes a repeating task. RRULE subset: FREQ=DAILY|WEEKLY; INTERVAL; "
        "BYDAY=MO,WE,...; UNTIL=YYYYMMDD or COUNT. due_at sets the first occurrence and time.",
    )
    depends_on: list[uuid.UUID] = Field(
        default_factory=list,
        max_length=MAX_DEPENDS_ON,
        description="Tasks that must be done before this one.",
    )


async def create_task(ctx: ToolContext, args: CreateTaskArgs) -> dict[str, Any]:
    service = task_service(ctx)
    try:
        outcome = await service.create(
            TaskCreate(
                title=args.title,
                description=args.description,
                kind=args.kind,
                category=args.category,
                priority=args.priority,
                due_at=args.due_at,
                estimated_minutes=args.estimated_minutes,
                not_before=args.not_before,
                project_id=args.project_id,
                parent_task_id=args.parent_task_id,
                schedule_item_id=args.schedule_item_id,
                external_record_id=args.external_record_id,
                recurrence_rule=args.recurrence_rule,
                depends_on=tuple(args.depends_on),
                source=DataSource.AGENT,
            )
        )
    except TaskServiceError as exc:
        raise tool_error(exc) from None
    result: dict[str, Any] = {
        "created": outcome.created,
        "task": await task_payload(service, outcome.task),
    }
    if not outcome.created:
        result["duplicate"] = True
        result["note"] = "This task already exists; nothing new was created."
    return result


# --- list_tasks ---------------------------------------------------------------------------


PENDING_TASK_STATUSES = PENDING_STATUSES


class ListTasksArgs(_Args):
    status: TaskStatus | None = Field(default=None, description="Filter by status.")
    pending: bool = Field(
        default=False,
        description="Only unfinished tasks (todo, in_progress, blocked). Ignored if status is set.",
    )
    overdue: bool = Field(default=False, description="Only unfinished tasks past their due.")
    kind: TaskKind | None = Field(default=None, description="Filter by kind.")
    limit: int = Field(default=20, ge=1, le=50)


async def list_tasks(ctx: ToolContext, args: ListTasksArgs) -> dict[str, Any]:
    service = task_service(ctx)
    tasks, _ = await service.list_page(
        status=args.status,
        pending=args.pending,
        overdue=args.overdue,
        kind=args.kind,
        limit=args.limit,
    )
    return {"count": len(tasks), "tasks": await task_payloads(service, tasks)}


# --- update_task_status -------------------------------------------------------------------


class UpdateTaskStatusArgs(_Args):
    task_id: uuid.UUID
    status: TaskStatus


async def update_task_status(ctx: ToolContext, args: UpdateTaskStatusArgs) -> dict[str, Any]:
    service = task_service(ctx)
    try:
        previous = (await service.get(args.task_id)).status
        task = await service.set_status(args.task_id, args.status)
    except TaskServiceError as exc:
        raise tool_error(exc) from None
    return {
        "updated": True,
        "previous_status": previous.value,
        "task": await task_payload(service, task),
    }


# --- reschedule_task ----------------------------------------------------------------------


class RescheduleTaskArgs(_Args):
    task_id: uuid.UUID
    due_at: AwareDatetime | None = Field(
        description="New due date-time in ISO 8601 with a UTC offset, or null to clear it."
    )


async def reschedule_task(ctx: ToolContext, args: RescheduleTaskArgs) -> dict[str, Any]:
    service = task_service(ctx)
    try:
        current = await service.get(args.task_id)
        previous = _iso(current.due_at)
        task = await service.reschedule(args.task_id, args.due_at)
    except TaskServiceError as exc:
        raise tool_error(exc) from None
    return {"updated": True, "previous_due_at": previous, "task": await task_payload(service, task)}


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
        description=(
            "Create a task for the user. Only call this when the user asked for it. "
            "Idempotent: asking twice returns the existing task with duplicate=true. Ask for "
            "a missing essential (e.g. the exam for exam prep) instead of guessing."
        ),
        args_model=CreateTaskArgs,
        handler=create_task,
        permission=PermissionLevel.WRITE,
        access="write",
        action_label="Create a task",
    ),
    ToolSpec(
        name="list_tasks",
        description=(
            "List the user's tasks, soonest due first, optionally filtered by status, kind or "
            "overdue. Each task shows progress and remaining minutes."
        ),
        args_model=ListTasksArgs,
        handler=list_tasks,
        permission=PermissionLevel.READ,
        access="read",
        returns_untrusted=True,
        action_label="List your tasks",
    ),
    ToolSpec(
        name="update_task_status",
        description=(
            "Change the status of one of the user's tasks (use list_tasks or find_tasks to "
            "find ids). Done sets progress to 100% and cancels its pending reminders."
        ),
        args_model=UpdateTaskStatusArgs,
        handler=update_task_status,
        permission=PermissionLevel.WRITE,
        access="write",
        returns_untrusted=True,
        action_label="Update a task's status",
    ),
    ToolSpec(
        name="reschedule_task",
        description=(
            "Change or clear the due date of one of the user's tasks. The first due date is "
            "kept as original_due_at. Classroom assignments keep Classroom's due date."
        ),
        args_model=RescheduleTaskArgs,
        handler=reschedule_task,
        permission=PermissionLevel.WRITE,
        access="write",
        returns_untrusted=True,
        action_label="Reschedule a task",
    ),
)


def build_default_registry() -> ToolRegistry:
    """Built-in tools, the read-only integration tools (Google, weather, daily context) and
    the Phase 6 tool modules (each exposes ``TOOLS``). Imported lazily so importing this
    module stays cheap and free of import cycles with the services those tools use."""
    from app.agent.tools import (
        calendar_write,
        checkin,
        documents,
        planning,
        reminders,
        scheduling,
        tasks,
    )
    from app.agent.tools.integrations import INTEGRATION_TOOLS

    return ToolRegistry(
        (
            *BUILTIN_TOOLS,
            *INTEGRATION_TOOLS,
            *scheduling.TOOLS,
            *calendar_write.TOOLS,
            *documents.TOOLS,
            *tasks.TOOLS,
            *planning.TOOLS,
            *reminders.TOOLS,
            *checkin.TOOLS,
        )
    )

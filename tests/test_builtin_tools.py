"""Built-in agent tools against SQLite and (with $TEST_DATABASE_URL) PostgreSQL.

Handlers are called directly with validated argument models; every tool must scope its
queries to ``ctx.user_id``.
"""

import uuid
from datetime import UTC, datetime, time, timedelta
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.tools.base import ToolContext, ToolError
from app.agent.tools.builtin import (
    BUILTIN_TOOLS,
    CreateTaskArgs,
    CurrentDatetimeArgs,
    ListTasksArgs,
    NoArgs,
    RescheduleTaskArgs,
    UpdateTaskStatusArgs,
    build_default_registry,
    create_task,
    get_current_datetime,
    get_user_profile,
    list_tasks,
    reschedule_task,
    update_task_status,
)
from app.agent.tools.registry import ArgumentValidationError
from app.models import AutonomyLevel, Priority, Project, Task, TaskStatus, User, UserProfile
from tests.conftest import make_settings

FIXED_NOW = datetime(2026, 12, 22, 18, 30, 15, tzinfo=UTC)  # 00:30:15 next day in Dhaka


def _ctx(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    timezone: str = "Asia/Dhaka",
    now: datetime = FIXED_NOW,
) -> ToolContext:
    return ToolContext(
        session=session,
        user_id=user_id,
        settings=make_settings(),
        timezone=timezone,
        now=lambda: now,
    )


async def _user(session: AsyncSession, email: str = "ada@example.com", **kw: Any) -> User:
    user = User(email=email, **kw)
    session.add(user)
    await session.flush()
    return user


async def _task(session: AsyncSession, user: User, title: str = "t", **kw: Any) -> Task:
    task = Task(user_id=user.id, title=title, **kw)
    session.add(task)
    await session.flush()
    return task


def _as_utc(value: str | None) -> datetime | None:
    """SQLite returns naive UTC datetimes; PostgreSQL returns aware ones."""
    if value is None:
        return None
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


# --- registry wiring -----------------------------------------------------------------------


def test_default_registry_has_the_builtin_tools() -> None:
    registry = build_default_registry()
    assert [t.name for t in registry.list_tools()] == sorted(t.name for t in BUILTIN_TOOLS)
    assert {t.name for t in BUILTIN_TOOLS} == {
        "get_current_datetime",
        "get_user_profile",
        "create_task",
        "list_tasks",
        "update_task_status",
        "reschedule_task",
    }


# --- get_current_datetime -----------------------------------------------------------------


async def test_current_datetime_uses_context_timezone(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    result = await get_current_datetime(_ctx(db_session, user.id), CurrentDatetimeArgs())
    assert result == {
        "timezone": "Asia/Dhaka",
        "iso": "2026-12-23T00:30:15+06:00",
        "date": "2026-12-23",
        "time": "00:30",
        "weekday": "Wednesday",
        "utc_offset": "+0600",
    }


async def test_current_datetime_explicit_timezone(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    result = await get_current_datetime(
        _ctx(db_session, user.id), CurrentDatetimeArgs(timezone="America/New_York")
    )
    assert result["timezone"] == "America/New_York"
    assert result["iso"] == "2026-12-22T13:30:15-05:00"
    assert result["utc_offset"] == "-0500"
    assert result["weekday"] == "Tuesday"


@pytest.mark.parametrize("tz", ["Mars/Olympus", "not a zone", "../etc/passwd"])
def test_current_datetime_rejects_unknown_timezone(tz: str) -> None:
    with pytest.raises(ValidationError):
        CurrentDatetimeArgs(timezone=tz)
    tool = build_default_registry().get("get_current_datetime")
    assert tool is not None
    with pytest.raises(ArgumentValidationError):
        build_default_registry().validate_arguments(tool, {"timezone": tz})


# --- get_user_profile ---------------------------------------------------------------------


async def test_user_profile_without_profile(db_session: AsyncSession) -> None:
    user = await _user(db_session, display_name="Ada")
    result = await get_user_profile(_ctx(db_session, user.id), NoArgs())
    assert result == {
        "display_name": "Ada",
        "email": "ada@example.com",
        "profile": None,
        "note": "No profile has been set up yet.",
    }


async def test_user_profile_with_profile(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    db_session.add(
        UserProfile(
            user_id=user.id,
            timezone="Asia/Dhaka",
            locale="bn",
            workday_start=time(8, 0),
            workday_end=time(17, 30),
            autonomy_level=AutonomyLevel.SUGGEST_ONLY,
        )
    )
    await db_session.flush()
    result = await get_user_profile(_ctx(db_session, user.id), NoArgs())
    assert result["note"] is None
    assert result["profile"] == {
        "timezone": "Asia/Dhaka",
        "locale": "bn",
        "workday_start": "08:00",
        "workday_end": "17:30",
        "autonomy_level": "suggest_only",
    }


async def test_user_profile_is_isolated(db_session: AsyncSession) -> None:
    ada = await _user(db_session)
    bob = await _user(db_session, "bob@example.com")
    db_session.add(UserProfile(user_id=ada.id, timezone="Asia/Dhaka"))
    await db_session.flush()
    result = await get_user_profile(_ctx(db_session, bob.id), NoArgs())
    assert result["email"] == "bob@example.com"
    assert result["profile"] is None


async def test_user_profile_unknown_user(db_session: AsyncSession) -> None:
    with pytest.raises(ToolError, match="User not found"):
        await get_user_profile(_ctx(db_session, uuid.uuid4()), NoArgs())


# --- create_task --------------------------------------------------------------------------


async def test_create_task_all_fields(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    project = Project(user_id=user.id, name="Thesis")
    db_session.add(project)
    await db_session.flush()
    due = datetime(2026, 12, 24, 9, 0, tzinfo=UTC)
    args = CreateTaskArgs(
        title="  Write chapter 2  ",
        description="Draft",
        priority=Priority.HIGH,
        due_at=due,
        estimated_minutes=90,
        project_id=project.id,
    )
    result = await create_task(_ctx(db_session, user.id), args)
    assert result["created"] is True
    data = result["task"]
    assert data["title"] == "Write chapter 2"
    assert data["description"] == "Draft"
    assert data["priority"] == "high"
    assert data["status"] == "todo"
    assert data["estimated_minutes"] == 90
    assert data["project_id"] == str(project.id)
    assert data["completed_at"] is None
    assert data["created_at"] is not None
    assert _as_utc(data["due_at"]) == due

    stored = await db_session.get(Task, uuid.UUID(data["id"]))
    assert stored is not None
    assert stored.user_id == user.id


async def test_create_task_defaults(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    result = await create_task(_ctx(db_session, user.id), CreateTaskArgs(title="Plain"))
    assert result["task"]["priority"] == "medium"
    assert result["task"]["due_at"] is None
    assert result["task"]["project_id"] is None


async def test_create_task_in_other_users_project_is_not_found(db_session: AsyncSession) -> None:
    ada = await _user(db_session)
    bob = await _user(db_session, "bob@example.com")
    project = Project(user_id=bob.id, name="Bob's")
    db_session.add(project)
    await db_session.flush()
    with pytest.raises(ToolError, match=r"^Project not found\.$"):
        await create_task(
            _ctx(db_session, ada.id), CreateTaskArgs(title="sneaky", project_id=project.id)
        )
    with pytest.raises(ToolError, match=r"^Project not found\.$"):
        await create_task(
            _ctx(db_session, ada.id), CreateTaskArgs(title="missing", project_id=uuid.uuid4())
        )
    count = await db_session.scalar(select(func.count()).select_from(Task))
    assert count == 0


@pytest.mark.parametrize(
    "raw",
    [
        {"title": ""},
        {"title": "x" * 301},
        {"title": "x", "due_at": "2026-12-24T09:00:00"},  # naive datetime rejected
        {"title": "x", "estimated_minutes": 0},
        {"title": "x", "priority": "critical"},
        {"title": "x", "user_id": str(uuid.uuid4())},  # client-supplied identity rejected
    ],
)
def test_create_task_argument_validation(raw: dict[str, Any]) -> None:
    registry = build_default_registry()
    tool = registry.get("create_task")
    assert tool is not None
    with pytest.raises(ArgumentValidationError):
        registry.validate_arguments(tool, raw)


# --- list_tasks ---------------------------------------------------------------------------


async def test_list_tasks_only_own_and_ordered(db_session: AsyncSession) -> None:
    ada = await _user(db_session)
    bob = await _user(db_session, "bob@example.com")
    base = datetime(2026, 12, 1, tzinfo=UTC)
    await _task(db_session, ada, "no-due-old", created_at=base)
    await _task(db_session, ada, "no-due-new", created_at=base + timedelta(hours=1))
    await _task(db_session, ada, "due-late", due_at=base + timedelta(days=5), created_at=base)
    await _task(db_session, ada, "due-soon", due_at=base + timedelta(days=1), created_at=base)
    await _task(db_session, bob, "bob-task", due_at=base)

    result = await list_tasks(_ctx(db_session, ada.id), ListTasksArgs())
    assert result["count"] == 4
    assert [t["title"] for t in result["tasks"]] == [
        "due-soon",
        "due-late",
        "no-due-new",
        "no-due-old",
    ]

    bob_result = await list_tasks(_ctx(db_session, bob.id), ListTasksArgs())
    assert [t["title"] for t in bob_result["tasks"]] == ["bob-task"]


async def test_list_tasks_status_filter_and_limit(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    for i in range(3):
        await _task(db_session, user, f"todo-{i}")
    await _task(db_session, user, "done", status=TaskStatus.DONE)

    done = await list_tasks(_ctx(db_session, user.id), ListTasksArgs(status=TaskStatus.DONE))
    assert [t["title"] for t in done["tasks"]] == ["done"]

    limited = await list_tasks(_ctx(db_session, user.id), ListTasksArgs(limit=2))
    assert limited["count"] == 2


async def test_list_tasks_empty(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    assert await list_tasks(_ctx(db_session, user.id), ListTasksArgs()) == {
        "count": 0,
        "tasks": [],
    }


@pytest.mark.parametrize("limit", [0, 51])
def test_list_tasks_limit_bounds(limit: int) -> None:
    with pytest.raises(ValidationError):
        ListTasksArgs(limit=limit)


# --- update_task_status -------------------------------------------------------------------


async def test_update_status_done_sets_completed_at(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    task = await _task(db_session, user)
    result = await update_task_status(
        _ctx(db_session, user.id), UpdateTaskStatusArgs(task_id=task.id, status=TaskStatus.DONE)
    )
    assert result["updated"] is True
    assert result["previous_status"] == "todo"
    assert result["task"]["status"] == "done"
    assert _as_utc(result["task"]["completed_at"]) == FIXED_NOW


async def test_update_status_done_twice_keeps_first_completion(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    first = datetime(2026, 12, 20, tzinfo=UTC)
    task = await _task(db_session, user, status=TaskStatus.DONE, completed_at=first)
    result = await update_task_status(
        _ctx(db_session, user.id), UpdateTaskStatusArgs(task_id=task.id, status=TaskStatus.DONE)
    )
    assert _as_utc(result["task"]["completed_at"]) == first


async def test_update_status_reopen_clears_completed_at(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    task = await _task(
        db_session, user, status=TaskStatus.DONE, completed_at=FIXED_NOW - timedelta(days=1)
    )
    result = await update_task_status(
        _ctx(db_session, user.id),
        UpdateTaskStatusArgs(task_id=task.id, status=TaskStatus.IN_PROGRESS),
    )
    assert result["previous_status"] == "done"
    assert result["task"]["status"] == "in_progress"
    assert result["task"]["completed_at"] is None


async def test_update_status_other_users_task_is_not_found(db_session: AsyncSession) -> None:
    ada = await _user(db_session)
    bob = await _user(db_session, "bob@example.com")
    task = await _task(db_session, bob)
    for task_id in (task.id, uuid.uuid4()):
        with pytest.raises(ToolError, match=r"^Task not found\.$"):
            await update_task_status(
                _ctx(db_session, ada.id),
                UpdateTaskStatusArgs(task_id=task_id, status=TaskStatus.DONE),
            )
    await db_session.refresh(task)
    assert task.status is TaskStatus.TODO
    assert task.completed_at is None


@pytest.mark.parametrize(
    "raw",
    [
        {"task_id": "not-a-uuid", "status": "done"},
        {"task_id": str(uuid.uuid4()), "status": "finished"},
        {"task_id": str(uuid.uuid4())},
    ],
)
def test_update_status_argument_validation(raw: dict[str, Any]) -> None:
    registry = build_default_registry()
    tool = registry.get("update_task_status")
    assert tool is not None
    with pytest.raises(ArgumentValidationError):
        registry.validate_arguments(tool, raw)


# --- reschedule_task ----------------------------------------------------------------------


async def test_reschedule_sets_and_clears_due(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    task = await _task(db_session, user)
    new_due = FIXED_NOW + timedelta(days=1)
    result = await reschedule_task(
        _ctx(db_session, user.id), RescheduleTaskArgs(task_id=task.id, due_at=new_due)
    )
    assert result["updated"] is True
    assert _as_utc(result["task"]["due_at"]) == new_due
    cleared = await reschedule_task(
        _ctx(db_session, user.id), RescheduleTaskArgs(task_id=task.id, due_at=None)
    )
    assert _as_utc(cleared["previous_due_at"]) == new_due
    assert cleared["task"]["due_at"] is None


async def test_reschedule_other_users_task_is_not_found(db_session: AsyncSession) -> None:
    ada = await _user(db_session)
    bob = await _user(db_session, "bob@example.com")
    task = await _task(db_session, bob)
    with pytest.raises(ToolError, match=r"^Task not found\.$"):
        await reschedule_task(
            _ctx(db_session, ada.id),
            RescheduleTaskArgs(task_id=task.id, due_at=FIXED_NOW),
        )


@pytest.mark.parametrize(
    "raw",
    [
        {"task_id": str(uuid.uuid4())},
        {"task_id": str(uuid.uuid4()), "due_at": "2026-12-23T09:00:00"},
        {"task_id": "nope", "due_at": None},
    ],
)
def test_reschedule_argument_validation(raw: dict[str, Any]) -> None:
    registry = build_default_registry()
    tool = registry.get("reschedule_task")
    assert tool is not None
    with pytest.raises(ArgumentValidationError):
        registry.validate_arguments(tool, raw)

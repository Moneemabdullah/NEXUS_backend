"""Task agent tools (builtin + app/agent/tools/tasks.py) and natural-language task flows
through ConversationService with a scripted provider."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.policy import PermissionPolicy
from app.agent.tools.base import PermissionLevel, ToolContext, ToolError
from app.agent.tools.builtin import (
    CreateTaskArgs,
    ListTasksArgs,
    RescheduleTaskArgs,
    UpdateTaskStatusArgs,
    build_default_registry,
    create_task,
    list_tasks,
    reschedule_task,
    update_task_status,
)
from app.agent.tools.registry import ArgumentValidationError
from app.agent.tools.tasks import (
    TOOLS,
    BreakDownTaskArgs,
    FindTasksArgs,
    RecordTaskProgressArgs,
    StepArgs,
    TaskDependencyArgs,
    UpdateTaskArgs,
    add_task_dependency,
    break_down_task,
    find_tasks,
    record_task_progress,
    remove_task_dependency,
    update_task,
)
from app.conversations.service import ConversationService
from app.core.config import Settings
from app.models import Task, TaskDependency, TaskKind, TaskStatus, User
from tests.conftest import make_settings
from tests.fakes import FakeProvider, call, make_user, sqlite_engine, text, tool_calls

NOW = datetime(2026, 12, 22, 6, 30, tzinfo=UTC)  # 12:30 Dhaka


def _ctx(session: AsyncSession, user_id: uuid.UUID) -> ToolContext:
    return ToolContext(
        session=session,
        user_id=user_id,
        settings=make_settings(),
        timezone="Asia/Dhaka",
        now=lambda: NOW,
    )


async def _user(session: AsyncSession, email: str = "ada@example.com") -> User:
    user = User(email=email)
    session.add(user)
    await session.flush()
    return user


async def _new(session: AsyncSession, user: User, title: str, **kw: Any) -> dict[str, Any]:
    result = await create_task(_ctx(session, user.id), CreateTaskArgs(title=title, **kw))
    task: dict[str, Any] = result["task"]
    return task


# --- registry ---------------------------------------------------------------------------------


def test_task_tools_registered_with_permissions() -> None:
    registry = build_default_registry()
    names = {t.name for t in registry.list_tools()}
    assert {
        "create_task",
        "list_tasks",
        "update_task_status",
        "reschedule_task",
        "update_task",
        "record_task_progress",
        "add_task_dependency",
        "remove_task_dependency",
        "break_down_task",
        "find_tasks",
    } <= names
    for tool in TOOLS:
        expected = PermissionLevel.READ if tool.name == "find_tasks" else PermissionLevel.WRITE
        assert tool.permission == expected
        assert tool.requires_approval is False
        assert tool.persist_output is True


@pytest.mark.parametrize(
    ("name", "raw"),
    [
        ("create_task", {"title": "x", "depends_on": [str(uuid.uuid4()) for _ in range(6)]}),
        ("create_task", {"title": "x", "kind": "homework"}),
        ("create_task", {"title": "x", "not_before": "2026-12-24T09:00:00"}),
        ("create_task", {"title": "x", "recurrence_rule": "F" * 201}),
        ("update_task", {"task_id": str(uuid.uuid4()), "progress_percent": 5}),
        ("record_task_progress", {"task_id": str(uuid.uuid4()), "progress_percent": 101}),
        ("record_task_progress", {"task_id": str(uuid.uuid4()), "spent_minutes": 0}),
        ("break_down_task", {"task_id": str(uuid.uuid4()), "steps": []}),
        (
            "break_down_task",
            {"task_id": str(uuid.uuid4()), "steps": [{"title": "s"}] * 13},
        ),
        ("find_tasks", {"limit": 11}),
        ("list_tasks", {"kind": "nope"}),
    ],
)
def test_argument_validation(name: str, raw: dict[str, Any]) -> None:
    registry = build_default_registry()
    tool = registry.get(name)
    assert tool is not None
    with pytest.raises(ArgumentValidationError):
        registry.validate_arguments(tool, raw)


# --- builtin tools through the service ------------------------------------------------------


async def test_create_task_extended_and_duplicate(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    due = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    first = await create_task(
        _ctx(db_session, user.id),
        CreateTaskArgs(
            title="Read chapter 4",
            kind=TaskKind.PREPARATION,
            due_at=due,
            estimated_minutes=50,
        ),
    )
    assert first["created"] is True and "duplicate" not in first
    task = first["task"]
    assert task["kind"] == "preparation"
    assert task["source"] == "agent"
    assert task["remaining_minutes"] == 50
    assert task["estimate_assumed"] is False
    assert task["overdue"] is False

    again = await create_task(
        _ctx(db_session, user.id),
        CreateTaskArgs(title="read Chapter 4", kind="preparation", due_at=due),
    )
    assert again["created"] is False
    assert again["duplicate"] is True
    assert again["task"]["id"] == task["id"]
    assert await db_session.scalar(select(func.count()).select_from(Task)) == 1


async def test_create_task_service_errors_become_tool_errors(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    with pytest.raises(ToolError, match="FREQ must be DAILY or WEEKLY"):
        await create_task(
            _ctx(db_session, user.id), CreateTaskArgs(title="x", recurrence_rule="FREQ=MONTHLY")
        )
    with pytest.raises(ToolError, match=r"^Schedule item not found\.$"):
        await create_task(
            _ctx(db_session, user.id), CreateTaskArgs(title="x", schedule_item_id=uuid.uuid4())
        )


async def test_list_tasks_overdue_and_kind(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    late = await _new(db_session, user, "Late", due_at=NOW - timedelta(hours=1))
    await _new(db_session, user, "Later", due_at=NOW + timedelta(days=1))
    work = await _new(db_session, user, "Work thing", kind=TaskKind.WORK)
    await _new(db_session, user, "Gym", recurrence_rule="FREQ=WEEKLY;BYDAY=FR")
    ctx = _ctx(db_session, user.id)

    overdue = await list_tasks(ctx, ListTasksArgs(overdue=True))
    assert [t["id"] for t in overdue["tasks"]] == [late["id"]]
    assert overdue["tasks"][0]["overdue"] is True
    by_kind = await list_tasks(ctx, ListTasksArgs(kind=TaskKind.WORK))
    assert [t["id"] for t in by_kind["tasks"]] == [work["id"]]
    everything = await list_tasks(ctx, ListTasksArgs(limit=50))
    # The weekly template is hidden; its Friday instance (2026-12-25) is listed.
    assert all(t["is_template"] is False for t in everything["tasks"])
    assert sum(t["title"] == "Gym" for t in everything["tasks"]) == 1


async def test_update_status_and_reschedule_keep_contract(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    due = NOW + timedelta(days=1)
    task = await _new(db_session, user, "Essay", due_at=due, estimated_minutes=90)
    ctx = _ctx(db_session, user.id)
    moved = await reschedule_task(
        ctx, RescheduleTaskArgs(task_id=uuid.UUID(task["id"]), due_at=due + timedelta(days=2))
    )
    assert moved["updated"] is True
    assert datetime.fromisoformat(moved["previous_due_at"]).replace(tzinfo=UTC) == due
    original = datetime.fromisoformat(moved["task"]["original_due_at"])
    assert original.replace(tzinfo=original.tzinfo or UTC) == due

    done = await update_task_status(
        ctx, UpdateTaskStatusArgs(task_id=uuid.UUID(task["id"]), status=TaskStatus.DONE)
    )
    assert done["previous_status"] == "todo"
    assert done["task"]["progress_percent"] == 100
    assert done["task"]["remaining_minutes"] == 0


# --- tasks.py tools ----------------------------------------------------------------------------


async def test_update_task_partial_fields(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    task = await _new(
        db_session, user, "Draft", due_at=NOW + timedelta(days=1), description="keep me"
    )
    ctx = _ctx(db_session, user.id)
    tid = uuid.UUID(task["id"])
    result = await update_task(ctx, UpdateTaskArgs(task_id=tid, priority="high", category="study"))
    assert result["changed_fields"] == ["category", "priority"]
    assert result["task"]["description"] == "keep me"
    assert result["task"]["due_at"] is not None
    cleared = await update_task(
        ctx, UpdateTaskArgs.model_validate({"task_id": tid, "due_at": None})
    )
    assert cleared["task"]["due_at"] is None
    assert cleared["task"]["original_due_at"] is not None
    # An explicit null title is ignored, not an error.
    same = await update_task(ctx, UpdateTaskArgs.model_validate({"task_id": tid, "title": None}))
    assert same["changed_fields"] == []
    with pytest.raises(ToolError, match=r"^Task not found\.$"):
        await update_task(ctx, UpdateTaskArgs(task_id=uuid.uuid4(), title="x"))


async def test_record_task_progress_tool(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    task = await _new(db_session, user, "Slides", estimated_minutes=100)
    ctx = _ctx(db_session, user.id)
    tid = uuid.UUID(task["id"])
    result = await record_task_progress(
        ctx, RecordTaskProgressArgs(task_id=tid, progress_percent=50, spent_minutes=40, note="ok")
    )
    assert result["task"]["status"] == "in_progress"
    assert result["task"]["spent_minutes"] == 40
    assert result["task"]["remaining_minutes"] == 50
    more = await record_task_progress(ctx, RecordTaskProgressArgs(task_id=tid, spent_minutes=20))
    assert more["task"]["spent_minutes"] == 60
    with pytest.raises(ToolError, match="percentage or minutes"):
        await record_task_progress(ctx, RecordTaskProgressArgs(task_id=tid))


async def test_dependency_tools(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    a = uuid.UUID((await _new(db_session, user, "A"))["id"])
    b = uuid.UUID((await _new(db_session, user, "B"))["id"])
    ctx = _ctx(db_session, user.id)
    added = await add_task_dependency(ctx, TaskDependencyArgs(task_id=b, depends_on_task_id=a))
    assert added["added"] is True
    again = await add_task_dependency(ctx, TaskDependencyArgs(task_id=b, depends_on_task_id=a))
    assert again["already_existed"] is True
    with pytest.raises(ToolError, match="circular"):
        await add_task_dependency(ctx, TaskDependencyArgs(task_id=a, depends_on_task_id=b))
    removed = await remove_task_dependency(ctx, TaskDependencyArgs(task_id=b, depends_on_task_id=a))
    assert removed["removed"] is True
    assert await db_session.scalar(select(func.count()).select_from(TaskDependency)) == 0


async def test_dependency_tools_isolated(db_session: AsyncSession) -> None:
    ada = await _user(db_session)
    bob = await _user(db_session, "bob@example.com")
    mine = uuid.UUID((await _new(db_session, ada, "mine"))["id"])
    theirs = uuid.UUID((await _new(db_session, bob, "theirs"))["id"])
    with pytest.raises(ToolError, match="Prerequisite task not found"):
        await add_task_dependency(
            _ctx(db_session, ada.id), TaskDependencyArgs(task_id=mine, depends_on_task_id=theirs)
        )


async def test_break_down_and_find(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    parent = await _new(db_session, user, "Research paper", due_at=NOW + timedelta(days=7))
    ctx = _ctx(db_session, user.id)
    result = await break_down_task(
        ctx,
        BreakDownTaskArgs(
            task_id=uuid.UUID(parent["id"]),
            steps=[StepArgs(title="Find sources", estimated_minutes=60), StepArgs(title="Write")],
        ),
    )
    assert result["count"] == 2
    assert [s["title"] for s in result["subtasks"]] == ["Find sources", "Write"]
    assert all(s["parent_task_id"] == parent["id"] for s in result["subtasks"])

    found = await find_tasks(ctx, FindTasksArgs(query="sources"))
    assert found["count"] == 1
    assert set(found["tasks"][0]) == {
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
    }
    assert (await find_tasks(ctx, FindTasksArgs(overdue=True)))["count"] == 0


# --- natural language through the orchestrator ------------------------------------------------


Factory = async_sessionmaker[AsyncSession]


def _conversation(session: AsyncSession, user: User, provider: FakeProvider) -> ConversationService:
    return ConversationService(
        session=session,
        user=user,
        settings=Settings(_env_file=None, environment="test"),
        provider=provider,
        registry=build_default_registry(),
        policy=PermissionPolicy(),
        now=lambda: NOW,
    )


async def test_repeated_natural_language_request_creates_one_task() -> None:
    engine = await sqlite_engine()
    factory: Factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        args = {
            "title": "Submit the lab report",
            "due_at": "2026-12-24T23:00:00+06:00",
            "kind": "assignment",
        }
        async with factory() as session:
            user = await make_user(session, email="ada@example.com")
            provider = FakeProvider(
                [
                    tool_calls(call("create_task", args)),
                    text("Added."),
                    # The user repeats the request; the model calls the tool again.
                    tool_calls(call("create_task", {**args, "title": "submit the lab report"})),
                    text("That one already exists."),
                ]
            )
            svc = _conversation(session, user, provider)
            first = await svc.send_message("remind me to submit the lab report by thursday 11pm")
            await svc.send_message(
                "add: submit the lab report thursday 11pm", conversation_id=first.conversation.id
            )
        async with factory() as session:
            tasks = (await session.scalars(select(Task))).all()
            assert len(tasks) == 1
            assert tasks[0].kind == TaskKind.ASSIGNMENT
        # The second tool result told the model it was a duplicate.
        tool_message = provider.calls[3].messages[-1]
        assert tool_message.content is not None
        assert '"duplicate": true' in tool_message.content
    finally:
        await engine.dispose()


async def test_completion_and_partial_progress_via_text() -> None:
    engine = await sqlite_engine()
    factory: Factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            user = await make_user(session, email="ada@example.com")
            task = Task(user_id=user.id, title="Problem set", estimated_minutes=120)
            session.add(task)
            await session.commit()
            provider = FakeProvider(
                [
                    tool_calls(
                        call(
                            "record_task_progress",
                            {"task_id": str(task.id), "progress_percent": 50, "spent_minutes": 60},
                        )
                    ),
                    text("Logged."),
                    tool_calls(
                        call("update_task_status", {"task_id": str(task.id), "status": "done"})
                    ),
                    text("Done!"),
                ]
            )
            svc = _conversation(session, user, provider)
            first = await svc.send_message("I did half of the problem set, about an hour")
            async with factory() as check:
                row = await check.get(Task, task.id)
                assert row is not None
                assert (row.status, row.progress_percent, row.spent_minutes) == (
                    TaskStatus.IN_PROGRESS,
                    50,
                    60,
                )
            await svc.send_message("finished it", conversation_id=first.conversation.id)
        async with factory() as session:
            row = await session.get(Task, task.id)
            assert row is not None
            assert row.status == TaskStatus.DONE
            assert row.progress_percent == 100
    finally:
        await engine.dispose()

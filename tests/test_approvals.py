"""Approval requests: creation, listing/expiry and resolution by the owning user.

Every service call runs in a fresh session, as it would in a separate HTTP request.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.approvals import (
    ApprovalConflictError,
    ApprovalService,
    create_approval,
    list_approvals,
)
from app.agent.policy import PermissionPolicy
from app.agent.tools.base import PermissionLevel, ToolContext, ToolError, ToolSpec
from app.agent.tools.registry import ToolRegistry
from app.core.errors import NotFoundError
from app.models import (
    ActivityType,
    AgentActivity,
    AgentActivityStatus,
    ApprovalRequest,
    ApprovalStatus,
    Conversation,
    Task,
    TaskStatus,
    User,
    UserProfile,
)
from tests.conftest import make_settings

NOW = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)
TTL = timedelta(minutes=60)

Factory = async_sessionmaker[AsyncSession]


class TaskIdArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: uuid.UUID


class NoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


async def _cancel_task(ctx: ToolContext, args: TaskIdArgs) -> dict[str, Any]:
    task = await ctx.session.scalar(
        select(Task).where(Task.id == args.task_id, Task.user_id == ctx.user_id)
    )
    if task is None:
        raise ToolError("Task not found.")
    task.status = TaskStatus.CANCELLED
    await ctx.session.flush()
    return {"cancelled": str(task.id), "api_key": "should-be-redacted"}


async def _whereami(ctx: ToolContext, args: NoArgs) -> dict[str, Any]:
    return {"timezone": ctx.timezone, "now": ctx.now().isoformat()}


async def _never(ctx: ToolContext, args: NoArgs) -> dict[str, Any]:
    raise AssertionError("must never run")


def _spec(
    name: str,
    handler: Any,
    args_model: type[BaseModel],
    permission: PermissionLevel = PermissionLevel.SENSITIVE,
    label: str = "",
) -> ToolSpec:
    return ToolSpec(
        name=name,
        description=f"test tool {name}",
        args_model=args_model,
        handler=handler,
        permission=permission,
        access="write",
        action_label=label,
    )


CANCEL = _spec("cancel_task", _cancel_task, TaskIdArgs, label="Cancel a task")
WHEREAMI = _spec("whereami", _whereami, NoArgs)
ADMIN = _spec("admin_reset", _never, NoArgs, permission=PermissionLevel.ADMIN)


@pytest.fixture
def registry() -> ToolRegistry:
    return ToolRegistry([CANCEL, WHEREAMI, ADMIN])


def _service(session: AsyncSession, user_id: uuid.UUID, registry: ToolRegistry) -> ApprovalService:
    return ApprovalService(
        session, user_id, make_settings(), registry, PermissionPolicy(), now=lambda: NOW
    )


async def _user(factory: Factory, email: str | None = None) -> uuid.UUID:
    async with factory() as session:
        user = User(email=email or f"{uuid.uuid4().hex[:10]}@example.com")
        session.add(user)
        await session.commit()
        return user.id


async def _task(factory: Factory, user_id: uuid.UUID) -> uuid.UUID:
    async with factory() as session:
        task = Task(user_id=user_id, title="t")
        session.add(task)
        await session.commit()
        return task.id


async def _approval(
    factory: Factory,
    user_id: uuid.UUID,
    tool: ToolSpec,
    arguments: dict[str, Any],
    *,
    now: datetime = NOW,
    conversation_id: uuid.UUID | None = None,
) -> uuid.UUID:
    async with factory() as session:
        approval = await create_approval(
            session,
            user_id=user_id,
            conversation_id=conversation_id,
            tool=tool,
            arguments=arguments,
            ttl=TTL,
            now=now,
        )
        await session.commit()
        return approval.id


async def _load(factory: Factory, approval_id: uuid.UUID) -> ApprovalRequest:
    async with factory() as session:
        approval = await session.get(ApprovalRequest, approval_id)
        assert approval is not None
        return approval


async def _activities(factory: Factory, user_id: uuid.UUID) -> list[AgentActivity]:
    async with factory() as session:
        rows = await session.scalars(
            select(AgentActivity)
            .where(AgentActivity.user_id == user_id)
            .order_by(AgentActivity.started_at, AgentActivity.activity_type)
        )
        return list(rows.all())


def _aware(value: datetime | None) -> datetime | None:
    """SQLite returns naive datetimes for timestamptz columns; they are stored as UTC."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


# --- create / list ---------------------------------------------------------------------------


async def test_create_approval_fields(session_factory: Factory) -> None:
    user_id = await _user(session_factory)
    async with session_factory() as session:
        conversation = Conversation(user_id=user_id)
        session.add(conversation)
        await session.commit()
        conversation_id = conversation.id
    task_id = await _task(session_factory, user_id)
    approval_id = await _approval(
        session_factory,
        user_id,
        CANCEL,
        {"task_id": str(task_id)},
        conversation_id=conversation_id,
    )

    approval = await _load(session_factory, approval_id)
    assert approval.user_id == user_id
    assert approval.conversation_id == conversation_id
    assert approval.action == "Cancel a task"
    assert approval.tool_name == "cancel_task"
    assert approval.arguments == {"task_id": str(task_id)}
    assert approval.status is ApprovalStatus.PENDING
    assert _aware(approval.expires_at) == NOW + TTL
    assert approval.resolved_at is None
    assert approval.result is None


async def test_create_approval_action_falls_back_to_tool_name(session_factory: Factory) -> None:
    user_id = await _user(session_factory)
    approval_id = await _approval(session_factory, user_id, WHEREAMI, {})
    assert (await _load(session_factory, approval_id)).action == "whereami"


async def test_list_approvals_expires_stale_pending(session_factory: Factory) -> None:
    user_id = await _user(session_factory)
    stale = await _approval(session_factory, user_id, WHEREAMI, {}, now=NOW - TTL * 2)
    fresh = await _approval(session_factory, user_id, WHEREAMI, {})

    async with session_factory() as session:
        rows, total = await list_approvals(
            session, user_id, status=None, limit=10, offset=0, now=NOW
        )
    assert total == 2
    by_id = {r.id: r for r in rows}
    assert by_id[stale].status is ApprovalStatus.EXPIRED
    assert by_id[fresh].status is ApprovalStatus.PENDING

    persisted = await _load(session_factory, stale)
    assert persisted.status is ApprovalStatus.EXPIRED
    assert _aware(persisted.resolved_at) == NOW

    async with session_factory() as session:
        pending, pending_total = await list_approvals(
            session, user_id, status=ApprovalStatus.PENDING, limit=10, offset=0, now=NOW
        )
    assert pending_total == 1
    assert [r.id for r in pending] == [fresh]


async def test_list_approvals_expiry_boundary_is_inclusive(session_factory: Factory) -> None:
    user_id = await _user(session_factory)
    approval_id = await _approval(session_factory, user_id, WHEREAMI, {}, now=NOW - TTL)
    async with session_factory() as session:
        await list_approvals(session, user_id, status=None, limit=10, offset=0, now=NOW)
    assert (await _load(session_factory, approval_id)).status is ApprovalStatus.EXPIRED


async def test_list_approvals_scoped_and_paginated(session_factory: Factory) -> None:
    user_id = await _user(session_factory)
    other_id = await _user(session_factory)
    ids = [await _approval(session_factory, user_id, WHEREAMI, {}) for _ in range(3)]
    other_stale = await _approval(session_factory, other_id, WHEREAMI, {}, now=NOW - TTL * 2)
    async with session_factory() as session:
        for offset, approval_id in enumerate(ids):
            approval = await session.get(ApprovalRequest, approval_id)
            assert approval is not None
            approval.created_at = NOW - timedelta(minutes=10 - offset)
        await session.commit()

    async with session_factory() as session:
        page, total = await list_approvals(
            session, user_id, status=None, limit=2, offset=0, now=NOW
        )
    async with session_factory() as session:
        rest, _ = await list_approvals(session, user_id, status=None, limit=2, offset=2, now=NOW)
    assert total == 3
    assert [r.id for r in page] == [ids[2], ids[1]]  # newest first
    assert [r.id for r in rest] == [ids[0]]
    # Listing one user's approvals never touches another user's rows.
    assert (await _load(session_factory, other_stale)).status is ApprovalStatus.PENDING


# --- approve ---------------------------------------------------------------------------------


async def test_approve_executes_stored_tool(
    session_factory: Factory, registry: ToolRegistry
) -> None:
    user_id = await _user(session_factory)
    task_id = await _task(session_factory, user_id)
    approval_id = await _approval(session_factory, user_id, CANCEL, {"task_id": str(task_id)})

    async with session_factory() as session:
        approval = await _service(session, user_id, registry).approve(approval_id)
    assert approval.status is ApprovalStatus.EXECUTED
    assert approval.error_message is None

    persisted = await _load(session_factory, approval_id)
    assert persisted.status is ApprovalStatus.EXECUTED
    assert _aware(persisted.resolved_at) == NOW
    assert persisted.result == {"cancelled": str(task_id), "api_key": "[REDACTED]"}
    async with session_factory() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        assert task.status is TaskStatus.CANCELLED

    activities = await _activities(session_factory, user_id)
    kinds = sorted((a.activity_type, a.status) for a in activities)
    assert kinds == sorted(
        [
            (ActivityType.APPROVAL_RESOLUTION, AgentActivityStatus.SUCCEEDED),
            (ActivityType.TOOL_EXECUTION, AgentActivityStatus.SUCCEEDED),
        ]
    )
    resolution = next(a for a in activities if a.activity_type is ActivityType.APPROVAL_RESOLUTION)
    assert resolution.action == "approval.approve.cancel_task"
    assert resolution.input == {"approval_id": str(approval_id)}
    execution = next(a for a in activities if a.activity_type is ActivityType.TOOL_EXECUTION)
    assert execution.tool_name == "cancel_task"
    assert "(after approval)" in execution.summary
    assert execution.duration_ms is not None


async def test_approve_uses_profile_timezone_and_injected_now(
    session_factory: Factory, registry: ToolRegistry
) -> None:
    user_id = await _user(session_factory)
    async with session_factory() as session:
        session.add(UserProfile(user_id=user_id, timezone="Europe/Berlin"))
        await session.commit()
    approval_id = await _approval(session_factory, user_id, WHEREAMI, {})
    async with session_factory() as session:
        approval = await _service(session, user_id, registry).approve(approval_id)
    assert approval.result == {"timezone": "Europe/Berlin", "now": NOW.isoformat()}


async def test_approve_without_profile_uses_default_timezone(
    session_factory: Factory, registry: ToolRegistry
) -> None:
    user_id = await _user(session_factory)
    approval_id = await _approval(session_factory, user_id, WHEREAMI, {})
    async with session_factory() as session:
        approval = await _service(session, user_id, registry).approve(approval_id)
    assert approval.result is not None
    assert approval.result["timezone"] == "Asia/Dhaka"


async def test_approve_failing_tool_marks_failed(
    session_factory: Factory, registry: ToolRegistry
) -> None:
    user_id = await _user(session_factory)
    other_id = await _user(session_factory)
    others_task = await _task(session_factory, other_id)
    approval_id = await _approval(session_factory, user_id, CANCEL, {"task_id": str(others_task)})

    async with session_factory() as session:
        approval = await _service(session, user_id, registry).approve(approval_id)
    assert approval.status is ApprovalStatus.FAILED
    assert approval.error_message == "Task not found."
    assert approval.result is None

    persisted = await _load(session_factory, approval_id)
    assert persisted.status is ApprovalStatus.FAILED
    async with session_factory() as session:
        task = await session.get(Task, others_task)
        assert task is not None
        assert task.status is TaskStatus.TODO
    statuses = {a.activity_type: a.status for a in await _activities(session_factory, user_id)}
    assert statuses == {
        ActivityType.APPROVAL_RESOLUTION: AgentActivityStatus.SUCCEEDED,
        ActivityType.TOOL_EXECUTION: AgentActivityStatus.FAILED,
    }


@pytest.mark.parametrize("tool_name", ["no_such_tool", "admin_reset"])
async def test_approve_unavailable_tool_fails_without_running(
    session_factory: Factory, registry: ToolRegistry, tool_name: str
) -> None:
    user_id = await _user(session_factory)
    async with session_factory() as session:
        session.add(
            ApprovalRequest(
                id=(approval_id := uuid.uuid4()),
                user_id=user_id,
                action="x",
                tool_name=tool_name,
                arguments={},
                expires_at=NOW + TTL,
            )
        )
        await session.commit()

    async with session_factory() as session:
        approval = await _service(session, user_id, registry).approve(approval_id)
    assert approval.status is ApprovalStatus.FAILED
    assert approval.error_message == "This action is no longer available."
    types = [a.activity_type for a in await _activities(session_factory, user_id)]
    assert types == [ActivityType.APPROVAL_RESOLUTION]


@pytest.mark.parametrize(
    "arguments", [{"task_id": "not-a-uuid"}, {}, {"task_id": str(uuid.uuid4()), "extra": 1}]
)
async def test_approve_invalid_stored_arguments_fails(
    session_factory: Factory, registry: ToolRegistry, arguments: dict[str, Any]
) -> None:
    user_id = await _user(session_factory)
    approval_id = await _approval(session_factory, user_id, CANCEL, arguments)
    async with session_factory() as session:
        approval = await _service(session, user_id, registry).approve(approval_id)
    assert approval.status is ApprovalStatus.FAILED
    assert approval.error_message == "The stored arguments are no longer valid."
    types = [a.activity_type for a in await _activities(session_factory, user_id)]
    assert ActivityType.TOOL_EXECUTION not in types


# --- reject / conflicts / ownership ----------------------------------------------------------


async def test_reject(session_factory: Factory, registry: ToolRegistry) -> None:
    user_id = await _user(session_factory)
    task_id = await _task(session_factory, user_id)
    approval_id = await _approval(session_factory, user_id, CANCEL, {"task_id": str(task_id)})

    async with session_factory() as session:
        approval = await _service(session, user_id, registry).reject(approval_id, "not now")
    assert approval.status is ApprovalStatus.REJECTED

    persisted = await _load(session_factory, approval_id)
    assert persisted.status is ApprovalStatus.REJECTED
    assert _aware(persisted.resolved_at) == NOW
    async with session_factory() as session:
        task = await session.get(Task, task_id)
        assert task is not None
        assert task.status is TaskStatus.TODO  # the tool never ran
    (activity,) = await _activities(session_factory, user_id)
    assert activity.activity_type is ActivityType.APPROVAL_RESOLUTION
    assert activity.action == "approval.reject.cancel_task"
    assert activity.input == {"approval_id": str(approval_id), "reason": "not now"}


@pytest.mark.parametrize(
    ("first", "expected_status"),
    [("approve", "executed"), ("reject", "rejected")],
)
@pytest.mark.parametrize("second", ["approve", "reject"])
async def test_double_resolve_conflicts(
    session_factory: Factory,
    registry: ToolRegistry,
    first: str,
    expected_status: str,
    second: str,
) -> None:
    user_id = await _user(session_factory)
    approval_id = await _approval(session_factory, user_id, WHEREAMI, {})

    async def resolve(action: str) -> ApprovalRequest:
        async with session_factory() as session:
            service = _service(session, user_id, registry)
            if action == "approve":
                return await service.approve(approval_id)
            return await service.reject(approval_id, None)

    await resolve(first)
    with pytest.raises(ApprovalConflictError) as excinfo:
        await resolve(second)
    assert excinfo.value.status_code == 409
    assert excinfo.value.code == "approval_not_pending"
    assert excinfo.value.details == {"status": expected_status}
    assert (await _load(session_factory, approval_id)).status.value == expected_status


@pytest.mark.parametrize("action", ["approve", "reject"])
async def test_expired_approval_conflicts_and_is_marked_expired(
    session_factory: Factory, registry: ToolRegistry, action: str
) -> None:
    user_id = await _user(session_factory)
    approval_id = await _approval(session_factory, user_id, WHEREAMI, {}, now=NOW - TTL * 2)

    async with session_factory() as session:
        service = _service(session, user_id, registry)
        with pytest.raises(ApprovalConflictError) as excinfo:
            if action == "approve":
                await service.approve(approval_id)
            else:
                await service.reject(approval_id, None)
    assert excinfo.value.details == {"status": "expired"}

    persisted = await _load(session_factory, approval_id)
    assert persisted.status is ApprovalStatus.EXPIRED
    assert _aware(persisted.resolved_at) == NOW
    assert await _activities(session_factory, user_id) == []


@pytest.mark.parametrize("action", ["approve", "reject"])
async def test_other_users_approval_is_not_found(
    session_factory: Factory, registry: ToolRegistry, action: str
) -> None:
    owner_id = await _user(session_factory)
    intruder_id = await _user(session_factory)
    approval_id = await _approval(session_factory, owner_id, WHEREAMI, {})

    async with session_factory() as session:
        service = _service(session, intruder_id, registry)
        with pytest.raises(NotFoundError):
            if action == "approve":
                await service.approve(approval_id)
            else:
                await service.reject(approval_id, None)
    assert (await _load(session_factory, approval_id)).status is ApprovalStatus.PENDING


async def test_unknown_approval_id_is_not_found(
    session_factory: Factory, registry: ToolRegistry
) -> None:
    user_id = await _user(session_factory)
    async with session_factory() as session:
        with pytest.raises(NotFoundError):
            await _service(session, user_id, registry).approve(uuid.uuid4())

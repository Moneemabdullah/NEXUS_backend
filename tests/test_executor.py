"""Tool executor: savepoints, timeouts, error capture and audit records."""

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.activity import ActivityLogger
from app.agent.executor import ToolOutcome, execute_tool
from app.agent.tools.base import PermissionLevel, ToolContext, ToolError, ToolSpec
from app.models import (
    ActivityType,
    AgentActivity,
    AgentActivityStatus,
    Conversation,
    Task,
    User,
)
from tests.conftest import make_settings

INTERNAL_DETAIL = "SELECT secret_column FROM internal_table -- password=hunter2"


class TitleArgs(BaseModel):
    title: str = "t"
    password: str | None = None
    api_key: str | None = None


async def _add_task(ctx: ToolContext, args: TitleArgs) -> dict[str, Any]:
    task = Task(user_id=ctx.user_id, title=args.title)
    ctx.session.add(task)
    await ctx.session.flush()
    return {"task_id": str(task.id)}


async def _add_then_tool_error(ctx: ToolContext, args: TitleArgs) -> dict[str, Any]:
    await _add_task(ctx, args)
    raise ToolError("Task not found. token gsk_abcdefghijklmnopqrstuvwxyz")


async def _add_then_crash(ctx: ToolContext, args: TitleArgs) -> dict[str, Any]:
    await _add_task(ctx, args)
    raise RuntimeError(INTERNAL_DETAIL)


async def _sleep(ctx: ToolContext, args: TitleArgs) -> dict[str, Any]:
    await asyncio.sleep(1)
    return {"never": True}


def _spec(name: str, handler: Any, *, timeout: float | None = None) -> ToolSpec:
    return ToolSpec(
        name=name,
        description=f"test tool {name}",
        args_model=TitleArgs,
        handler=handler,
        permission=PermissionLevel.WRITE,
        access="write",
        timeout_seconds=timeout,
        action_label=f"Run {name}",
    )


async def _setup(
    session: AsyncSession, *, with_conversation: bool = False
) -> tuple[ToolContext, ActivityLogger]:
    user = User(email=f"{uuid.uuid4().hex[:8]}@example.com")
    session.add(user)
    await session.flush()
    conversation_id: uuid.UUID | None = None
    if with_conversation:
        conversation = Conversation(user_id=user.id)
        session.add(conversation)
        await session.flush()
        conversation_id = conversation.id
    ctx = ToolContext(
        session=session,
        user_id=user.id,
        settings=make_settings(),
        timezone="Asia/Dhaka",
        now=lambda: datetime.now(UTC),
        conversation_id=conversation_id,
    )
    return ctx, ActivityLogger(session, user.id, conversation_id)


async def _run(
    spec: ToolSpec, ctx: ToolContext, logger: ActivityLogger, **args: Any
) -> ToolOutcome:
    return await execute_tool(spec, TitleArgs(**args), ctx, logger, default_timeout=5)


async def _activities(session: AsyncSession) -> list[AgentActivity]:
    rows = await session.scalars(select(AgentActivity).order_by(AgentActivity.started_at))
    return list(rows.all())


async def _task_titles(session: AsyncSession) -> set[str]:
    return set((await session.scalars(select(Task.title))).all())


async def test_success_records_tool_execution_activity(db_session: AsyncSession) -> None:
    ctx, logger = await _setup(db_session, with_conversation=True)
    outcome = await _run(
        _spec("add_task", _add_task),
        ctx,
        logger,
        title="ok",
        password="hunter2",  # noqa: S106  (test value)
        api_key="gsk_abcdefghijklmnopqrstuvwxyz",
    )

    assert outcome.status == "succeeded"
    assert outcome.error is None
    assert outcome.result is not None and "task_id" in outcome.result
    assert outcome.duration_ms >= 0
    assert outcome.to_model_payload() == {"status": "ok", "result": outcome.result}

    (activity,) = await _activities(db_session)
    assert activity.activity_type is ActivityType.TOOL_EXECUTION
    assert activity.status is AgentActivityStatus.SUCCEEDED
    assert activity.tool_name == "add_task"
    assert activity.action == "tool.add_task"
    assert activity.user_id == ctx.user_id
    assert activity.conversation_id == ctx.conversation_id
    assert activity.duration_ms is not None and activity.duration_ms >= 0
    assert activity.started_at is not None and activity.completed_at is not None
    assert activity.error_message is None
    assert activity.output == outcome.result
    assert activity.input == {"title": "ok", "password": "[REDACTED]", "api_key": "[REDACTED]"}
    assert "hunter2" not in str(activity.input)
    assert await _task_titles(db_session) == {"ok"}


async def test_activity_without_conversation(db_session: AsyncSession) -> None:
    ctx, logger = await _setup(db_session)
    await _run(_spec("add_task", _add_task), ctx, logger)
    (activity,) = await _activities(db_session)
    assert activity.conversation_id is None


async def test_tool_error_rolls_back_only_that_tool(db_session: AsyncSession) -> None:
    ctx, logger = await _setup(db_session)
    first = await _run(_spec("add_task", _add_task), ctx, logger, title="kept")
    failed = await _run(_spec("add_then_fail", _add_then_tool_error), ctx, logger, title="undone")

    assert first.status == "succeeded"
    assert failed.status == "failed"
    assert failed.result is None
    assert failed.error is not None and failed.error.startswith("Task not found.")
    assert "gsk_abcdefghij" not in failed.error  # ToolError text is redacted
    assert failed.to_model_payload() == {"status": "error", "error": failed.error}

    assert await _task_titles(db_session) == {"kept"}
    activities = await _activities(db_session)
    assert [a.status for a in activities] == [
        AgentActivityStatus.SUCCEEDED,
        AgentActivityStatus.FAILED,
    ]
    assert activities[1].error_message == failed.error
    assert activities[1].output is None

    # The session is still usable, and committing keeps the surviving work.
    after = await _run(_spec("add_task", _add_task), ctx, logger, title="after")
    assert after.status == "succeeded"
    await db_session.commit()
    assert await _task_titles(db_session) == {"kept", "after"}


async def test_unexpected_exception_is_generic(db_session: AsyncSession) -> None:
    ctx, logger = await _setup(db_session)
    outcome = await _run(_spec("crash", _add_then_crash), ctx, logger, title="undone")

    assert outcome.status == "failed"
    assert outcome.error == "The tool failed due to an internal error."
    (activity,) = await _activities(db_session)
    assert activity.status is AgentActivityStatus.FAILED
    assert activity.error_message == "The tool failed due to an internal error."
    for text_value in (outcome.error, activity.error_message, activity.summary):
        assert "internal_table" not in text_value
        assert "hunter2" not in text_value
        assert "RuntimeError" not in text_value
    assert await _task_titles(db_session) == set()
    count = await db_session.scalar(select(func.count()).select_from(AgentActivity))
    assert count == 1


async def test_timeout_reports_timed_out(db_session: AsyncSession) -> None:
    ctx, logger = await _setup(db_session)
    loop = asyncio.get_running_loop()
    start = loop.time()
    outcome = await _run(_spec("slow", _sleep, timeout=0.05), ctx, logger)
    assert loop.time() - start < 0.9

    assert outcome.status == "timed_out"
    assert outcome.result is None
    assert outcome.error == "The tool did not finish within 0.05 seconds."
    (activity,) = await _activities(db_session)
    assert activity.status is AgentActivityStatus.FAILED
    assert activity.summary == "Run slow: timed out"
    assert activity.duration_ms is not None


async def test_default_timeout_applies_when_tool_has_none(db_session: AsyncSession) -> None:
    ctx, logger = await _setup(db_session)
    outcome = await execute_tool(
        _spec("slow", _sleep), TitleArgs(), ctx, logger, default_timeout=0.05
    )
    assert outcome.status == "timed_out"
    assert outcome.error == "The tool did not finish within 0.05 seconds."


async def test_via_approval_marks_summary(db_session: AsyncSession) -> None:
    ctx, logger = await _setup(db_session)
    await execute_tool(
        _spec("add_task", _add_task),
        TitleArgs(),
        ctx,
        logger,
        default_timeout=5,
        via_approval=True,
    )
    (activity,) = await _activities(db_session)
    assert activity.summary == "Run add_task: succeeded (after approval)"

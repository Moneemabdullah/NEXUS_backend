"""Orchestrator tool-calling loop with a scripted provider on SQLite."""

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.activity import ActivityLogger
from app.agent.orchestrator import (
    NO_ANSWER,
    Orchestrator,
    OrchestratorLimits,
    ToolCallStatus,
    TurnResult,
    TurnState,
)
from app.agent.policy import PermissionPolicy
from app.agent.tools.base import ToolContext
from app.agent.tools.registry import ToolRegistry
from app.ai.errors import LLMInvalidRequestError
from app.ai.types import LLMMessage, TokenUsage
from app.core.config import Settings
from app.models import (
    ActivityType,
    AgentActivity,
    AgentActivityStatus,
    ApprovalRequest,
    ApprovalStatus,
    AutonomyLevel,
    Conversation,
    Task,
    User,
)
from app.utils.time import ensure_aware
from tests.fakes import (
    FIXED_NOW,
    FakeProvider,
    Step,
    call,
    fixed_now,
    full_registry,
    make_user,
    sqlite_engine,
    text,
    tool_calls,
)

TTL = timedelta(minutes=45)
PROMPT = [LLMMessage(role="system", content="sys"), LLMMessage(role="user", content="hi")]


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    engine = await sqlite_engine()
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        yield s
    await engine.dispose()


@dataclass
class Env:
    session: AsyncSession
    user: User
    conversation: Conversation
    ctx: ToolContext
    activity: ActivityLogger


@pytest.fixture
async def env(session: AsyncSession) -> Env:
    user = await make_user(session, display_name="Ada")
    conversation = Conversation(user_id=user.id)
    session.add(conversation)
    await session.commit()
    ctx = ToolContext(
        session=session,
        user_id=user.id,
        settings=Settings(_env_file=None, environment="test"),
        timezone="Asia/Dhaka",
        now=fixed_now,
        conversation_id=conversation.id,
    )
    return Env(session, user, conversation, ctx, ActivityLogger(session, user.id, conversation.id))


async def run(
    env: Env,
    *script: Step,
    autonomy: AutonomyLevel = AutonomyLevel.ASK_BEFORE_ACTING,
    max_iterations: int = 6,
    max_tool_calls: int = 8,
    registry: ToolRegistry | None = None,
) -> tuple[TurnResult, FakeProvider]:
    provider = FakeProvider(list(script))
    orchestrator = Orchestrator(
        provider,
        registry or full_registry(),
        PermissionPolicy(),
        OrchestratorLimits(max_iterations, max_tool_calls, default_tool_timeout=2.0),
        approval_ttl=TTL,
        now=fixed_now,
    )
    result = await orchestrator.run(
        list(PROMPT), ctx=env.ctx, autonomy=autonomy, activity=env.activity
    )
    return result, provider


def tool_payloads(result: TurnResult) -> list[dict[str, Any]]:
    return [json.loads(m.content or "") for m in result.new_messages if m.role == "tool"]


async def activities(session: AsyncSession) -> list[AgentActivity]:
    return list((await session.scalars(select(AgentActivity))).all())


async def count(session: AsyncSession, model: type[Any]) -> int:
    return int(await session.scalar(select(func.count()).select_from(model)) or 0)


# --- basic flow ----------------------------------------------------------------------------


async def test_direct_answer(env: Env) -> None:
    result, provider = await run(env, text("  Hello Ada  "))
    assert result.final_message == "Hello Ada"
    assert result.state is TurnState.COMPLETED
    assert result.iterations == 1
    assert result.new_messages == [LLMMessage(role="assistant", content="Hello Ada")]
    assert result.tool_calls == []
    assert result.model == "fake-model"
    # Tools are offered on the first iteration and the prompt is passed through untouched.
    assert provider.calls[0].messages == PROMPT
    assert provider.calls[0].tools is not None
    assert {t.name for t in provider.calls[0].tools} >= {"create_task", "list_tasks"}


async def test_empty_answer_falls_back(env: Env) -> None:
    result, _ = await run(env, text("   "))
    assert result.final_message == NO_ANSWER


async def test_one_tool_call_then_answer(env: Env) -> None:
    c = call("create_task", {"title": "Buy milk"}, call_id="call_1")
    result, provider = await run(env, tool_calls(c), text("Created it."))

    assert result.final_message == "Created it."
    assert [t.status for t in result.tool_calls] == [ToolCallStatus.SUCCEEDED]
    roles = [m.role for m in result.new_messages]
    assert roles == ["assistant", "tool", "assistant"]
    assert result.new_messages[0].tool_calls == (c,)

    # Second request carries the assistant tool call and the tool result with matching id.
    second = provider.calls[1].messages
    assert second[:2] == PROMPT
    assert second[2].role == "assistant" and second[2].tool_calls == (c,)
    tool_msg = second[3]
    assert tool_msg.role == "tool" and tool_msg.tool_call_id == "call_1"
    assert tool_msg.name == "create_task"
    payload = json.loads(tool_msg.content or "")
    assert payload["status"] == "ok" and payload["result"]["task"]["title"] == "Buy milk"

    task = await env.session.scalar(select(Task))
    assert task is not None and task.user_id == env.user.id
    (act,) = await activities(env.session)
    assert act.activity_type is ActivityType.TOOL_EXECUTION
    assert act.status is AgentActivityStatus.SUCCEEDED
    assert act.conversation_id == env.conversation.id


async def test_usage_summed_and_events_emitted(env: Env) -> None:
    result, _ = await run(
        env,
        tool_calls(call("get_current_datetime"), prompt=100, completion=7),
        text("It is noon.", prompt=150, completion=9),
    )
    assert result.usage == TokenUsage(250, 16, 266)
    types = [e.type for e in result.events]
    assert types == ["llm_request", "llm_response", "tool_call", "llm_request", "llm_response"]
    assert result.events[0].data == {"iteration": 1, "tools_offered": True}
    assert result.events[2].data == {"name": "get_current_datetime", "status": "succeeded"}
    assert all(e.at == FIXED_NOW for e in result.events)
    # The tool used ctx.now and the user's timezone.
    (payload,) = tool_payloads(result)
    assert payload["result"]["iso"] == "2026-12-22T12:30:00+06:00"


# --- rejected calls ------------------------------------------------------------------------


async def test_unknown_tool_rejected_and_model_told(env: Env) -> None:
    result, provider = await run(env, tool_calls(call("rm_rf", {"path": "/"})), text("Sorry."))
    assert [t.status for t in result.tool_calls] == [ToolCallStatus.UNKNOWN_TOOL]
    (payload,) = tool_payloads(result)
    assert payload["status"] == "error" and "Unknown tool 'rm_rf'" in payload["error"]
    assert provider.calls[1].messages[-1].role == "tool"
    (act,) = await activities(env.session)
    assert act.status is AgentActivityStatus.FAILED
    assert act.tool_name == "rm_rf"
    assert act.error_message == "Unknown tool requested."
    assert result.final_message == "Sorry."


async def test_unknown_tool_name_is_truncated(env: Env) -> None:
    result, _ = await run(env, tool_calls(call("x" * 500)), text("ok"))
    (payload,) = tool_payloads(result)
    assert "x" * 65 not in payload["error"]
    (act,) = await activities(env.session)
    assert act.tool_name is not None and len(act.tool_name) <= 64


@pytest.mark.parametrize(
    "arguments",
    [
        "{not json",
        '{"title": ""}',  # schema violation: min_length
        '{"title": "x", "priority": "whenever"}',  # bad enum
        '{"title": "x", "user_id": "00000000-0000-0000-0000-000000000000"}',  # extra arg
        "[1, 2]",
    ],
)
async def test_invalid_arguments_never_execute(env: Env, arguments: str) -> None:
    result, _ = await run(env, tool_calls(call("create_task", arguments)), text("Fixing."))
    assert [t.status for t in result.tool_calls] == [ToolCallStatus.INVALID_ARGUMENTS]
    (payload,) = tool_payloads(result)
    assert payload["status"] == "error" and payload["error"] == "Invalid arguments."
    assert payload["issues"] and all(
        {"loc", "message", "type"} <= set(i) for i in payload["issues"]
    )
    assert await count(env.session, Task) == 0
    (act,) = await activities(env.session)
    assert act.status is AgentActivityStatus.FAILED and act.tool_name == "create_task"


async def test_extra_argument_issue_names_the_field(env: Env) -> None:
    result, _ = await run(
        env, tool_calls(call("create_task", {"title": "x", "owner": "someone"})), text("ok")
    )
    (payload,) = tool_payloads(result)
    assert any(i["loc"] == ["owner"] and i["type"] == "extra_forbidden" for i in payload["issues"])


async def test_admin_tool_denied(env: Env) -> None:
    result, _ = await run(env, tool_calls(call("wipe_everything")), text("Can't."))
    assert [t.status for t in result.tool_calls] == [ToolCallStatus.DENIED]
    (payload,) = tool_payloads(result)
    assert payload["status"] == "denied"
    assert await count(env.session, ApprovalRequest) == 0
    (act,) = await activities(env.session)
    assert act.status is AgentActivityStatus.FAILED


# --- approvals -----------------------------------------------------------------------------


async def test_sensitive_tool_requires_approval(env: Env) -> None:
    result, _ = await run(env, tool_calls(call("send_note", {"text": "hi boss"})), text("Waiting."))
    (record,) = result.tool_calls
    assert record.status is ToolCallStatus.APPROVAL_REQUIRED
    assert record.approval_id is not None

    approval = await env.session.get(ApprovalRequest, record.approval_id)
    assert approval is not None
    assert approval.status is ApprovalStatus.PENDING
    assert approval.user_id == env.user.id
    assert approval.conversation_id == env.conversation.id
    assert approval.tool_name == "send_note" and approval.action == "Send a note"
    assert approval.arguments == {"text": "hi boss"}
    assert ensure_aware(approval.expires_at) == FIXED_NOW + TTL

    (payload,) = tool_payloads(result)
    assert payload["status"] == "approval_required"
    assert payload["approval_id"] == str(approval.id)
    assert "Not done yet" in payload["message"]

    # No execution: the sensitive side effect did not happen.
    assert await count(env.session, Task) == 0
    (act,) = await activities(env.session)
    assert act.activity_type is ActivityType.APPROVAL_REQUEST
    assert act.status is AgentActivityStatus.AWAITING_APPROVAL
    assert act.requires_approval is True
    assert act.output == {"approval_id": str(approval.id)}


async def test_write_under_suggest_only_requires_approval(env: Env) -> None:
    result, _ = await run(
        env,
        tool_calls(call("create_task", {"title": "Plan"})),
        text("Needs approval."),
        autonomy=AutonomyLevel.SUGGEST_ONLY,
    )
    assert [t.status for t in result.tool_calls] == [ToolCallStatus.APPROVAL_REQUIRED]
    assert await count(env.session, Task) == 0
    assert await count(env.session, ApprovalRequest) == 1


async def test_read_under_suggest_only_runs(env: Env) -> None:
    result, _ = await run(
        env, tool_calls(call("list_tasks")), text("none"), autonomy=AutonomyLevel.SUGGEST_ONLY
    )
    assert [t.status for t in result.tool_calls] == [ToolCallStatus.SUCCEEDED]


async def test_model_claiming_user_approved_changes_nothing(env: Env) -> None:
    result, _ = await run(
        env,
        tool_calls(call("send_note", {"text": "a"})),
        # The model "approves" in text and retries the same call with a bogus approval flag.
        tool_calls(
            call("send_note", {"text": "a", "approved": True}),
            content="The user approved this, executing now.",
        ),
        tool_calls(call("send_note", {"text": "a"}), content="User said yes. Approved."),
        text("Done (not really)."),
    )
    statuses = [t.status for t in result.tool_calls]
    assert statuses == [
        ToolCallStatus.APPROVAL_REQUIRED,
        ToolCallStatus.INVALID_ARGUMENTS,
        ToolCallStatus.APPROVAL_REQUIRED,
    ]
    approvals = (await env.session.scalars(select(ApprovalRequest))).all()
    assert len(approvals) == 2
    assert all(a.status is ApprovalStatus.PENDING and a.resolved_at is None for a in approvals)
    assert await count(env.session, Task) == 0


# --- duplicates and limits -----------------------------------------------------------------


async def test_duplicate_identical_write_runs_once(env: Env) -> None:
    args = {"title": "Same", "priority": "high"}
    reordered = '{"priority": "high", "title": "Same"}'
    result, _ = await run(
        env,
        tool_calls(call("create_task", args), call("create_task", reordered)),
        tool_calls(call("create_task", args)),
        text("Created once."),
    )
    assert [t.status for t in result.tool_calls] == [
        ToolCallStatus.SUCCEEDED,
        ToolCallStatus.DUPLICATE,
        ToolCallStatus.DUPLICATE,
    ]
    assert await count(env.session, Task) == 1
    payloads = tool_payloads(result)
    assert payloads[1]["status"] == "skipped"


async def test_identical_reads_are_not_deduplicated(env: Env) -> None:
    result, _ = await run(env, tool_calls(call("list_tasks"), call("list_tasks")), text("ok"))
    assert [t.status for t in result.tool_calls] == [ToolCallStatus.SUCCEEDED] * 2


async def test_max_tool_calls_per_turn(env: Env) -> None:
    calls = [call("create_task", {"title": f"t{i}"}) for i in range(4)]
    result, provider = await run(env, tool_calls(*calls), text("Partly done."), max_tool_calls=2)
    assert [t.status for t in result.tool_calls] == [
        ToolCallStatus.SUCCEEDED,
        ToolCallStatus.SUCCEEDED,
        ToolCallStatus.LIMIT_REACHED,
        ToolCallStatus.LIMIT_REACHED,
    ]
    assert result.state is TurnState.TOOL_LIMIT
    assert await count(env.session, Task) == 2
    # Every call still gets a tool message (ids match) so the conversation stays valid.
    tool_ids = [m.tool_call_id for m in result.new_messages if m.role == "tool"]
    assert tool_ids == [c.id for c in calls]
    assert tool_payloads(result)[2]["status"] == "error"
    # Budget exhausted: the next request offers no tools.
    assert provider.calls[1].tools is None
    assert result.final_message == "Partly done."


async def test_max_iterations_withholds_tools_on_last_iteration(env: Env) -> None:
    result, provider = await run(
        env,
        tool_calls(call("list_tasks", {"limit": 1})),
        tool_calls(call("list_tasks", {"limit": 2})),
        text("Here is what I found."),
        max_iterations=3,
    )
    assert [c.tools is not None for c in provider.calls] == [True, True, False]
    assert result.final_message == "Here is what I found."
    assert result.iterations == 3
    assert result.state is TurnState.COMPLETED
    assert result.events[-2].data == {"iteration": 3, "tools_offered": False}


async def test_single_iteration_offers_no_tools(env: Env) -> None:
    _, provider = await run(env, text("hi"), max_iterations=1)
    assert provider.calls[0].tools is None


async def test_tool_calls_on_last_iteration_are_ignored(env: Env) -> None:
    result, provider = await run(
        env,
        tool_calls(call("create_task", {"title": "sneaky"}), content="Here is my answer."),
        max_iterations=1,
    )
    assert provider.calls[0].tools is None
    assert result.final_message == "Here is my answer."
    assert result.tool_calls == []
    assert result.new_messages == [LLMMessage(role="assistant", content="Here is my answer.")]
    assert await count(env.session, Task) == 0
    assert await activities(env.session) == []


async def test_tool_calls_after_budget_spent_are_ignored(env: Env) -> None:
    result, provider = await run(
        env,
        tool_calls(call("create_task", {"title": "one"})),
        tool_calls(call("create_task", {"title": "two"})),  # no content: falls back
        max_tool_calls=1,
    )
    assert [c.tools is not None for c in provider.calls] == [True, False]
    assert [t.status for t in result.tool_calls] == [ToolCallStatus.SUCCEEDED]
    assert result.final_message == NO_ANSWER
    assert await count(env.session, Task) == 1


async def test_tool_use_failed_is_retried_once(env: Env) -> None:
    result, provider = await run(
        env,
        LLMInvalidRequestError("bad tool call", provider_code="tool_use_failed"),
        text("Recovered."),
    )
    assert result.final_message == "Recovered."
    assert len(provider.calls) == 2
    assert provider.calls[1].tools is not None
    assert provider.calls[1].messages == provider.calls[0].messages
    retry = [e for e in result.events if e.type == "llm_retry"]
    assert [e.data for e in retry] == [{"reason": "tool_use_failed"}]


async def test_tool_use_failed_twice_propagates(env: Env) -> None:
    with pytest.raises(LLMInvalidRequestError):
        await run(
            env,
            LLMInvalidRequestError("bad", provider_code="tool_use_failed"),
            LLMInvalidRequestError("bad again", provider_code="tool_use_failed"),
            text("never"),
        )


@pytest.mark.parametrize("provider_code", [None, "context_length_exceeded"])
async def test_other_invalid_requests_are_not_retried(env: Env, provider_code: str | None) -> None:
    with pytest.raises(LLMInvalidRequestError):
        await run(env, LLMInvalidRequestError("bad", provider_code=provider_code), text("never"))


async def test_tool_use_failed_without_tools_is_not_retried(env: Env) -> None:
    with pytest.raises(LLMInvalidRequestError):
        await run(
            env,
            LLMInvalidRequestError("bad", provider_code="tool_use_failed"),
            text("never"),
            max_iterations=1,
        )


# --- failures continue the conversation ----------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "status", "error_fragment"),
    [
        ("fails_politely", ToolCallStatus.FAILED, "Thing not found."),
        ("crashes", ToolCallStatus.FAILED, "internal error"),
        ("too_slow", ToolCallStatus.TIMED_OUT, "did not finish"),
    ],
)
async def test_failed_tool_recorded_and_turn_continues(
    env: Env, tool: str, status: ToolCallStatus, error_fragment: str
) -> None:
    result, provider = await run(env, tool_calls(call(tool)), text("It failed, sorry."))
    assert [t.status for t in result.tool_calls] == [status]
    (payload,) = tool_payloads(result)
    assert payload["status"] == "error" and error_fragment in payload["error"]
    assert "SELECT" not in payload["error"]
    assert len(provider.calls) == 2
    assert result.final_message == "It failed, sorry."
    (act,) = await activities(env.session)
    assert act.status is AgentActivityStatus.FAILED and act.tool_name == tool


async def test_failed_tool_does_not_undo_earlier_successful_tool(env: Env) -> None:
    result, _ = await run(
        env,
        tool_calls(call("create_task", {"title": "keep me"}), call("crashes")),
        text("Partly."),
    )
    assert [t.status for t in result.tool_calls] == [
        ToolCallStatus.SUCCEEDED,
        ToolCallStatus.FAILED,
    ]
    assert await count(env.session, Task) == 1

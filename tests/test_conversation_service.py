"""ConversationService: one chat turn end-to-end on SQLite with a scripted provider."""

import json
import uuid
from collections.abc import AsyncIterator
from datetime import time
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.orchestrator import ToolCallStatus, TurnState
from app.agent.policy import PermissionPolicy
from app.agent.prompts import CHANNEL_STYLE, SYSTEM_PROMPT
from app.ai.errors import LLMProviderError, LLMRateLimitError
from app.conversations.service import TITLE_LENGTH, AgentTimeoutError, ConversationService
from app.core.config import Settings
from app.core.errors import NotFoundError
from app.models import (
    ActivityType,
    AgentActivity,
    AgentActivityStatus,
    ApprovalRequest,
    AutonomyLevel,
    Conversation,
    ConversationChannel,
    Message,
    MessageRole,
    Task,
    User,
    UserProfile,
)
from tests.fakes import (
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

Factory = async_sessionmaker[AsyncSession]


@pytest.fixture
async def factory() -> AsyncIterator[Factory]:
    engine = await sqlite_engine()
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def session(factory: Factory) -> AsyncIterator[AsyncSession]:
    async with factory() as s:
        yield s


@pytest.fixture
async def user(session: AsyncSession) -> User:
    return await make_user(session, display_name="Ada")


def settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, environment="test", **overrides)


def service(
    session: AsyncSession, user: User, *script: Step, delay: float = 0.0, **overrides: Any
) -> tuple[ConversationService, FakeProvider]:
    provider = FakeProvider(list(script), delay=delay)
    svc = ConversationService(
        session=session,
        user=user,
        settings=settings(**overrides),
        provider=provider,
        registry=full_registry(),
        policy=PermissionPolicy(),
        now=fixed_now,
    )
    return svc, provider


async def stored_messages(factory: Factory, conversation_id: Any) -> list[Message]:
    async with factory() as s:
        rows = await s.scalars(
            select(Message)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.sequence)
        )
        return list(rows.all())


async def stored_activities(factory: Factory) -> list[AgentActivity]:
    async with factory() as s:
        return list((await s.scalars(select(AgentActivity))).all())


async def count(factory: Factory, model: type[Any]) -> int:
    async with factory() as s:
        return int(await s.scalar(select(func.count()).select_from(model)) or 0)


# --- successful turns ----------------------------------------------------------------------


async def test_first_message_creates_conversation_with_title(
    session: AsyncSession, user: User, factory: Factory
) -> None:
    svc, _ = service(session, user, text("Hi Ada!"))
    outcome = await svc.send_message("  Hello\n  there  ")
    assert outcome.conversation.user_id == user.id
    assert outcome.conversation.title == "Hello there"
    assert outcome.conversation.last_message_at is not None
    assert (
        outcome.user_message.sequence == 1 and outcome.user_message.content == "  Hello\n  there  "
    )
    assert outcome.assistant_message.sequence == 2
    assert outcome.assistant_message.content == "Hi Ada!"
    assert await count(factory, Conversation) == 1


async def test_long_first_message_title_is_truncated(session: AsyncSession, user: User) -> None:
    svc, _ = service(session, user, text("ok"))
    outcome = await svc.send_message("word " * 100)
    title = outcome.conversation.title
    assert title is not None and len(title) <= TITLE_LENGTH and title.endswith("…")


async def test_turn_with_tools_stores_ordered_messages_with_meta(
    session: AsyncSession, user: User, factory: Factory
) -> None:
    c1 = call("create_task", {"title": "Buy milk"}, call_id="c1")
    c2 = call("list_tasks", call_id="c2")
    svc, _ = service(
        session,
        user,
        tool_calls(c1, c2, prompt=20, completion=3),
        text("Done: Buy milk.", prompt=30, completion=4),
    )
    outcome = await svc.send_message("add buy milk")
    assert outcome.result.state is TurnState.COMPLETED
    assert [t.status for t in outcome.tool_calls] == [ToolCallStatus.SUCCEEDED] * 2

    msgs = await stored_messages(factory, outcome.conversation.id)
    assert [m.sequence for m in msgs] == [1, 2, 3, 4, 5]
    assert [m.role for m in msgs] == [
        MessageRole.USER,
        MessageRole.ASSISTANT,
        MessageRole.TOOL,
        MessageRole.TOOL,
        MessageRole.ASSISTANT,
    ]
    assert msgs[1].content == ""
    assert msgs[1].meta == {
        "tool_calls": [
            {"id": "c1", "name": "create_task", "arguments": '{"title": "Buy milk"}'},
            {"id": "c2", "name": "list_tasks", "arguments": "{}"},
        ]
    }
    assert msgs[2].meta == {"tool_call_id": "c1", "tool_name": "create_task"}
    assert json.loads(msgs[2].content)["status"] == "ok"
    assert msgs[3].meta == {"tool_call_id": "c2", "tool_name": "list_tasks"}
    assert msgs[4].content == "Done: Buy milk."
    assert msgs[4].token_usage == {
        "prompt_tokens": 50,
        "completion_tokens": 7,
        "total_tokens": 57,
        "model": "fake-model",
    }
    assert all(m.token_usage is None for m in msgs[:4])
    assert outcome.assistant_message.id == msgs[4].id

    async with factory() as s:
        conv = await s.get(Conversation, outcome.conversation.id)
        assert conv is not None and conv.message_count == 5
    assert await count(factory, Task) == 1


async def test_history_from_previous_turns_is_sent(session: AsyncSession, user: User) -> None:
    c1 = call("list_tasks", call_id="c1")
    svc, provider = service(
        session, user, tool_calls(c1), text("You have none."), text("Still none.")
    )
    first = await svc.send_message("what tasks?")
    second = await svc.send_message("and now?", conversation_id=first.conversation.id)

    assert [m.sequence for m in (second.user_message, second.assistant_message)] == [5, 6]
    sent = provider.calls[-1].messages
    assert [m.role for m in sent] == ["system", "user", "assistant", "tool", "assistant", "user"]
    assert sent[1].content == "what tasks?"
    assert sent[2].tool_calls == (c1,)
    assert sent[3].tool_call_id == "c1" and sent[3].name == "list_tasks"
    assert sent[4].content == "You have none."
    assert sent[-1].content == "and now?"
    # Title stays as set by the first message.
    assert second.conversation.title == "what tasks?"


async def test_history_respects_message_limit(session: AsyncSession, user: User) -> None:
    svc, provider = service(
        session, user, text("a1"), text("a2"), text("a3"), context_max_history_messages=2
    )
    first = await svc.send_message("q1")
    await svc.send_message("q2", conversation_id=first.conversation.id)
    await svc.send_message("q3", conversation_id=first.conversation.id)
    sent = provider.calls[-1].messages
    assert [m.content for m in sent[1:]] == ["q2", "a2", "q3"]


async def test_system_prompt_uses_profile_and_name(session: AsyncSession, user: User) -> None:
    session.add(
        UserProfile(
            user_id=user.id,
            timezone="Asia/Dhaka",
            workday_start=time(9),
            workday_end=time(17),
        )
    )
    await session.commit()
    svc, provider = service(session, user, text("hi"))
    await svc.send_message("hello")
    system = provider.calls[0].messages[0]
    assert system.role == "system" and system.content is not None
    assert system.content.startswith(SYSTEM_PROMPT.splitlines()[0])
    assert "The user's name is Ada." in system.content
    assert "2026-12-22T12:30+06:00 (Tuesday)" in system.content
    assert "not set up a profile" not in system.content


async def test_no_profile_uses_default_timezone(session: AsyncSession, user: User) -> None:
    svc, provider = service(session, user, text("hi"), default_timezone="UTC")
    await svc.send_message("hello")
    content = provider.calls[0].messages[0].content or ""
    assert "2026-12-22T06:30+00:00" in content
    assert "The user has not set up a profile yet." in content


async def test_suggest_only_profile_creates_approval(
    session: AsyncSession, user: User, factory: Factory
) -> None:
    session.add(UserProfile(user_id=user.id, autonomy_level=AutonomyLevel.SUGGEST_ONLY))
    await session.commit()
    svc, _ = service(session, user, tool_calls(call("create_task", {"title": "x"})), text("ok"))
    outcome = await svc.send_message("make a task")
    (record,) = outcome.tool_calls
    assert record.status is ToolCallStatus.APPROVAL_REQUIRED and record.approval_id
    assert await count(factory, Task) == 0
    assert await count(factory, ApprovalRequest) == 1


async def test_chat_turn_activity_recorded(
    session: AsyncSession, user: User, factory: Factory
) -> None:
    svc, _ = service(session, user, tool_calls(call("get_current_datetime")), text("noon"))
    outcome = await svc.send_message("time?")
    acts = await stored_activities(factory)
    (turn,) = [a for a in acts if a.activity_type is ActivityType.CHAT_TURN]
    assert turn.status is AgentActivityStatus.SUCCEEDED
    assert turn.conversation_id == outcome.conversation.id
    assert turn.input == {"user_message_id": str(outcome.user_message.id)}
    assert turn.output is not None
    assert turn.output["state"] == "completed"
    assert turn.output["iterations"] == 2
    assert turn.output["tool_calls"] == [{"name": "get_current_datetime", "status": "succeeded"}]
    assert [e["type"] for e in turn.output["events"]] == [
        "llm_request",
        "llm_response",
        "tool_call",
        "llm_request",
        "llm_response",
    ]
    assert any(a.activity_type is ActivityType.TOOL_EXECUTION for a in acts)


async def test_other_users_conversation_not_found(
    session: AsyncSession, user: User, factory: Factory
) -> None:
    svc, _ = service(session, user, text("hi"))
    mine = await svc.send_message("mine")
    other = await make_user(session)
    svc_other, provider = service(session, other, text("never"))
    with pytest.raises(NotFoundError):
        await svc_other.send_message("hijack", conversation_id=mine.conversation.id)
    assert provider.calls == []
    assert len(await stored_messages(factory, mine.conversation.id)) == 2


# --- failures ------------------------------------------------------------------------------


async def test_llm_error_rolls_back_tool_changes_and_keeps_user_message(
    session: AsyncSession, user: User, factory: Factory
) -> None:
    svc, _ = service(
        session,
        user,
        tool_calls(call("create_task", {"title": "should vanish"})),
        LLMRateLimitError("Rate limited.", retry_after_seconds=3.0),
    )
    user_id = user.id  # the failed turn rolls back the session, expiring loaded objects
    with pytest.raises(LLMRateLimitError) as info:
        await svc.send_message("make a task")
    details = info.value.details
    assert details["retry_after_seconds"] == 3.0
    conv_id = details["conversation_id"]

    assert await count(factory, Task) == 0
    msgs = await stored_messages(factory, uuid.UUID(conv_id))
    assert [(m.sequence, m.role, m.content) for m in msgs] == [(1, MessageRole.USER, "make a task")]
    async with factory() as s:
        conv = await s.get(Conversation, uuid.UUID(conv_id))
        assert conv is not None and conv.title == "make a task" and conv.user_id == user_id
        assert conv.message_count == 1
    acts = await stored_activities(factory)
    # The tool execution record was rolled back with the tool's changes.
    assert [(a.activity_type, a.status) for a in acts] == [
        (ActivityType.CHAT_TURN, AgentActivityStatus.FAILED)
    ]
    assert acts[0].output == {"error_code": "rate_limited"}
    assert acts[0].error_message == "Rate limited."


async def test_llm_error_in_existing_conversation_appends_user_message(
    session: AsyncSession, user: User, factory: Factory
) -> None:
    svc, _ = service(session, user, text("first answer"), LLMProviderError("Upstream failed."))
    first = await svc.send_message("one")
    with pytest.raises(LLMProviderError) as info:
        await svc.send_message("two", conversation_id=first.conversation.id)
    assert info.value.details == {"conversation_id": str(first.conversation.id)}
    msgs = await stored_messages(factory, first.conversation.id)
    assert [(m.sequence, m.content) for m in msgs] == [(1, "one"), (2, "first answer"), (3, "two")]
    assert await count(factory, Conversation) == 1


async def test_turn_timeout(session: AsyncSession, user: User, factory: Factory) -> None:
    svc, _ = service(
        session,
        user,
        tool_calls(call("create_task", {"title": "slow"})),
        text("too late"),
        delay=0.2,
        agent_turn_timeout_seconds=0.3,
    )
    with pytest.raises(AgentTimeoutError) as info:
        await svc.send_message("slow please")
    assert info.value.status_code == 504
    assert info.value.code == "agent_timeout"
    conv_id = info.value.details["conversation_id"]
    assert await count(factory, Task) == 0
    msgs = await stored_messages(factory, uuid.UUID(conv_id))
    assert [m.content for m in msgs] == ["slow please"]
    acts = await stored_activities(factory)
    assert [(a.activity_type, a.status) for a in acts] == [
        (ActivityType.CHAT_TURN, AgentActivityStatus.FAILED)
    ]
    assert acts[0].output == {"error_code": "agent_timeout"}


async def test_create_conversation_without_message(
    session: AsyncSession, user: User, factory: Factory
) -> None:
    svc, provider = service(session, user)
    conv = await svc.create_conversation("Planning")
    assert conv.title == "Planning" and conv.message_count == 0
    assert provider.calls == []
    # A later first message keeps the explicit title.
    svc2, _ = service(session, user, text("ok"))
    outcome = await svc2.send_message("hello", conversation_id=conv.id)
    assert outcome.conversation.title == "Planning"
    assert outcome.user_message.sequence == 1


async def test_untitled_conversation_gets_title_from_first_message(
    session: AsyncSession, user: User
) -> None:
    svc, _ = service(session, user, text("ok"))
    conv = await svc.create_conversation(None)
    outcome = await svc.send_message("first words", conversation_id=conv.id)
    assert outcome.conversation.title == "first words"


async def test_explicit_title_used_at_creation(session: AsyncSession, user: User) -> None:
    svc, _ = service(session, user, text("ok"))
    outcome = await svc.send_message("hello there", title="My plan")
    assert outcome.conversation.title == "My plan"


async def test_failed_turn_keeps_explicit_title(
    session: AsyncSession, user: User, factory: Factory
) -> None:
    svc, _ = service(session, user, LLMProviderError("Upstream failed."))
    with pytest.raises(LLMProviderError) as info:
        await svc.send_message("hello", title="Kept title")
    async with factory() as s:
        conv = await s.get(Conversation, uuid.UUID(info.value.details["conversation_id"]))
        assert conv is not None and conv.title == "Kept title"


async def test_rollback_failure_invalidates_session_and_reraises(
    session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, _ = service(session, user, LLMRateLimitError("Rate limited."))
    invalidated: list[bool] = []

    async def broken_rollback() -> None:
        raise RuntimeError("connection is broken")

    real_invalidate = session.invalidate

    async def spy_invalidate() -> None:
        invalidated.append(True)
        await real_invalidate()

    monkeypatch.setattr(session, "rollback", broken_rollback)
    monkeypatch.setattr(session, "invalidate", spy_invalidate)
    with pytest.raises(LLMRateLimitError) as info:
        await svc.send_message("hello")
    assert invalidated == [True]
    # The failure record was skipped (no usable session), so no conversation_id was added.
    assert "conversation_id" not in (info.value.details or {})


# --- channel (Phase 4) ---------------------------------------------------------------------

TELEGRAM_STYLE = CHANNEL_STYLE["telegram"]


async def stored_channel(factory: Factory, conversation_id: Any) -> ConversationChannel:
    async with factory() as s:
        conv = await s.get(Conversation, uuid.UUID(str(conversation_id)))
        assert conv is not None
        return conv.channel


def system_prompt(provider: FakeProvider, index: int = 0) -> str:
    system = provider.calls[index].messages[0]
    assert system.role == "system"
    return system.content or ""


async def test_default_channel_is_api_without_telegram_style(
    session: AsyncSession, user: User, factory: Factory
) -> None:
    svc, provider = service(session, user, text("hi"))
    outcome = await svc.send_message("hello")
    assert outcome.conversation.channel is ConversationChannel.API
    assert await stored_channel(factory, outcome.conversation.id) is ConversationChannel.API
    assert TELEGRAM_STYLE not in system_prompt(provider)


async def test_telegram_channel_persists_on_create_and_styles_prompt(
    session: AsyncSession, user: User, factory: Factory
) -> None:
    svc, provider = service(session, user, text("hi"))
    outcome = await svc.send_message("hello", channel=ConversationChannel.TELEGRAM)
    assert outcome.conversation.channel is ConversationChannel.TELEGRAM
    assert await stored_channel(factory, outcome.conversation.id) is ConversationChannel.TELEGRAM
    prompt = system_prompt(provider)
    assert prompt.startswith(SYSTEM_PROMPT.splitlines()[0])
    assert prompt.endswith(TELEGRAM_STYLE)


async def test_failed_turn_recreates_conversation_with_channel(
    session: AsyncSession, user: User, factory: Factory
) -> None:
    svc, _ = service(session, user, LLMProviderError("Upstream failed."))
    with pytest.raises(LLMProviderError) as info:
        await svc.send_message("hello", channel=ConversationChannel.TELEGRAM)
    conv_id = info.value.details["conversation_id"]
    assert await stored_channel(factory, conv_id) is ConversationChannel.TELEGRAM
    msgs = await stored_messages(factory, uuid.UUID(conv_id))
    assert [m.content for m in msgs] == ["hello"]


async def test_failed_turn_default_channel_is_api(
    session: AsyncSession, user: User, factory: Factory
) -> None:
    svc, _ = service(session, user, LLMProviderError("Upstream failed."))
    with pytest.raises(LLMProviderError) as info:
        await svc.send_message("hello")
    assert (
        await stored_channel(factory, info.value.details["conversation_id"])
        is ConversationChannel.API
    )


async def test_existing_api_conversation_keeps_channel(
    session: AsyncSession, user: User, factory: Factory
) -> None:
    svc, provider = service(session, user, text("a1"), text("a2"))
    first = await svc.send_message("q1")
    second = await svc.send_message(
        "q2", conversation_id=first.conversation.id, channel=ConversationChannel.TELEGRAM
    )
    assert second.conversation.channel is ConversationChannel.API
    assert await stored_channel(factory, first.conversation.id) is ConversationChannel.API
    assert TELEGRAM_STYLE not in system_prompt(provider, 1)


async def test_existing_telegram_conversation_keeps_channel_and_style(
    session: AsyncSession, user: User, factory: Factory
) -> None:
    svc, provider = service(session, user, text("a1"), text("a2"))
    first = await svc.send_message("q1", channel=ConversationChannel.TELEGRAM)
    # The default channel argument (API) does not change an existing conversation.
    second = await svc.send_message("q2", conversation_id=first.conversation.id)
    assert second.conversation.channel is ConversationChannel.TELEGRAM
    assert await stored_channel(factory, first.conversation.id) is ConversationChannel.TELEGRAM
    assert system_prompt(provider, 1).endswith(TELEGRAM_STYLE)


async def test_failed_turn_on_existing_conversation_keeps_channel(
    session: AsyncSession, user: User, factory: Factory
) -> None:
    svc, _ = service(session, user, text("a1"), LLMProviderError("Upstream failed."))
    first = await svc.send_message("q1", channel=ConversationChannel.TELEGRAM)
    with pytest.raises(LLMProviderError):
        await svc.send_message("q2", conversation_id=first.conversation.id)
    assert await stored_channel(factory, first.conversation.id) is ConversationChannel.TELEGRAM
    assert await count(factory, Conversation) == 1

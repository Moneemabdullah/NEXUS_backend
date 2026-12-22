"""Telegram update handler: commands, linking, agent turns through ConversationService,
approval notifications and callbacks. FakeBot + FakeProvider; no network."""

import uuid
from datetime import date, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.policy import PermissionPolicy
from app.agent.prompts import CHANNEL_STYLE
from app.agent.tools.builtin import build_default_registry
from app.agent.tools.registry import ToolRegistry
from app.ai.errors import (
    LLMAuthenticationError,
    LLMNotConfiguredError,
    LLMProviderError,
    LLMRateLimitError,
)
from app.ai.types import LLMResponse
from app.conversations.repository import ConversationBusyError
from app.conversations.service import AgentTimeoutError
from app.core.config import Settings
from app.models import (
    ActivityType,
    AgentActivity,
    ApprovalRequest,
    Conversation,
    ConversationChannel,
    ConversationStatus,
    Notification,
    Priority,
    Schedule,
    Task,
    TaskStatus,
    TelegramAccount,
    User,
)
from app.telegram import approvals, handler
from app.telegram.errors import TelegramError
from app.telegram.formatting import MAX_MESSAGE_LENGTH
from app.telegram.handler import TelegramDeps, handle_update
from app.telegram.linking import TelegramAccountConflictError, TelegramLinkService
from tests.fakes import (
    FIXED_NOW,
    FakeProvider,
    call,
    fixed_now,
    full_registry,
    make_user,
    text,
    tool_calls,
)
from tests.telegram_fakes import (
    OWNER_TG_ID,
    STRANGER_TG_ID,
    FakeBot,
    callback_update,
    message_update,
    parse,
)

SECRET_KEY = "gsk_test_secret_value_123"  # noqa: S105  (fake)


def make_deps(
    session: AsyncSession,
    *,
    bot: FakeBot | None = None,
    provider: FakeProvider | None = None,
    registry: ToolRegistry | None = None,
    **overrides: Any,
) -> TelegramDeps:
    values: dict[str, Any] = {"environment": "test", "log_level": "WARNING"}
    values.update(overrides)
    return TelegramDeps(
        session=session,
        settings=Settings(_env_file=None, **values),
        bot=bot or FakeBot(),
        provider=provider or FakeProvider(),
        registry=registry or build_default_registry(),
        policy=PermissionPolicy(),
        now=fixed_now,
    )


async def link(
    session: AsyncSession, user: User, tg_id: int = OWNER_TG_ID, **fields: Any
) -> TelegramAccount:
    account = TelegramAccount(
        user_id=user.id,
        telegram_user_id=tg_id,
        telegram_chat_id=tg_id,
        username="owner",
        first_name="Owner",
        linked_at=FIXED_NOW,
        **fields,
    )
    session.add(account)
    await session.commit()
    return account


async def owner(session: AsyncSession) -> tuple[User, TelegramAccount]:
    user = await make_user(session, display_name="Alice")
    return user, await link(session, user)


async def reload_account(session: AsyncSession, user_id: uuid.UUID) -> TelegramAccount:
    account = await session.scalar(
        select(TelegramAccount)
        .where(TelegramAccount.user_id == user_id)
        .execution_options(populate_existing=True)
    )
    assert account is not None
    return account


async def send(deps: TelegramDeps, update_id: int, body: str, **kwargs: Any) -> str:
    return await handle_update(parse(message_update(update_id, body, **kwargs)), deps)


# --- ignored senders ------------------------------------------------------------------------


async def test_group_chat_is_ignored_without_reply(db_session: AsyncSession) -> None:
    await owner(db_session)
    deps = make_deps(db_session)
    assert await send(deps, 1, "hello", chat_id=-100, chat_type="group") == "ignored:not_private"
    assert await send(deps, 2, "/tasks", chat_type="supergroup") == "ignored:not_private"
    assert deps.bot.calls == []  # type: ignore[attr-defined]


async def test_private_chat_with_other_id_is_ignored(db_session: AsyncSession) -> None:
    await owner(db_session)
    deps = make_deps(db_session)
    assert await send(deps, 1, "hello", chat_id=OWNER_TG_ID + 1) == "ignored:not_private"


async def test_bot_and_missing_sender_are_ignored(db_session: AsyncSession) -> None:
    deps = make_deps(db_session)
    raw = message_update(1, "hi")
    raw["message"]["from"]["is_bot"] = True
    assert await handle_update(parse(raw), deps) == "ignored:bot"
    raw = message_update(2, "hi")
    del raw["message"]["from"]
    assert await handle_update(parse(raw), deps) == "ignored:no_sender"
    assert await handle_update(parse({"update_id": 3}), deps) == "ignored:unsupported"
    assert deps.bot.calls == []  # type: ignore[attr-defined]


# --- unlinked senders -----------------------------------------------------------------------


async def test_unlinked_sender_never_reaches_llm_or_tools(db_session: AsyncSession) -> None:
    user, _ = await owner(db_session)
    db_session.add(Task(user_id=user.id, title="Owner secret task"))
    await db_session.commit()
    bot, provider = FakeBot(), FakeProvider()
    deps = make_deps(db_session, bot=bot, provider=provider)

    for i, body in enumerate(["what are my tasks?", "/tasks", "/today", "/briefing", "/status"]):
        assert await send(deps, i, body, user_id=STRANGER_TG_ID) == "ignored:unlinked"

    assert provider.calls == []
    assert all("This is a private NEXUS bot" in t for t in bot.texts)
    assert not any("Owner secret task" in t for t in bot.texts)
    count = await db_session.scalar(select(AgentActivity.id).limit(1))
    assert count is None


@pytest.mark.parametrize("command", ["/start", "/help", "/link", "/START@nexus_test_bot"])
async def test_unlinked_link_instructions(db_session: AsyncSession, command: str) -> None:
    bot = FakeBot()
    deps = make_deps(db_session, bot=bot)
    outcome = await send(deps, 1, command, user_id=STRANGER_TG_ID)
    assert outcome.startswith("command:/") and outcome.endswith(":unlinked")
    assert "/api/v1/integrations/telegram/link-code" in bot.texts[0]
    assert "/start" in bot.texts[0]


async def test_start_with_valid_code_links(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    deps = make_deps(db_session)
    issued = await TelegramLinkService(db_session, deps.settings, fixed_now).issue_code(user.id)

    outcome = await send(deps, 1, f"/start {issued.code}")

    assert outcome == "command:/start:linked"
    assert "✅ Telegram is linked to your NEXUS account." in deps.bot.texts[0]  # type: ignore[attr-defined]
    assert "/help" in deps.bot.texts[0]  # type: ignore[attr-defined]
    account = await reload_account(db_session, user.id)
    assert account.is_active and account.telegram_user_id == OWNER_TG_ID


async def test_start_with_invalid_code(db_session: AsyncSession) -> None:
    deps = make_deps(db_session)
    outcome = await send(deps, 1, "/start not-a-real-code-at-all-1234567890")
    assert outcome == "command:/start:invalid_code"
    assert deps.bot.texts == [  # type: ignore[attr-defined]
        "That link code is invalid or has expired. Create a new one in the NEXUS admin panel."
    ]


async def test_start_conflict_is_generic(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def conflict(self: TelegramLinkService, code: str, **_: Any) -> TelegramAccount:
        raise TelegramAccountConflictError("internal detail")

    monkeypatch.setattr(TelegramLinkService, "redeem", conflict)
    deps = make_deps(db_session)
    assert await send(deps, 1, "/start somecode") == "command:/start:conflict"
    assert "internal detail" not in deps.bot.texts[0]  # type: ignore[attr-defined]


# --- linked commands ------------------------------------------------------------------------


async def test_linked_simple_commands(db_session: AsyncSession) -> None:
    user, account = await owner(db_session)
    bot, provider = FakeBot(), FakeProvider()
    deps = make_deps(db_session, bot=bot, provider=provider)

    assert await send(deps, 1, "/start") == "command:/start"
    assert "Welcome back" in bot.texts[-1]
    assert await send(deps, 2, "/help@nexus_test_bot") == "command:/help"
    assert "/tasks" in bot.texts[-1] and "/unlink" in bot.texts[-1]
    assert await send(deps, 3, "/link") == "command:/link"
    assert "already linked" in bot.texts[-1] and "/unlink" in bot.texts[-1]
    assert await send(deps, 4, "/whatever") == "command:unknown"
    assert provider.calls == []

    account = await reload_account(db_session, user.id)
    assert account.last_interaction_at is not None


async def test_new_resets_conversation(db_session: AsyncSession) -> None:
    user, account = await owner(db_session)
    conversation = Conversation(user_id=user.id, channel=ConversationChannel.TELEGRAM)
    db_session.add(conversation)
    await db_session.flush()
    account.conversation_id = conversation.id
    await db_session.commit()
    deps = make_deps(db_session)
    assert await send(deps, 1, "/new") == "command:/new"
    assert (await reload_account(db_session, user.id)).conversation_id is None


async def test_status_shows_no_secrets(db_session: AsyncSession) -> None:
    user, account = await owner(db_session)
    conversation = Conversation(user_id=user.id, title="Plan <week>")
    db_session.add(conversation)
    await db_session.flush()
    account.conversation_id = conversation.id
    await db_session.commit()
    bot = FakeBot()
    deps = make_deps(db_session, bot=bot, groq_api_key=SECRET_KEY)

    assert await send(deps, 1, "/status") == "command:/status"
    body = bot.texts[0]
    assert "Owner (@owner)" in body
    assert "AI provider configured: yes" in body
    assert "Environment: test" in body
    assert "Plan &lt;week&gt;" in body
    assert SECRET_KEY not in body
    assert str(user.id) not in body and str(conversation.id) not in body
    assert str(OWNER_TG_ID) not in body

    bot2 = FakeBot()
    await send(make_deps(db_session, bot=bot2), 2, "/status")
    assert "AI provider configured: no" in bot2.texts[0]


async def test_unlink_command_asks_for_confirmation(db_session: AsyncSession) -> None:
    await owner(db_session)
    bot = FakeBot()
    assert await send(make_deps(db_session, bot=bot), 1, "/unlink") == "command:/unlink"
    markup = bot.sent()[0]["reply_markup"]
    data = [b["callback_data"] for row in markup["inline_keyboard"] for b in row]
    assert data == ["unl:yes", "unl:no"]


async def test_tasks_lists_pending_via_tool_and_audits(db_session: AsyncSession) -> None:
    user, _ = await owner(db_session)
    other = await make_user(db_session)
    db_session.add_all(
        [
            Task(
                user_id=user.id,
                title="Write <report> & send",
                priority=Priority.HIGH,
                due_at=FIXED_NOW + timedelta(hours=2),
            ),
            Task(user_id=user.id, title="Stretch", priority=Priority.LOW),
            Task(
                user_id=user.id,
                title="Review PR",
                priority=Priority.MEDIUM,
                status=TaskStatus.IN_PROGRESS,
            ),
            Task(user_id=user.id, title="Old done", status=TaskStatus.DONE),
            Task(user_id=user.id, title="Dropped", status=TaskStatus.CANCELLED),
            Task(user_id=other.id, title="Bob private task"),
        ]
    )
    await db_session.commit()
    bot, provider = FakeBot(), FakeProvider()
    deps = make_deps(db_session, bot=bot, provider=provider)

    assert await send(deps, 1, "/tasks") == "command:/tasks"

    body = "\n".join(bot.texts)
    assert "Pending tasks (3)" in body
    # Due 08:30 UTC == 14:30 in Asia/Dhaka (default timezone).
    assert "🔴 Write &lt;report&gt; &amp; send — due today 14:30" in body
    assert "🟢 Stretch" in body and "🟡 Review PR" in body
    assert "Old done" not in body and "Dropped" not in body
    assert "Bob private task" not in body
    assert provider.calls == []

    activities = (
        await db_session.scalars(
            select(AgentActivity).where(AgentActivity.activity_type == ActivityType.TOOL_EXECUTION)
        )
    ).all()
    assert activities and {a.tool_name for a in activities} == {"list_tasks"}
    assert all(a.user_id == user.id for a in activities)


async def test_tasks_when_none(db_session: AsyncSession) -> None:
    await owner(db_session)
    bot = FakeBot()
    assert await send(make_deps(db_session, bot=bot), 1, "/tasks") == "command:/tasks"
    assert bot.texts == ["✅ You have no pending tasks."]


async def test_tasks_without_tool_registered(db_session: AsyncSession) -> None:
    await owner(db_session)
    bot = FakeBot()
    deps = make_deps(db_session, bot=bot, registry=ToolRegistry())
    assert await send(deps, 1, "/tasks") == "command:/tasks:error"
    assert "not available" in bot.texts[0]


async def test_today_with_schedule(db_session: AsyncSession) -> None:
    user, _ = await owner(db_session)
    other = await make_user(db_session)
    today = date(2026, 12, 22)  # local date in Asia/Dhaka at FIXED_NOW
    db_session.add_all(
        [
            Task(
                user_id=user.id,
                title="Overdue thing",
                priority=Priority.URGENT,
                due_at=FIXED_NOW - timedelta(days=2),
            ),
            Task(user_id=user.id, title="Due later today", due_at=FIXED_NOW + timedelta(hours=5)),
            Task(user_id=user.id, title="Tomorrow", due_at=FIXED_NOW + timedelta(days=1)),
            Task(
                user_id=user.id,
                title="Done today",
                status=TaskStatus.DONE,
                due_at=FIXED_NOW + timedelta(hours=1),
            ),
            Task(user_id=other.id, title="Bob today", due_at=FIXED_NOW + timedelta(hours=1)),
            Schedule(
                user_id=user.id,
                plan_date=today,
                summary="Deep work morning",
                blocks=[{"start": "09:00", "end": "11:00", "title": "Write <spec>"}],
            ),
            Schedule(user_id=other.id, plan_date=today, summary="Bob plan"),
        ]
    )
    await db_session.commit()
    bot, provider = FakeBot(), FakeProvider()

    assert await send(make_deps(db_session, bot=bot, provider=provider), 1, "/today") == (
        "command:/today"
    )
    body = "\n".join(bot.texts)
    assert "Overdue (1)" in body and "Overdue thing" in body and "⚠️ overdue" in body
    assert "Due today (1)" in body and "Due later today" in body
    assert "Tomorrow" not in body and "Done today" not in body and "Bob" not in body
    assert "Deep work morning" in body
    assert "09:00-11:00 Write &lt;spec&gt;" in body
    assert provider.calls == []


async def test_today_without_schedule(db_session: AsyncSession) -> None:
    await owner(db_session)
    bot = FakeBot()
    await send(make_deps(db_session, bot=bot), 1, "/today")
    assert "No tasks due today or overdue." in bot.texts[0]
    assert "No schedule planned for today." in bot.texts[0]


async def test_briefing_runs_through_conversation_service(db_session: AsyncSession) -> None:
    user, _ = await owner(db_session)
    provider = FakeProvider([text("Focus on **one** thing.")])
    bot = FakeBot()
    outcome = await send(make_deps(db_session, bot=bot, provider=provider), 1, "/briefing")
    assert outcome == "command:/briefing"
    assert "daily briefing" in str(provider.calls[0].messages[-1].content)
    assert bot.texts[-1] == "Focus on <b>one</b> thing."
    account = await reload_account(db_session, user.id)
    conversation = await db_session.get(Conversation, account.conversation_id)
    assert conversation is not None and conversation.channel is ConversationChannel.TELEGRAM


# --- ordinary messages ----------------------------------------------------------------------


async def test_message_runs_turn_with_continuity(db_session: AsyncSession) -> None:
    user, _ = await owner(db_session)
    provider = FakeProvider([text("Hi **there** <b>x</b>"), text("Again")])
    bot = FakeBot()
    deps = make_deps(db_session, bot=bot, provider=provider)

    assert await send(deps, 1, "hello") == "message"
    first = (await reload_account(db_session, user.id)).conversation_id
    assert first is not None
    conversation = await db_session.get(Conversation, first)
    assert conversation is not None
    assert conversation.channel is ConversationChannel.TELEGRAM
    assert conversation.user_id == user.id

    assert await send(deps, 2, "and again") == "message"
    assert (await reload_account(db_session, user.id)).conversation_id == first
    # The second turn saw the first exchange as history.
    contents = [m.content for m in provider.calls[1].messages]
    assert "hello" in contents and "and again" in contents

    system = provider.calls[0].messages[0]
    assert system.role == "system" and CHANNEL_STYLE["telegram"] in str(system.content)
    assert bot.sent("send_chat_action")[0]["action"] == "typing"
    assert bot.texts[0] == "Hi <b>there</b> &lt;b&gt;x&lt;/b&gt;"
    assert bot.texts[1] == "Again"


async def test_tool_use_creates_task_for_that_user(db_session: AsyncSession) -> None:
    user, _ = await owner(db_session)
    other = await make_user(db_session)
    provider = FakeProvider(
        [
            _tool_step("create_task", {"title": "Buy milk"}),
            text("Created **Buy milk**."),
        ]
    )
    deps = make_deps(db_session, provider=provider)
    assert await send(deps, 1, "add buy milk") == "message"
    mine = (await db_session.scalars(select(Task).where(Task.user_id == user.id))).all()
    assert [t.title for t in mine] == ["Buy milk"]
    assert (await db_session.scalars(select(Task).where(Task.user_id == other.id))).all() == []


def _tool_step(name: str, args: dict[str, Any]) -> LLMResponse:
    return tool_calls(call(name, args))


async def test_user_isolation_in_tool_results(db_session: AsyncSession) -> None:
    user, _ = await owner(db_session)
    other = await make_user(db_session)
    await link(db_session, other, tg_id=STRANGER_TG_ID)
    db_session.add_all(
        [Task(user_id=user.id, title="Alice task"), Task(user_id=other.id, title="Bob task")]
    )
    await db_session.commit()
    provider = FakeProvider([_tool_step("list_tasks", {}), text("You have one task.")])
    assert await send(make_deps(db_session, provider=provider), 1, "my tasks?") == "message"
    tool_message = provider.calls[1].messages[-1]
    assert tool_message.role == "tool"
    assert "Alice task" in str(tool_message.content)
    assert "Bob task" not in str(tool_message.content)
    bob_account = await reload_account(db_session, other.id)
    assert bob_account.conversation_id is None


async def test_archived_conversation_starts_new(db_session: AsyncSession) -> None:
    user, account = await owner(db_session)
    old = Conversation(
        user_id=user.id, channel=ConversationChannel.TELEGRAM, status=ConversationStatus.ARCHIVED
    )
    db_session.add(old)
    await db_session.flush()
    account.conversation_id = old.id
    await db_session.commit()
    old_id = old.id

    provider = FakeProvider([text("Fresh start")])
    assert await send(make_deps(db_session, provider=provider), 1, "hi") == "message"
    new_id = (await reload_account(db_session, user.id)).conversation_id
    assert new_id is not None and new_id != old_id


async def test_missing_conversation_retries_with_new(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A conversation that disappears between the check and the turn: NotFoundError -> new."""
    user, _account = await owner(db_session)
    other = await make_user(db_session)
    foreign = Conversation(user_id=other.id)  # not the owner's: the service reports not found
    db_session.add(foreign)
    await db_session.commit()

    async def stale(session: AsyncSession, user_id: uuid.UUID, cid: uuid.UUID | None) -> Any:
        return foreign.id

    monkeypatch.setattr(handler, "_usable_conversation_id", stale)
    provider = FakeProvider([text("New one")])
    assert await send(make_deps(db_session, provider=provider), 1, "hi") == "message"
    new_id = (await reload_account(db_session, user.id)).conversation_id
    assert new_id is not None and new_id != foreign.id
    conversation = await db_session.get(Conversation, new_id)
    assert conversation is not None and conversation.user_id == user.id


async def test_foreign_conversation_id_is_not_used(db_session: AsyncSession) -> None:
    user, account = await owner(db_session)
    other = await make_user(db_session)
    foreign = Conversation(user_id=other.id)
    db_session.add(foreign)
    await db_session.flush()
    account.conversation_id = foreign.id
    await db_session.commit()
    foreign_id = foreign.id

    assert await send(make_deps(db_session, provider=FakeProvider([text("ok")])), 1, "hi") == (
        "message"
    )
    assert (await reload_account(db_session, user.id)).conversation_id != foreign_id
    refreshed = await db_session.get(Conversation, foreign_id, populate_existing=True)
    assert refreshed is not None and refreshed.message_count == 0


@pytest.mark.parametrize(
    ("error", "code", "snippet"),
    [
        (ConversationBusyError("busy"), "conversation_busy", "Still working"),
        (AgentTimeoutError("slow"), "agent_timeout", "too long"),
        (LLMRateLimitError("provider says 429 key=abc"), "rate_limited", "busy"),
        (LLMNotConfiguredError("no key"), "ai_not_configured", "AI is not configured"),
        (LLMAuthenticationError("bad key sk-xyz"), "ai_not_configured", "AI is not configured"),
        (LLMProviderError("upstream body: secret stuff"), "llm_error", "Something went wrong"),
    ],
)
async def test_error_mapping(
    db_session: AsyncSession, error: Exception, code: str, snippet: str
) -> None:
    _user, _ = await owner(db_session)
    bot = FakeBot()
    deps = make_deps(db_session, bot=bot, provider=FakeProvider([error]))
    assert await send(deps, 1, "hello") == f"message:error:{code}"
    assert len(bot.texts) == 1 and snippet in bot.texts[0]
    assert str(error) not in bot.texts[0]


async def test_failed_turn_keeps_conversation_for_next_message(db_session: AsyncSession) -> None:
    user, _ = await owner(db_session)
    user_id = user.id  # the failed turn rolls back and expires loaded objects
    deps = make_deps(db_session, provider=FakeProvider([LLMProviderError("x"), text("ok now")]))
    assert await send(deps, 1, "first") == "message:error:llm_error"
    first = (await reload_account(db_session, user_id)).conversation_id
    assert first is not None
    assert await send(deps, 2, "second") == "message"
    assert (await reload_account(db_session, user_id)).conversation_id == first


async def test_too_long_message_is_refused(db_session: AsyncSession) -> None:
    await owner(db_session)
    provider = FakeProvider()
    bot = FakeBot()
    assert await send(make_deps(db_session, bot=bot, provider=provider), 1, "x" * 4001) == (
        "message:too_long"
    )
    assert provider.calls == [] and "too long" in bot.texts[0]


async def test_non_text_message(db_session: AsyncSession) -> None:
    await owner(db_session)
    raw = message_update(1, "x")
    del raw["message"]["text"]
    bot = FakeBot()
    assert await handle_update(parse(raw), make_deps(db_session, bot=bot)) == (
        "ignored:unsupported"
    )
    assert "text messages" in bot.texts[0]


async def test_inactive_user_is_refused(db_session: AsyncSession) -> None:
    user, _ = await owner(db_session)
    user.is_active = False
    await db_session.commit()
    provider = FakeProvider()
    assert await send(make_deps(db_session, provider=provider), 1, "hi") == "ignored:user_inactive"
    assert provider.calls == []


async def test_chat_action_failure_is_ignored(db_session: AsyncSession) -> None:
    await owner(db_session)
    bot = FakeBot()
    bot.fail("send_chat_action", TelegramError("nope"))
    deps = make_deps(db_session, bot=bot, provider=FakeProvider([text("fine")]))
    assert await send(deps, 1, "hi") == "message"
    assert bot.texts == ["fine"]


async def test_long_reply_is_split(db_session: AsyncSession) -> None:
    await owner(db_session)
    reply = "\n".join(f"line {i} " + "y" * 90 for i in range(120))  # ~11k characters
    bot = FakeBot()
    deps = make_deps(db_session, bot=bot, provider=FakeProvider([text(reply)]))
    assert await send(deps, 1, "long please") == "message"
    assert len(bot.texts) >= 3
    assert all(len(t) <= MAX_MESSAGE_LENGTH for t in bot.texts)
    assert "\n".join(bot.texts) == reply


async def test_approval_required_sends_buttons(db_session: AsyncSession) -> None:
    user, _ = await owner(db_session)
    provider = FakeProvider(
        [_tool_step("send_note", {"text": "hi <there>"}), text("Waiting for your approval.")]
    )
    bot = FakeBot()
    deps = make_deps(db_session, bot=bot, provider=provider, registry=full_registry())
    assert await send(deps, 1, "send a note") == "message"

    approval = await db_session.scalar(
        select(ApprovalRequest).where(ApprovalRequest.user_id == user.id)
    )
    assert approval is not None
    with_buttons = [c for c in bot.sent() if c["reply_markup"]]
    assert len(with_buttons) == 1
    keyboard = with_buttons[0]["reply_markup"]["inline_keyboard"]
    data = [b["callback_data"] for row in keyboard for b in row]
    assert data == [f"apr:a:{approval.id.hex}", f"apr:r:{approval.id.hex}"]
    assert with_buttons[0]["chat_id"] == OWNER_TG_ID
    notification = await db_session.scalar(
        select(Notification).where(Notification.user_id == user.id)
    )
    assert notification is not None
    # The note was NOT sent: the sensitive tool waits for approval.
    assert (await db_session.scalars(select(Task).where(Task.user_id == user.id))).all() == []


async def test_approval_notify_failure_does_not_fail_update(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await owner(db_session)

    def boom(approval: ApprovalRequest) -> Any:
        raise RuntimeError("draft failed")

    monkeypatch.setattr(approvals, "approval_draft", boom)
    provider = FakeProvider([_tool_step("send_note", {"text": "x"}), text("Pending.")])
    bot = FakeBot()
    deps = make_deps(db_session, bot=bot, provider=provider, registry=full_registry())
    assert await send(deps, 1, "send it") == "message"
    assert bot.texts == ["Pending."]


# --- callbacks ------------------------------------------------------------------------------


async def press(deps: TelegramDeps, data: str, **kwargs: Any) -> str:
    return await handle_update(parse(callback_update(1, data, **kwargs)), deps)


def answers(bot: FakeBot) -> list[str | None]:
    return [c["text"] for c in bot.sent("answer_callback_query")]


async def test_callback_from_unlinked_presser(db_session: AsyncSession) -> None:
    await owner(db_session)
    bot = FakeBot()
    deps = make_deps(db_session, bot=bot)
    assert await press(deps, "unl:yes", user_id=STRANGER_TG_ID) == "ignored:callback_unauthorized"
    assert answers(bot) == ["Not authorized"]
    assert bot.sent("edit_message_text") == []
    assert (await db_session.scalars(select(TelegramAccount))).one().is_active


async def test_callback_from_wrong_chat(db_session: AsyncSession) -> None:
    await owner(db_session)
    bot = FakeBot()
    outcome = await press(make_deps(db_session, bot=bot), "unl:yes", chat_id=-12345)
    assert outcome == "ignored:callback_unauthorized"
    assert answers(bot) == ["Not authorized"]


async def test_callback_unlink_yes(db_session: AsyncSession) -> None:
    user, _ = await owner(db_session)
    bot = FakeBot()
    assert await press(make_deps(db_session, bot=bot), "unl:yes") == "callback:unlink"
    assert len(answers(bot)) == 1
    assert bot.sent("edit_message_text")[0]["text"] == "Unlinked."
    (sent,) = bot.sent("send_message")
    assert sent["text"].startswith("Telegram unlinked")
    assert sent["reply_markup"] == {"remove_keyboard": True}
    assert not (await reload_account(db_session, user.id)).is_active


async def test_callback_unlink_no(db_session: AsyncSession) -> None:
    user, _ = await owner(db_session)
    bot = FakeBot()
    assert await press(make_deps(db_session, bot=bot), "unl:no") == "callback:unlink_cancelled"
    assert bot.sent("edit_message_text")[0]["text"] == "Cancelled"
    assert (await reload_account(db_session, user.id)).is_active


async def test_callback_unknown_data(db_session: AsyncSession) -> None:
    await owner(db_session)
    bot = FakeBot()
    assert await press(make_deps(db_session, bot=bot), "zzz") == "ignored:callback_unknown"
    assert answers(bot) == ["This button is no longer valid"]


async def test_callback_approval_is_dispatched(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, _ = await owner(db_session)
    seen: list[Any] = []

    async def fake(query: Any, account: TelegramAccount, deps: TelegramDeps) -> str:
        seen.append((query.data, account.user_id))
        return "callback:approval_test"

    monkeypatch.setattr(approvals, "handle_approval_callback", fake)
    data = f"apr:a:{uuid.uuid4().hex}"
    assert await press(make_deps(db_session), data) == "callback:approval_test"
    assert seen == [(data, user.id)]


async def test_callback_answer_failure_is_ignored(db_session: AsyncSession) -> None:
    await owner(db_session)
    bot = FakeBot()
    bot.fail("answer_callback_query", TelegramError("query is too old"))
    assert await press(make_deps(db_session, bot=bot), "zzz") == "ignored:callback_unknown"

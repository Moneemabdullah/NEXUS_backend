"""Phase 4 end-to-end gaps: the real webhook route (secret header, ledger, real handler) with
FakeBot and FakeProvider, plus the HTTP API's approval push, deliver_due's stuck-SENDING
recovery and the list_tasks ``pending`` filter.

Runs on SQLite and (with $TEST_DATABASE_URL) PostgreSQL. Nothing talks to Telegram or Groq.
"""

import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.database.session as session_module
from app.agent.tools.base import PermissionLevel, ToolContext, ToolError, ToolSpec
from app.agent.tools.builtin import BUILTIN_TOOLS, ListTasksArgs, list_tasks
from app.agent.tools.registry import ToolRegistry
from app.models import (
    ActivityType,
    AgentActivity,
    ApprovalRequest,
    ApprovalStatus,
    AutonomyLevel,
    Conversation,
    ConversationChannel,
    Notification,
    NotificationChannel,
    NotificationStatus,
    NotificationType,
    Task,
    TaskStatus,
    TelegramAccount,
    TelegramLinkCode,
    User,
    UserProfile,
)
from app.models.enums import TelegramUpdateStatus
from app.models.telegram import TelegramUpdate
from app.notifications.service import STUCK_SENDING_SECONDS, NotificationService
from app.telegram.dependencies import get_telegram_bot
from app.telegram.errors import TelegramForbiddenError
from tests.conftest import make_settings
from tests.fakes import (
    ALICE,
    BOB,
    TEST_TOOLS,
    FakeProvider,
    api_client,
    build_api,
    call,
    full_registry,
    text,
    tool_calls,
)
from tests.telegram_fakes import (
    OWNER_TG_ID,
    STRANGER_TG_ID,
    FakeBot,
    callback_update,
    message_update,
)

Factory = async_sessionmaker[AsyncSession]
WEBHOOK = "/api/v1/webhooks/telegram"
LINK_CODE = "/api/v1/integrations/telegram/link-code"
UNLINK = "/api/v1/integrations/telegram/unlink"
CONV = "/api/v1/conversations"
SECRET = "e2e-webhook-secret_456-abcdefghijklmnop"  # noqa: S105  (test value)
TOKEN = "123456789:AAH-e2e-token-value-0123456789abcdef"  # noqa: S105  (fake)
HOOK = {"X-Telegram-Bot-Api-Secret-Token": SECRET}
ALICE_EMAIL = ALICE["X-Dev-User-Email"]


# --- a sensitive tool whose execution fails --------------------------------------------------


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")

    what: str


async def _explode(ctx: ToolContext, args: _Args) -> dict[str, Any]:
    raise ToolError("Remote service refused the request.")


FAILING_SENSITIVE = ToolSpec(
    name="send_failing",
    description="Sensitive test tool that always fails when executed.",
    args_model=_Args,
    handler=_explode,
    permission=PermissionLevel.SENSITIVE,
    access="write",
    action_label="Send something that fails",
)


def failing_registry() -> ToolRegistry:
    return ToolRegistry((*BUILTIN_TOOLS, *TEST_TOOLS, FAILING_SENSITIVE))


# --- harness ---------------------------------------------------------------------------------


@pytest.fixture
async def factory(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Factory]:
    monkeypatch.setattr(
        session_module, "get_session_factory", lambda settings=None: session_factory
    )
    yield session_factory


@pytest.fixture
def bot() -> FakeBot:
    return FakeBot()


@pytest.fixture
def provider() -> FakeProvider:
    return FakeProvider()


def make_app(
    bot: FakeBot,
    provider: FakeProvider,
    *,
    registry: ToolRegistry | None = None,
    **overrides: Any,
) -> FastAPI:
    values: dict[str, Any] = {"telegram_webhook_secret": SECRET, "telegram_bot_token": TOKEN}
    values.update(overrides)
    application = build_api(provider=provider, registry=registry, **values)
    application.dependency_overrides[get_telegram_bot] = lambda: bot
    return application


ClientFor = Callable[..., httpx.AsyncClient]


@pytest.fixture
def client_for(factory: Factory, bot: FakeBot, provider: FakeProvider) -> ClientFor:
    def _make(**kwargs: Any) -> httpx.AsyncClient:
        return api_client(make_app(bot, provider, **kwargs))

    return _make


async def hook(client: httpx.AsyncClient, payload: dict[str, Any]) -> dict[str, Any]:
    response = await client.post(WEBHOOK, json=payload, headers=HOOK)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def outcome_of(factory: Factory, update_id: int) -> tuple[TelegramUpdateStatus, str | None]:
    async with factory() as s:
        row = await s.scalar(
            select(TelegramUpdate).where(TelegramUpdate.telegram_update_id == update_id)
        )
        assert row is not None
        return row.processing_status, row.outcome


async def alice(factory: Factory) -> User:
    async with factory() as s:
        user = await s.scalar(select(User).where(User.email == ALICE_EMAIL))
        if user is None:
            user = User(email=ALICE_EMAIL)
            s.add(user)
            await s.commit()
        return user


async def link_directly(factory: Factory, user: User, tg_id: int = OWNER_TG_ID) -> None:
    async with factory() as s:
        s.add(
            TelegramAccount(
                user_id=user.id,
                telegram_user_id=tg_id,
                telegram_chat_id=tg_id,
                linked_at=datetime.now(UTC),
            )
        )
        await s.commit()


async def set_autonomy(factory: Factory, user: User, level: AutonomyLevel) -> None:
    async with factory() as s:
        s.add(UserProfile(user_id=user.id, autonomy_level=level))
        await s.commit()


async def link_via_api(client: httpx.AsyncClient, update_id: int = 1) -> str:
    """Owner issues a code over HTTP, then redeems it with /start through the webhook."""
    response = await client.post(LINK_CODE, headers=ALICE)
    assert response.status_code == 201, response.text
    code = response.json()["code"]
    assert await hook(client, message_update(update_id, f"/start {code}")) == {"ok": True}
    return str(code)


async def tasks_of(factory: Factory, user_id: uuid.UUID) -> list[Task]:
    async with factory() as s:
        return list((await s.scalars(select(Task).where(Task.user_id == user_id))).all())


async def approval_for(factory: Factory, user_id: uuid.UUID) -> ApprovalRequest:
    async with factory() as s:
        approval = await s.scalar(select(ApprovalRequest).where(ApprovalRequest.user_id == user_id))
        assert approval is not None
        return approval


async def notifications_of(factory: Factory, user_id: uuid.UUID) -> list[Notification]:
    async with factory() as s:
        rows = await s.scalars(select(Notification).where(Notification.user_id == user_id))
        return list(rows.all())


def buttons(bot: FakeBot) -> list[dict[str, Any]]:
    return [c for c in bot.sent() if c["reply_markup"] and "inline_keyboard" in c["reply_markup"]]


# --- full linking ----------------------------------------------------------------------------


async def test_full_linking_then_message_turn_reply(
    client_for: ClientFor, factory: Factory, bot: FakeBot, provider: FakeProvider
) -> None:
    provider.script.append(text("Hello **Alice**!"))
    async with client_for() as client:
        await link_via_api(client, update_id=1)
        assert await outcome_of(factory, 1) == (
            TelegramUpdateStatus.PROCESSED,
            "command:/start:linked",
        )
        assert "Telegram is linked" in bot.texts[-1]

        assert await hook(client, message_update(2, "hi there")) == {"ok": True}

    assert await outcome_of(factory, 2) == (TelegramUpdateStatus.PROCESSED, "message")
    # The message reached the existing ConversationService through the real provider seam.
    assert len(provider.calls) == 1
    sent_to_llm = provider.calls[0].messages
    assert any(m.role == "user" and m.content == "hi there" for m in sent_to_llm)
    # The provider's answer came back through Telegram, rendered as HTML.
    assert bot.sent()[-1]["chat_id"] == OWNER_TG_ID
    assert bot.texts[-1] == "Hello <b>Alice</b>!"
    assert any(c.method == "send_chat_action" for c in bot.calls)

    user = await alice(factory)
    async with factory() as s:
        account = await s.scalar(select(TelegramAccount).where(TelegramAccount.user_id == user.id))
        assert account is not None and account.is_active
        conversation = await s.get(Conversation, account.conversation_id)
        assert conversation is not None
        assert conversation.channel == ConversationChannel.TELEGRAM
        assert conversation.user_id == user.id


async def test_telegram_conversation_continuity_and_api_visibility(
    client_for: ClientFor, factory: Factory, bot: FakeBot, provider: FakeProvider
) -> None:
    provider.script.extend([text("first answer"), text("second answer")])
    async with client_for() as client:
        await link_via_api(client)
        await hook(client, message_update(2, "remember the word pineapple"))
        await hook(client, message_update(3, "what was the word?"))

        # The second turn saw the first exchange: same conversation.
        second = provider.calls[1].messages
        contents = [m.content for m in second]
        assert "remember the word pineapple" in contents
        assert "first answer" in contents

        # The owner sees that conversation over HTTP; another user does not.
        mine = (await client.get(CONV, headers=ALICE)).json()
        assert mine["total"] == 1
        theirs = (await client.get(CONV, headers=BOB)).json()
        assert theirs["total"] == 0
        conv_id = mine["items"][0]["id"]
        assert (await client.get(f"{CONV}/{conv_id}", headers=BOB)).status_code == 404


async def test_stranger_never_reaches_owner_data_through_webhook(
    client_for: ClientFor, factory: Factory, bot: FakeBot, provider: FakeProvider
) -> None:
    async with client_for() as client:
        await link_via_api(client)
        user = await alice(factory)
        async with factory() as s:
            s.add(Task(user_id=user.id, title="Owner secret task"))
            await s.commit()
        for i, body in enumerate(["/tasks", "what are my tasks?", "/today", "/status"], 10):
            await hook(client, message_update(i, body, user_id=STRANGER_TG_ID))
            assert await outcome_of(factory, i) == (
                TelegramUpdateStatus.PROCESSED,
                "ignored:unlinked",
            )
    assert provider.calls == []
    assert not any("Owner secret task" in t for t in bot.texts)


async def test_reused_code_from_another_telegram_account_is_rejected(
    client_for: ClientFor, factory: Factory, bot: FakeBot
) -> None:
    async with client_for() as client:
        code = await link_via_api(client)
        await hook(client, message_update(2, f"/start {code}", user_id=STRANGER_TG_ID))
    assert await outcome_of(factory, 2) == (
        TelegramUpdateStatus.PROCESSED,
        "command:/start:invalid_code",
    )
    async with factory() as s:
        accounts = (await s.scalars(select(TelegramAccount))).all()
        assert [a.telegram_user_id for a in accounts] == [OWNER_TG_ID]


async def test_expired_code_via_webhook_is_rejected(
    client_for: ClientFor, factory: Factory, bot: FakeBot
) -> None:
    async with client_for() as client:
        response = await client.post(LINK_CODE, headers=ALICE)
        code = response.json()["code"]
        async with factory() as s:
            row = await s.scalar(select(TelegramLinkCode))
            assert row is not None
            row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await s.commit()
        await hook(client, message_update(1, f"/start {code}"))
    assert await outcome_of(factory, 1) == (
        TelegramUpdateStatus.PROCESSED,
        "command:/start:invalid_code",
    )
    async with factory() as s:
        assert await s.scalar(select(func.count()).select_from(TelegramAccount)) == 0


async def test_unlink_over_api_then_relink_over_webhook(
    client_for: ClientFor, factory: Factory, bot: FakeBot, provider: FakeProvider
) -> None:
    provider.script.append(text("back again"))
    async with client_for() as client:
        await link_via_api(client, update_id=1)
        assert (await client.post(UNLINK, headers=ALICE)).status_code == 200

        await hook(client, message_update(2, "hello?"))
        assert await outcome_of(factory, 2) == (TelegramUpdateStatus.PROCESSED, "ignored:unlinked")
        assert provider.calls == []

        await link_via_api(client, update_id=3)
        assert await outcome_of(factory, 3) == (
            TelegramUpdateStatus.PROCESSED,
            "command:/start:linked",
        )
        await hook(client, message_update(4, "hello again"))
    assert await outcome_of(factory, 4) == (TelegramUpdateStatus.PROCESSED, "message")
    assert bot.texts[-1] == "back again"


async def test_duplicate_message_delivery_runs_one_turn(
    client_for: ClientFor, factory: Factory, bot: FakeBot, provider: FakeProvider
) -> None:
    provider.script.append(text("only once"))
    async with client_for() as client:
        await link_via_api(client)
        assert await hook(client, message_update(2, "hi")) == {"ok": True}
        assert await hook(client, message_update(2, "hi")) == {"ok": True, "duplicate": True}
    assert len(provider.calls) == 1
    assert bot.texts.count("only once") == 1


# --- approvals from Telegram -----------------------------------------------------------------


async def _turn_with_approval(
    client: httpx.AsyncClient,
    factory: Factory,
    bot: FakeBot,
    provider: FakeProvider,
    tool: str,
    args: dict[str, Any],
    update_id: int = 2,
) -> tuple[ApprovalRequest, int]:
    provider.script.extend([tool_calls(call(tool, args)), text("I need your approval.")])
    await hook(client, message_update(update_id, f"please run {tool}"))
    assert await outcome_of(factory, update_id) == (TelegramUpdateStatus.PROCESSED, "message")
    user = await alice(factory)
    approval = await approval_for(factory, user.id)
    assert approval.status is ApprovalStatus.PENDING

    (with_buttons,) = buttons(bot)
    data = [
        b["callback_data"] for row in with_buttons["reply_markup"]["inline_keyboard"] for b in row
    ]
    assert data == [f"apr:a:{approval.id.hex}", f"apr:r:{approval.id.hex}"]
    assert with_buttons["chat_id"] == OWNER_TG_ID
    (notification,) = await notifications_of(factory, user.id)
    assert notification.status is NotificationStatus.SENT
    assert notification.notification_type is NotificationType.APPROVAL_REQUEST
    assert notification.provider_message_id is not None
    return approval, int(notification.provider_message_id)


async def test_approval_from_telegram_executes_write_tool_under_suggest_only(
    client_for: ClientFor, factory: Factory, bot: FakeBot, provider: FakeProvider
) -> None:
    async with client_for() as client:
        await link_via_api(client)
        user = await alice(factory)
        await set_autonomy(factory, user, AutonomyLevel.SUGGEST_ONLY)

        approval, message_id = await _turn_with_approval(
            client, factory, bot, provider, "create_task", {"title": "Buy milk"}
        )
        # The existing permission policy held the write back.
        assert await tasks_of(factory, user.id) == []

        await hook(client, callback_update(3, f"apr:a:{approval.id.hex}", message_id=message_id))
        assert await outcome_of(factory, 3) == (
            TelegramUpdateStatus.PROCESSED,
            "callback:approval_executed",
        )

        # Redelivery of the same update and a second press do not run the tool again.
        assert await hook(
            client, callback_update(3, f"apr:a:{approval.id.hex}", message_id=message_id)
        ) == {"ok": True, "duplicate": True}
        await hook(client, callback_update(4, f"apr:a:{approval.id.hex}", message_id=message_id))
        assert await outcome_of(factory, 4) == (
            TelegramUpdateStatus.PROCESSED,
            "callback:approval_conflict",
        )

    assert [t.title for t in await tasks_of(factory, user.id)] == ["Buy milk"]
    assert (await approval_for(factory, user.id)).status is ApprovalStatus.EXECUTED
    answers = [c["text"] for c in bot.sent("answer_callback_query")]
    assert answers[0] == "Approved and done"
    assert answers[1].startswith("Already")
    edit = bot.sent("edit_message_text")[0]
    assert edit["chat_id"] == OWNER_TG_ID and edit["message_id"] == message_id
    assert "Approved and done" in edit["text"] and edit["reply_markup"] is None


async def test_approval_from_telegram_executes_sensitive_tool(
    client_for: ClientFor, factory: Factory, bot: FakeBot, provider: FakeProvider
) -> None:
    async with client_for(registry=full_registry()) as client:
        await link_via_api(client)
        user = await alice(factory)
        approval, message_id = await _turn_with_approval(
            client, factory, bot, provider, "send_note", {"text": "ship it"}
        )
        await hook(client, callback_update(3, f"apr:a:{approval.id.hex}", message_id=message_id))
    assert await outcome_of(factory, 3) == (
        TelegramUpdateStatus.PROCESSED,
        "callback:approval_executed",
    )
    assert [t.title for t in await tasks_of(factory, user.id)] == ["note: ship it"]


async def test_reject_from_telegram_does_not_run_tool(
    client_for: ClientFor, factory: Factory, bot: FakeBot, provider: FakeProvider
) -> None:
    async with client_for(registry=full_registry()) as client:
        await link_via_api(client)
        user = await alice(factory)
        approval, message_id = await _turn_with_approval(
            client, factory, bot, provider, "send_note", {"text": "nope"}
        )
        await hook(client, callback_update(3, f"apr:r:{approval.id.hex}", message_id=message_id))
    assert await outcome_of(factory, 3) == (
        TelegramUpdateStatus.PROCESSED,
        "callback:approval_rejected",
    )
    assert await tasks_of(factory, user.id) == []
    assert (await approval_for(factory, user.id)).status is ApprovalStatus.REJECTED
    assert "Rejected" in bot.sent("edit_message_text")[0]["text"]


async def test_wrong_telegram_account_cannot_approve(
    client_for: ClientFor, factory: Factory, bot: FakeBot, provider: FakeProvider
) -> None:
    async with client_for(registry=full_registry()) as client:
        await link_via_api(client)
        user = await alice(factory)
        approval, message_id = await _turn_with_approval(
            client, factory, bot, provider, "send_note", {"text": "x"}
        )
        await hook(
            client,
            callback_update(
                3, f"apr:a:{approval.id.hex}", user_id=STRANGER_TG_ID, message_id=message_id
            ),
        )
        # Even pressed "in" the owner's chat, a stranger is refused.
        await hook(
            client,
            callback_update(
                4,
                f"apr:a:{approval.id.hex}",
                user_id=STRANGER_TG_ID,
                chat_id=OWNER_TG_ID,
                message_id=message_id,
            ),
        )
    for update_id in (3, 4):
        assert await outcome_of(factory, update_id) == (
            TelegramUpdateStatus.PROCESSED,
            "ignored:callback_unauthorized",
        )
    assert (await approval_for(factory, user.id)).status is ApprovalStatus.PENDING
    assert await tasks_of(factory, user.id) == []
    assert bot.sent("edit_message_text") == []


async def test_invalid_callback_data_via_webhook(
    client_for: ClientFor, factory: Factory, bot: FakeBot
) -> None:
    async with client_for() as client:
        await link_via_api(client)
        await hook(client, callback_update(2, "apr:x:not-a-uuid"))
        await hook(client, callback_update(3, f"apr:a:{uuid.uuid4().hex}"))
    assert await outcome_of(factory, 2) == (TelegramUpdateStatus.PROCESSED, "callback:invalid")
    assert await outcome_of(factory, 3) == (
        TelegramUpdateStatus.PROCESSED,
        "callback:approval_not_found",
    )


async def test_expired_approval_via_webhook(
    client_for: ClientFor, factory: Factory, bot: FakeBot, provider: FakeProvider
) -> None:
    async with client_for(registry=full_registry()) as client:
        await link_via_api(client)
        user = await alice(factory)
        approval, message_id = await _turn_with_approval(
            client, factory, bot, provider, "send_note", {"text": "late"}
        )
        async with factory() as s:
            row = await s.get(ApprovalRequest, approval.id)
            assert row is not None
            row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
            await s.commit()
        await hook(client, callback_update(3, f"apr:a:{approval.id.hex}", message_id=message_id))
    assert await outcome_of(factory, 3) == (
        TelegramUpdateStatus.PROCESSED,
        "callback:approval_conflict",
    )
    assert (await approval_for(factory, user.id)).status is ApprovalStatus.EXPIRED
    assert await tasks_of(factory, user.id) == []
    assert "Expired" in bot.sent("edit_message_text")[0]["text"]


async def test_approved_tool_execution_failure_is_reported_truthfully(
    client_for: ClientFor, factory: Factory, bot: FakeBot, provider: FakeProvider
) -> None:
    async with client_for(registry=failing_registry()) as client:
        await link_via_api(client)
        user = await alice(factory)
        approval, message_id = await _turn_with_approval(
            client, factory, bot, provider, "send_failing", {"what": "x"}
        )
        await hook(client, callback_update(3, f"apr:a:{approval.id.hex}", message_id=message_id))
    assert await outcome_of(factory, 3) == (
        TelegramUpdateStatus.PROCESSED,
        "callback:approval_failed",
    )
    assert (await approval_for(factory, user.id)).status is ApprovalStatus.FAILED
    assert bot.sent("answer_callback_query")[-1]["text"] == "Approved, but it failed"
    edited = bot.sent("edit_message_text")[0]["text"]
    assert "failed" in edited and "Approved and done" not in edited


# --- approvals created over the HTTP API -----------------------------------------------------


async def _api_turn_with_note(client: httpx.AsyncClient, provider: FakeProvider) -> str:
    provider.script.extend([tool_calls(call("send_note", {"text": "hi"})), text("Waiting.")])
    response = await client.post(CONV, json={"message": "send a note"}, headers=ALICE)
    assert response.status_code == 201, response.text
    (approval_id,) = response.json()["turn"]["pending_approval_ids"]
    return str(approval_id)


async def test_api_turn_pushes_approval_buttons_to_linked_telegram(
    client_for: ClientFor, factory: Factory, bot: FakeBot, provider: FakeProvider
) -> None:
    user = await alice(factory)
    await link_directly(factory, user)
    async with client_for(registry=full_registry()) as client:
        approval_id = await _api_turn_with_note(client, provider)

        (message,) = buttons(bot)
        assert message["chat_id"] == OWNER_TG_ID
        hex_id = uuid.UUID(approval_id).hex
        data = [
            b["callback_data"] for row in message["reply_markup"]["inline_keyboard"] for b in row
        ]
        assert data == [f"apr:a:{hex_id}", f"apr:r:{hex_id}"]
        (notification,) = await notifications_of(factory, user.id)
        assert notification.status is NotificationStatus.SENT
        assert notification.dedupe_key == f"approval:{approval_id}"

        # ...and the button from that push resolves it through the webhook.
        assert notification.provider_message_id is not None
        await hook(
            client,
            callback_update(1, f"apr:a:{hex_id}", message_id=int(notification.provider_message_id)),
        )
    assert await outcome_of(factory, 1) == (
        TelegramUpdateStatus.PROCESSED,
        "callback:approval_executed",
    )
    assert [t.title for t in await tasks_of(factory, user.id)] == ["note: hi"]


async def test_api_turn_without_telegram_link_sends_nothing(
    client_for: ClientFor, factory: Factory, bot: FakeBot, provider: FakeProvider
) -> None:
    async with client_for(registry=full_registry()) as client:
        await _api_turn_with_note(client, provider)
    assert bot.calls == []
    user = await alice(factory)
    assert await notifications_of(factory, user.id) == []


async def test_api_turn_without_bot_token_sends_nothing(
    client_for: ClientFor, factory: Factory, bot: FakeBot, provider: FakeProvider
) -> None:
    user = await alice(factory)
    await link_directly(factory, user)
    async with client_for(registry=full_registry(), telegram_bot_token=None) as client:
        await _api_turn_with_note(client, provider)
    assert bot.calls == []
    assert await notifications_of(factory, user.id) == []


async def test_api_turn_survives_telegram_send_failure(
    client_for: ClientFor, factory: Factory, bot: FakeBot, provider: FakeProvider
) -> None:
    user = await alice(factory)
    await link_directly(factory, user)
    bot.fail("send_message", TelegramForbiddenError("Forbidden: bot was blocked by the user"))
    async with client_for(registry=full_registry()) as client:
        approval_id = await _api_turn_with_note(client, provider)
        # The approval is still pending and resolvable over HTTP.
        listed = await client.get("/api/v1/approvals", headers=ALICE)
        assert approval_id in {a["id"] for a in listed.json()["items"]}
    (notification,) = await notifications_of(factory, user.id)
    assert notification.status is NotificationStatus.FAILED


# --- /tasks through the webhook --------------------------------------------------------------


async def test_tasks_command_via_webhook_is_one_audited_tool_call(
    client_for: ClientFor, factory: Factory, bot: FakeBot, provider: FakeProvider
) -> None:
    async with client_for() as client:
        await link_via_api(client)
        user = await alice(factory)
        async with factory() as s:
            s.add_all(
                [
                    Task(user_id=user.id, title="Open one"),
                    Task(user_id=user.id, title="Doing", status=TaskStatus.IN_PROGRESS),
                    Task(user_id=user.id, title="Finished", status=TaskStatus.DONE),
                ]
            )
            await s.commit()
        await hook(client, message_update(2, "/tasks"))
    assert await outcome_of(factory, 2) == (TelegramUpdateStatus.PROCESSED, "command:/tasks")
    body = bot.texts[-1]
    assert "Pending tasks (2)" in body and "Finished" not in body
    assert provider.calls == []
    async with factory() as s:
        activities = (
            await s.scalars(
                select(AgentActivity).where(
                    AgentActivity.user_id == user.id,
                    AgentActivity.activity_type == ActivityType.TOOL_EXECUTION,
                )
            )
        ).all()
    assert len(activities) == 1


# --- list_tasks(pending=True) ----------------------------------------------------------------


async def test_list_tasks_pending_filter(db_session: AsyncSession) -> None:
    user = User(email="pending@example.com")
    other = User(email="other@example.com")
    db_session.add_all([user, other])
    await db_session.flush()
    for status in TaskStatus:
        db_session.add(Task(user_id=user.id, title=f"t-{status.value}", status=status))
    db_session.add(Task(user_id=other.id, title="other-todo"))
    await db_session.flush()
    ctx = ToolContext(
        session=db_session,
        user_id=user.id,
        settings=make_settings(),
        timezone="UTC",
        now=lambda: datetime.now(UTC),
    )

    pending = await list_tasks(ctx, ListTasksArgs(pending=True))
    titles = {t["title"] for t in pending["tasks"]}
    assert titles == {"t-todo", "t-in_progress", "t-blocked"}
    assert pending["count"] == 3

    everything = await list_tasks(ctx, ListTasksArgs())
    assert everything["count"] == len(TaskStatus)

    # An explicit status wins over pending.
    done = await list_tasks(ctx, ListTasksArgs(pending=True, status=TaskStatus.DONE))
    assert [t["title"] for t in done["tasks"]] == ["t-done"]


# --- deliver_due: stuck SENDING rows ---------------------------------------------------------


async def test_deliver_due_marks_stuck_sending_unknown_and_never_resends(
    db_session: AsyncSession,
) -> None:
    user = User(email="stuck@example.com")
    db_session.add(user)
    await db_session.flush()
    db_session.add(
        TelegramAccount(
            user_id=user.id,
            telegram_user_id=OWNER_TG_ID,
            telegram_chat_id=OWNER_TG_ID,
            linked_at=datetime.now(UTC),
        )
    )
    now = datetime.now(UTC)
    old = now - timedelta(seconds=STUCK_SENDING_SECONDS + 60)
    recent = now - timedelta(seconds=30)

    def row(title: str, status: NotificationStatus, updated: datetime) -> Notification:
        return Notification(
            user_id=user.id,
            channel=NotificationChannel.TELEGRAM,
            notification_type=NotificationType.SYSTEM,
            title=title,
            message=title,
            payload={},
            status=status,
            attempts=1,
            scheduled_at=updated,
            next_attempt_at=updated,
            created_at=updated,
            updated_at=updated,
        )

    stuck = row("stuck", NotificationStatus.SENDING, old)
    in_flight = row("in-flight", NotificationStatus.SENDING, recent)
    due = row("due", NotificationStatus.QUEUED, old)
    db_session.add_all([stuck, in_flight, due])
    await db_session.commit()
    stuck_id, in_flight_id, due_id = stuck.id, in_flight.id, due.id

    bot = FakeBot()
    service = NotificationService(db_session, make_settings(), bot, lambda: now)
    assert await service.deliver_due() == 1  # only the QUEUED row was attempted
    assert await service.deliver_due() == 0  # and nothing is picked up a second time

    async def status(notification_id: uuid.UUID) -> Notification:
        found = await db_session.get(Notification, notification_id, populate_existing=True)
        assert found is not None
        return found

    stuck_row = await status(stuck_id)
    assert stuck_row.status is NotificationStatus.UNKNOWN
    assert stuck_row.error_summary == "stuck_sending"
    assert stuck_row.attempts == 1
    assert (await status(in_flight_id)).status is NotificationStatus.SENDING
    assert (await status(due_id)).status is NotificationStatus.SENT
    # Exactly one message went out: the due one. Neither SENDING row was (re)sent.
    assert [c["text"] for c in bot.sent()] and len(bot.sent()) == 1
    assert "stuck" not in bot.texts[0] and "in-flight" not in bot.texts[0]

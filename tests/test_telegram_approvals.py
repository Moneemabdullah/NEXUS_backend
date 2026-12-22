"""Telegram approval buttons: callback data, the request notification and button presses.

Approvals are created with the real Phase 3 machinery and resolved through ApprovalService;
the bot is a FakeBot, so nothing talks to Telegram.
"""

import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.approvals import create_approval
from app.agent.policy import PermissionPolicy
from app.agent.tools.base import ToolSpec
from app.models import (
    ActivityType,
    AgentActivity,
    ApprovalRequest,
    ApprovalStatus,
    NotificationType,
    Task,
    TelegramAccount,
)
from app.telegram.approvals import (
    ApprovalCallback,
    approval_draft,
    approval_keyboard,
    handle_approval_callback,
    parse_callback,
)
from app.telegram.errors import TelegramBadRequestError, TelegramNetworkError
from app.telegram.handler import TelegramDeps
from app.telegram.schemas import TgCallbackQuery
from tests.conftest import make_settings
from tests.fakes import (
    CRASH,
    FIXED_NOW,
    SEND_NOTE,
    FakeProvider,
    fixed_now,
    full_registry,
    make_user,
)
from tests.telegram_fakes import OWNER_TG_ID, STRANGER_TG_ID, FakeBot, callback_update, parse

Factory = async_sessionmaker[AsyncSession]
TTL = timedelta(minutes=60)
OTHER_TG_ID = 222_222_222


# --- helpers --------------------------------------------------------------------------------


async def _account(factory: Factory, tg_id: int = OWNER_TG_ID) -> TelegramAccount:
    async with factory() as session:
        user = await make_user(session)
        account = TelegramAccount(
            user_id=user.id,
            telegram_user_id=tg_id,
            telegram_chat_id=tg_id,
            linked_at=FIXED_NOW,
            is_active=True,
        )
        session.add(account)
        await session.commit()
        return account


async def _approval(
    factory: Factory,
    user_id: uuid.UUID,
    *,
    tool: ToolSpec = SEND_NOTE,
    arguments: dict[str, Any] | None = None,
    ttl: timedelta = TTL,
) -> ApprovalRequest:
    async with factory() as session:
        approval = await create_approval(
            session,
            user_id=user_id,
            conversation_id=None,
            tool=tool,
            arguments={"text": "hello"} if arguments is None else arguments,
            ttl=ttl,
            now=FIXED_NOW,
        )
        await session.commit()
        return approval


def _query(data: str, *, user_id: int = OWNER_TG_ID, update_id: int = 1) -> TgCallbackQuery:
    query = parse(callback_update(update_id, data, user_id=user_id)).callback_query
    assert query is not None
    return query


async def _press(
    factory: Factory,
    account: TelegramAccount,
    data: str,
    bot: FakeBot,
    *,
    user_id: int = OWNER_TG_ID,
    update_id: int = 1,
) -> str:
    async with factory() as session:
        deps = TelegramDeps(
            session,
            make_settings(),
            bot,
            FakeProvider(),
            full_registry(),
            PermissionPolicy(),
            now=fixed_now,
        )
        return await handle_approval_callback(
            _query(data, user_id=user_id, update_id=update_id), account, deps
        )


def _approve(approval_id: uuid.UUID) -> str:
    return str(approval_keyboard(approval_id)["inline_keyboard"][0][0]["callback_data"])


def _reject(approval_id: uuid.UUID) -> str:
    return str(approval_keyboard(approval_id)["inline_keyboard"][0][1]["callback_data"])


async def _row(factory: Factory, approval_id: uuid.UUID) -> ApprovalRequest:
    async with factory() as session:
        row = await session.get(ApprovalRequest, approval_id)
        assert row is not None
        return row


async def _notes(factory: Factory, user_id: uuid.UUID) -> list[str]:
    async with factory() as session:
        rows = await session.scalars(select(Task.title).where(Task.user_id == user_id))
        return list(rows.all())


def _answers(bot: FakeBot) -> list[str | None]:
    return [c["text"] for c in bot.sent("answer_callback_query")]


# --- callback data and keyboard -------------------------------------------------------------


def test_keyboard_round_trip() -> None:
    approval_id = uuid.uuid4()
    keyboard = approval_keyboard(approval_id)
    row = keyboard["inline_keyboard"][0]
    assert [b["text"] for b in row] == ["✅ Approve", "❌ Reject"]
    assert row[0]["callback_data"] == f"apr:a:{approval_id.hex}"
    for button in row:
        assert len(button["callback_data"].encode()) <= 64
    assert parse_callback(row[0]["callback_data"]) == ApprovalCallback(approval_id, "approve")
    assert parse_callback(row[1]["callback_data"]) == ApprovalCallback(approval_id, "reject")


@pytest.mark.parametrize(
    "data",
    [
        None,
        "",
        "apr",
        "apr:a",
        f"xyz:a:{uuid.uuid4().hex}",
        f"apr:x:{uuid.uuid4().hex}",
        f"apr:approve:{uuid.uuid4().hex}",
        "apr:a:not-a-uuid",
        "apr:a:" + "g" * 32,
        f"apr:a:{uuid.uuid4().hex}:extra",
        f"apr:a:{uuid.uuid4()}",  # dashed form is not what we produce
        f"apr:a:{uuid.uuid4().hex.upper()}",
        f"apr:a:{uuid.uuid4().hex}" + "0" * 40,  # over 64 bytes
        f"APR:a:{uuid.uuid4().hex}",
        "approve",
    ],
)
def test_parse_callback_rejects_malformed(data: str | None) -> None:
    assert parse_callback(data) is None


# --- request notification -------------------------------------------------------------------


def test_draft_hides_secrets_escapes_html_and_sets_payload() -> None:
    approval = ApprovalRequest(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        conversation_id=None,
        action="Send <b>note</b> & more",
        tool_name="send_note",
        arguments={
            "text": "<script>alert(1)</script>",
            "api_key": "super-secret-value",
            "note": "token gsk_ABCDEFGHIJKLMNOPQRST here",
            "long": "x" * 1000,
        },
        status=ApprovalStatus.PENDING,
        expires_at=FIXED_NOW + TTL,
    )
    draft = approval_draft(approval)
    assert draft.notification_type is NotificationType.APPROVAL_REQUEST
    assert draft.title == "Approval needed"
    assert draft.user_id == approval.user_id
    assert draft.dedupe_key == f"approval:{approval.id}"
    assert draft.payload == {
        "approval_id": str(approval.id),
        "reply_markup": approval_keyboard(approval.id),
    }
    msg = draft.message
    assert "super-secret-value" not in msg
    assert "gsk_ABCDEFGHIJKLMNOPQRST" not in msg
    assert "[REDACTED]" in msg
    assert "<script>" not in msg and "&lt;script&gt;" in msg
    assert "Send &lt;b&gt;note&lt;/b&gt; &amp; more" in msg
    assert "send_note" in msg
    assert "2026-12-22 07:30 UTC" in msg
    assert "x" * 400 not in msg


# --- button presses -------------------------------------------------------------------------


async def test_approve_executes_tool_and_edits_message(session_factory: Factory) -> None:
    account = await _account(session_factory)
    approval = await _approval(session_factory, account.user_id)
    bot = FakeBot()

    outcome = await _press(session_factory, account, _approve(approval.id), bot)

    assert outcome == "callback:approval_executed"
    row = await _row(session_factory, approval.id)
    assert row.status is ApprovalStatus.EXECUTED
    assert await _notes(session_factory, account.user_id) == ["note: hello"]
    assert _answers(bot) == ["Approved and done"]
    [edit] = bot.sent("edit_message_text")
    assert edit["chat_id"] == OWNER_TG_ID and edit["message_id"] == 500
    assert edit["reply_markup"] is None
    assert "✅ Approved and done" in edit["text"]
    assert "Send a note" in edit["text"]
    assert "sent" in edit["text"]

    async with session_factory() as session:
        activities = (
            await session.scalars(
                select(AgentActivity).where(
                    AgentActivity.activity_type == ActivityType.APPROVAL_RESOLUTION
                )
            )
        ).all()
    assert [a.action for a in activities] == ["approval.approve.send_note"]


async def test_approve_failing_tool_reports_failure(session_factory: Factory) -> None:
    account = await _account(session_factory)
    approval = await _approval(session_factory, account.user_id, tool=CRASH, arguments={})
    bot = FakeBot()

    outcome = await _press(session_factory, account, _approve(approval.id), bot)

    assert outcome == "callback:approval_failed"
    assert (await _row(session_factory, approval.id)).status is ApprovalStatus.FAILED
    [edit] = bot.sent("edit_message_text")
    assert "⚠️ Approved, but it failed: " in edit["text"]
    assert "internal error" in edit["text"]
    assert "SELECT" not in edit["text"]
    assert "Approved and done" not in edit["text"]
    assert edit["reply_markup"] is None


async def test_reject(session_factory: Factory) -> None:
    account = await _account(session_factory)
    approval = await _approval(session_factory, account.user_id)
    bot = FakeBot()

    outcome = await _press(session_factory, account, _reject(approval.id), bot)

    assert outcome == "callback:approval_rejected"
    assert (await _row(session_factory, approval.id)).status is ApprovalStatus.REJECTED
    assert await _notes(session_factory, account.user_id) == []
    [edit] = bot.sent("edit_message_text")
    assert "❌ Rejected" in edit["text"] and edit["reply_markup"] is None
    async with session_factory() as session:
        activity = await session.scalar(
            select(AgentActivity).where(
                AgentActivity.activity_type == ActivityType.APPROVAL_RESOLUTION
            )
        )
    assert activity is not None and activity.action == "approval.reject.send_note"


async def test_duplicate_press_is_conflict(session_factory: Factory) -> None:
    account = await _account(session_factory)
    approval = await _approval(session_factory, account.user_id)
    bot = FakeBot()

    assert await _press(session_factory, account, _approve(approval.id), bot) == (
        "callback:approval_executed"
    )
    second = await _press(session_factory, account, _approve(approval.id), bot, update_id=2)

    assert second == "callback:approval_conflict"
    assert await _notes(session_factory, account.user_id) == ["note: hello"]  # ran once
    assert _answers(bot)[-1] == "Already executed"
    last_edit = bot.sent("edit_message_text")[-1]
    assert last_edit["reply_markup"] is None
    assert "✅ Approved and done" in last_edit["text"]


async def test_expired_approval_is_conflict(session_factory: Factory) -> None:
    account = await _account(session_factory)
    approval = await _approval(session_factory, account.user_id, ttl=timedelta(seconds=-1))
    bot = FakeBot()

    outcome = await _press(session_factory, account, _approve(approval.id), bot)

    assert outcome == "callback:approval_conflict"
    assert (await _row(session_factory, approval.id)).status is ApprovalStatus.EXPIRED
    assert await _notes(session_factory, account.user_id) == []
    assert _answers(bot) == ["Already expired"]
    [edit] = bot.sent("edit_message_text")
    assert "Expired" in edit["text"] and edit["reply_markup"] is None


async def test_other_users_approval_is_not_found(session_factory: Factory) -> None:
    owner = await _account(session_factory)
    other = await _account(session_factory, tg_id=OTHER_TG_ID)
    approval = await _approval(session_factory, other.user_id)
    bot = FakeBot()

    outcome = await _press(session_factory, owner, _approve(approval.id), bot)

    assert outcome == "callback:approval_not_found"
    assert (await _row(session_factory, approval.id)).status is ApprovalStatus.PENDING
    assert await _notes(session_factory, other.user_id) == []
    assert _answers(bot) == ["Approval not found"]
    assert bot.sent("edit_message_text") == []


async def test_wrong_presser_is_unauthorized(session_factory: Factory) -> None:
    account = await _account(session_factory)
    approval = await _approval(session_factory, account.user_id)
    bot = FakeBot()

    outcome = await _press(
        session_factory, account, _approve(approval.id), bot, user_id=STRANGER_TG_ID
    )

    assert outcome == "ignored:callback_unauthorized"
    assert (await _row(session_factory, approval.id)).status is ApprovalStatus.PENDING
    assert _answers(bot) == ["Not authorized"]
    assert bot.sent("edit_message_text") == []


async def test_invalid_data(session_factory: Factory) -> None:
    account = await _account(session_factory)
    bot = FakeBot()

    outcome = await _press(session_factory, account, "apr:a:nope", bot)

    assert outcome == "callback:invalid"
    assert len(_answers(bot)) == 1
    assert bot.sent("edit_message_text") == []


async def test_bot_errors_do_not_change_result(session_factory: Factory) -> None:
    account = await _account(session_factory)
    approval = await _approval(session_factory, account.user_id)
    bot = FakeBot()
    bot.fail("answer_callback_query", TelegramNetworkError("down"))
    bot.fail("edit_message_text", TelegramBadRequestError("message is not modified"))

    outcome = await _press(session_factory, account, _approve(approval.id), bot)

    assert outcome == "callback:approval_executed"
    assert (await _row(session_factory, approval.id)).status is ApprovalStatus.EXECUTED
    assert await _notes(session_factory, account.user_id) == ["note: hello"]


async def test_inline_message_without_message_only_answers(session_factory: Factory) -> None:
    account = await _account(session_factory)
    approval = await _approval(session_factory, account.user_id)
    bot = FakeBot()
    raw = callback_update(1, _reject(approval.id))
    del raw["callback_query"]["message"]
    query = parse(raw).callback_query
    assert query is not None

    async with session_factory() as session:
        deps = TelegramDeps(
            session,
            make_settings(),
            bot,
            FakeProvider(),
            full_registry(),
            PermissionPolicy(),
            now=fixed_now,
        )
        outcome = await handle_approval_callback(query, account, deps)

    assert outcome == "callback:approval_rejected"
    assert _answers(bot) == ["Rejected"]
    assert bot.sent("edit_message_text") == []

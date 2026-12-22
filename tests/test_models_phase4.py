"""Phase 4 models on SQLite (Telegram channel, notifications) and the Telegram update schema."""

import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.database.base import Base
from app.models import (
    Conversation,
    ConversationChannel,
    DataSource,
    IntegrationProvider,
    Notification,
    NotificationChannel,
    NotificationStatus,
    NotificationType,
    TelegramAccount,
    TelegramLinkCode,
    TelegramUpdate,
    TelegramUpdateStatus,
    User,
)
from app.telegram.schemas import TgUpdate
from tests.fakes import FIXED_NOW, make_user, sqlite_engine

Factory = async_sessionmaker[AsyncSession]
BIG_ID = 2**31 + 99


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
    return await make_user(session)


# --- enums ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("enum_cls", "values"),
    [
        (ConversationChannel, ["api", "telegram"]),
        (TelegramUpdateStatus, ["processing", "processed", "ignored", "failed"]),
        (NotificationChannel, ["telegram"]),
        (NotificationStatus, ["queued", "sending", "sent", "failed", "unknown"]),
        (
            NotificationType,
            [
                "test",
                "system",
                "reminder",
                "task",
                "schedule",
                "briefing",
                "agent_result",
                "approval_request",
                "approval_result",
                # Phase 5
                "assignment",
                "email",
                "deadline",
                "calendar_change",
                # Phase 6
                "check_in",
                "daily_report",
                "conflict",
                "overdue",
                "weather",
                "digest",
            ],
        ),
    ],
)
def test_phase4_enum_values(enum_cls: Any, values: list[str]) -> None:
    assert [m.value for m in enum_cls] == values


@pytest.mark.parametrize("enum_cls", [DataSource, IntegrationProvider])
def test_telegram_replaced_whatsapp(enum_cls: Any) -> None:
    values = {m.value for m in enum_cls}
    assert "telegram" in values
    assert "whatsapp" not in values
    assert not hasattr(enum_cls, "WHATSAPP")


# --- metadata ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "table_name"),
    [
        (TelegramAccount, "telegram_accounts"),
        (TelegramLinkCode, "telegram_link_codes"),
        (TelegramUpdate, "telegram_updates"),
        (Notification, "notifications"),
    ],
)
def test_models_registered_in_metadata(model: Any, table_name: str) -> None:
    assert model.__table__ is Base.metadata.tables[table_name]


@pytest.mark.parametrize(
    ("model", "column", "target"),
    [
        (TelegramAccount, "user_id", "users.id"),
        (TelegramAccount, "conversation_id", "conversations.id"),
        (TelegramLinkCode, "user_id", "users.id"),
        (Notification, "user_id", "users.id"),
    ],
)
def test_foreign_key_targets(model: Any, column: str, target: str) -> None:
    (fk,) = model.__table__.c[column].foreign_keys
    assert fk.target_fullname == target


def test_telegram_update_has_no_user_foreign_key() -> None:
    assert not TelegramUpdate.__table__.foreign_keys


def test_link_code_stores_hash_only() -> None:
    columns = set(TelegramLinkCode.__table__.c.keys())
    assert "code_hash" in columns
    assert "code" not in columns
    assert "updated_at" not in columns


# --- defaults and round trips on SQLite ----------------------------------------------------


async def test_conversation_channel_defaults_to_api(session: AsyncSession, user: User) -> None:
    conversation = Conversation(user_id=user.id)
    session.add(conversation)
    await session.commit()
    assert conversation.channel is ConversationChannel.API

    telegram = Conversation(user_id=user.id, channel=ConversationChannel.TELEGRAM)
    session.add(telegram)
    await session.commit()
    await session.refresh(telegram)
    assert telegram.channel is ConversationChannel.TELEGRAM


async def test_telegram_account_defaults_and_big_ids(
    session: AsyncSession, user: User, factory: Factory
) -> None:
    account = TelegramAccount(
        user_id=user.id, telegram_user_id=BIG_ID, telegram_chat_id=BIG_ID + 1, linked_at=FIXED_NOW
    )
    session.add(account)
    await session.commit()
    async with factory() as s:
        stored = await s.get(TelegramAccount, account.id)
        assert stored is not None
        assert stored.is_active is True
        assert (stored.telegram_user_id, stored.telegram_chat_id) == (BIG_ID, BIG_ID + 1)
        assert stored.conversation_id is None and stored.unlinked_at is None
        assert stored.created_at is not None and stored.updated_at is not None


async def test_telegram_update_defaults(session: AsyncSession, factory: Factory) -> None:
    update = TelegramUpdate(telegram_update_id=BIG_ID, update_type="message")
    session.add(update)
    await session.commit()
    assert update.processing_status is TelegramUpdateStatus.PROCESSING
    async with factory() as s:
        stored = await s.get(TelegramUpdate, update.id)
        assert stored is not None
        assert stored.processing_status is TelegramUpdateStatus.PROCESSING
        assert stored.attempts == 1
        assert stored.outcome is None and stored.processed_at is None


async def test_notification_defaults(session: AsyncSession, user: User, factory: Factory) -> None:
    notification = Notification(
        user_id=user.id,
        channel=NotificationChannel.TELEGRAM,
        notification_type=NotificationType.TEST,
        title="t",
        message="m",
    )
    session.add(notification)
    await session.commit()
    assert notification.status is NotificationStatus.QUEUED
    assert notification.payload == {}
    async with factory() as s:
        stored = await s.get(Notification, notification.id)
        assert stored is not None
        assert stored.status is NotificationStatus.QUEUED
        assert stored.attempts == 0
        assert stored.payload == {}
        assert stored.dedupe_key is None and stored.sent_at is None


async def test_link_code_defaults(session: AsyncSession, user: User, factory: Factory) -> None:
    code = TelegramLinkCode(
        user_id=user.id, code_hash="a" * 64, expires_at=FIXED_NOW + timedelta(minutes=10)
    )
    session.add(code)
    await session.commit()
    async with factory() as s:
        stored = await s.get(TelegramLinkCode, code.id)
        assert stored is not None
        assert stored.created_at is not None
        assert stored.used_at is None and stored.revoked_at is None
        assert stored.used_by_telegram_user_id is None


async def test_notification_dedupe_unique_on_sqlite(session: AsyncSession, user: User) -> None:
    def make(key: str | None) -> Notification:
        return Notification(
            user_id=user.id,
            channel=NotificationChannel.TELEGRAM,
            notification_type=NotificationType.TEST,
            title="t",
            message="m",
            dedupe_key=key,
        )

    session.add_all([make(None), make(None), make("k")])
    await session.commit()
    session.add(make("k"))
    with pytest.raises(IntegrityError):
        await session.commit()


async def test_one_telegram_account_per_user_on_sqlite(session: AsyncSession, user: User) -> None:
    session.add(
        TelegramAccount(
            user_id=user.id, telegram_user_id=1, telegram_chat_id=1, linked_at=FIXED_NOW
        )
    )
    await session.commit()
    session.add(
        TelegramAccount(
            user_id=user.id, telegram_user_id=2, telegram_chat_id=2, linked_at=FIXED_NOW
        )
    )
    with pytest.raises(IntegrityError):
        await session.commit()


async def test_user_delete_cascades_and_conversation_delete_nulls(
    session: AsyncSession, user: User, factory: Factory
) -> None:
    conversation = Conversation(user_id=user.id, channel=ConversationChannel.TELEGRAM)
    session.add(conversation)
    await session.flush()
    account = TelegramAccount(
        user_id=user.id,
        telegram_user_id=BIG_ID,
        telegram_chat_id=BIG_ID,
        linked_at=FIXED_NOW,
        conversation_id=conversation.id,
    )
    session.add(account)
    await session.commit()

    await session.execute(delete(Conversation).where(Conversation.id == conversation.id))
    await session.commit()
    async with factory() as s:
        stored = await s.get(TelegramAccount, account.id)
        assert stored is not None and stored.conversation_id is None

    session.add_all(
        [
            TelegramLinkCode(user_id=user.id, code_hash="b" * 64, expires_at=FIXED_NOW),
            Notification(
                user_id=user.id,
                channel=NotificationChannel.TELEGRAM,
                notification_type=NotificationType.TEST,
                title="t",
                message="m",
            ),
        ]
    )
    await session.commit()
    await session.execute(delete(User).where(User.id == user.id))
    await session.commit()
    async with factory() as s:
        for model in (TelegramAccount, TelegramLinkCode, Notification):
            assert (await s.scalars(select(model))).all() == [], model.__name__


# --- TgUpdate schema -----------------------------------------------------------------------

SENDER = {
    "id": BIG_ID,
    "is_bot": False,
    "first_name": "Ada",
    "username": "ada",
    "language_code": "en",
    "is_premium": True,  # unknown to NEXUS: ignored
}
CHAT = {"id": BIG_ID, "type": "private", "first_name": "Ada", "username": "ada"}


def message_payload(text_value: str = "hello") -> dict[str, Any]:
    return {
        "message_id": 7,
        "date": 1_766_400_000,
        "chat": CHAT,
        "from": SENDER,
        "text": text_value,
        "entities": [{"type": "bot_command", "offset": 0, "length": 6}],  # ignored
    }


def test_message_update_parses_real_shape() -> None:
    update = TgUpdate.model_validate(
        {"update_id": 900_000_001, "message": message_payload(), "future_field": {"x": 1}}
    )
    assert update.update_type == "message"
    assert update.message is not None and update.message.text == "hello"
    assert update.message.chat.id == BIG_ID and update.message.chat.type == "private"
    sender = update.sender
    assert sender is not None
    assert (sender.id, sender.first_name, sender.username) == (BIG_ID, "Ada", "ada")
    assert not hasattr(sender, "is_premium")
    assert "future_field" not in update.model_dump()


def test_from_alias_parses_and_dumps() -> None:
    update = TgUpdate.model_validate({"update_id": 1, "message": message_payload()})
    assert update.message is not None and update.message.from_user is not None
    dumped = update.model_dump(by_alias=True)
    assert dumped["message"]["from"]["id"] == BIG_ID


def test_callback_query_update() -> None:
    update = TgUpdate.model_validate(
        {
            "update_id": 2,
            "callback_query": {
                "id": "4382bfdwdsb323b2d9",
                "from": SENDER,
                "message": message_payload("Approve?"),
                "chat_instance": "-123",  # ignored
                "data": f"approve:{uuid.uuid4()}",
            },
        }
    )
    assert update.update_type == "callback_query"
    assert update.sender is not None and update.sender.id == BIG_ID
    assert update.callback_query is not None and update.callback_query.data is not None


def test_edited_message_update() -> None:
    other = {**SENDER, "id": 5, "username": "bob"}
    update = TgUpdate.model_validate(
        {"update_id": 3, "edited_message": {**message_payload("edited"), "from": other}}
    )
    assert update.update_type == "edited_message"
    assert update.sender is not None and update.sender.id == 5


def test_unsupported_update_has_no_sender() -> None:
    update = TgUpdate.model_validate(
        {"update_id": 4, "my_chat_member": {"chat": CHAT, "from": SENDER}}
    )
    assert update.update_type == "unsupported"
    assert update.sender is None


def test_message_without_from_has_no_sender() -> None:
    payload = message_payload()
    del payload["from"]
    update = TgUpdate.model_validate({"update_id": 5, "message": payload})
    assert update.update_type == "message"
    assert update.sender is None


def test_message_takes_precedence_over_callback() -> None:
    update = TgUpdate.model_validate(
        {
            "update_id": 6,
            "message": message_payload(),
            "callback_query": {"id": "q", "from": {**SENDER, "id": 9}},
        }
    )
    assert update.update_type == "message"
    assert update.sender is not None and update.sender.id == BIG_ID


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"update_id": "not-a-number"},
        {"update_id": 1, "callback_query": {"id": "q", "from": SENDER, "data": "x" * 65}},
        {"update_id": 1, "callback_query": {"id": "q"}},
    ],
)
def test_invalid_updates_rejected(payload: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        TgUpdate.model_validate(payload)


def test_update_is_frozen() -> None:
    update = TgUpdate.model_validate({"update_id": 1})
    with pytest.raises(ValidationError):
        update.update_id = 2  # type: ignore[misc]

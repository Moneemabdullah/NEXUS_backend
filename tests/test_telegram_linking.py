"""TelegramLinkService: hashed single-use link codes and account (re)linking.

Runs on SQLite and, when $TEST_DATABASE_URL is set, on migrated PostgreSQL (incl. a
two-session double-redeem race).
"""

import asyncio
import hashlib
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.errors import AppError
from app.models import (
    Conversation,
    Integration,
    IntegrationProvider,
    IntegrationStatus,
    TelegramAccount,
    TelegramLinkCode,
)
from app.telegram.linking import (
    LinkCodeError,
    TelegramAccountConflictError,
    TelegramLinkService,
)
from app.telegram.schemas import TgUser
from app.utils.time import ensure_aware
from tests.fakes import make_user
from tests.telegram_fakes import OWNER_TG_ID, STRANGER_TG_ID

Factory = async_sessionmaker[AsyncSession]
T0 = datetime(2026, 12, 22, 6, 30, tzinfo=UTC)


class Clock:
    def __init__(self, start: datetime = T0) -> None:
        self.value = start

    def __call__(self) -> datetime:
        return self.value

    def advance(self, **kwargs: float) -> None:
        self.value += timedelta(**kwargs)


def settings(**overrides: object) -> Settings:
    values: dict[str, object] = {"environment": "test", "telegram_link_code_ttl_minutes": 10}
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def tg(user_id: int = OWNER_TG_ID, username: str | None = "owner", first: str = "Owner") -> TgUser:
    return TgUser(id=user_id, first_name=first, username=username)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def service(db_session: AsyncSession, clock: Clock) -> TelegramLinkService:
    return TelegramLinkService(db_session, settings(), now=clock)


async def codes(session: AsyncSession, user_id: uuid.UUID) -> list[TelegramLinkCode]:
    rows = await session.scalars(
        select(TelegramLinkCode)
        .where(TelegramLinkCode.user_id == user_id)
        .order_by(TelegramLinkCode.created_at)
        .execution_options(populate_existing=True)
    )
    return list(rows.all())


async def integration(session: AsyncSession, user_id: uuid.UUID) -> Integration | None:
    return await session.scalar(
        select(Integration)
        .where(Integration.user_id == user_id, Integration.provider == IntegrationProvider.TELEGRAM)
        .execution_options(populate_existing=True)
    )


# --- issuing -------------------------------------------------------------------------------


async def test_issue_stores_only_the_hash(
    service: TelegramLinkService, db_session: AsyncSession
) -> None:
    user = await make_user(db_session)
    issued = await service.issue_code(user.id)

    assert len(issued.code) == 32
    assert issued.expires_at == T0 + timedelta(minutes=10)
    (row,) = await codes(db_session, user.id)
    assert row.code_hash == hashlib.sha256(issued.code.encode()).hexdigest()
    assert row.code_hash != issued.code
    # The plain code is nowhere in the row.
    stored = [str(getattr(row, c.key)) for c in TelegramLinkCode.__table__.columns]
    assert all(issued.code not in value for value in stored)
    assert row.used_at is None and row.revoked_at is None


async def test_new_code_revokes_previous_unused_codes(
    service: TelegramLinkService, db_session: AsyncSession, clock: Clock
) -> None:
    user = await make_user(db_session)
    first = await service.issue_code(user.id)
    clock.advance(seconds=5)
    second = await service.issue_code(user.id)

    old, new = await codes(db_session, user.id)
    assert old.revoked_at is not None and new.revoked_at is None

    with pytest.raises(LinkCodeError):
        await service.redeem(first.code, telegram_user=tg(), chat_id=OWNER_TG_ID)
    account = await service.redeem(second.code, telegram_user=tg(), chat_id=OWNER_TG_ID)
    assert account.user_id == user.id


async def test_issue_rate_limit(
    service: TelegramLinkService, db_session: AsyncSession, clock: Clock
) -> None:
    user = await make_user(db_session)
    other = await make_user(db_session)
    for _ in range(5):
        await service.issue_code(user.id)
        clock.advance(seconds=10)
    with pytest.raises(AppError) as excinfo:
        await service.issue_code(user.id)
    assert excinfo.value.status_code == 429
    assert excinfo.value.code == "rate_limited"
    # Other users are unaffected.
    await service.issue_code(other.id)
    # The window slides: 10 minutes after the first code, one more is allowed.
    clock.value = T0 + timedelta(minutes=10, seconds=1)
    await service.issue_code(user.id)


# --- redeeming -----------------------------------------------------------------------------


async def test_redeem_valid_code_links_account(
    service: TelegramLinkService, db_session: AsyncSession
) -> None:
    user = await make_user(db_session)
    issued = await service.issue_code(user.id)

    account = await service.redeem(
        f"  {issued.code}\n", telegram_user=tg(), chat_id=OWNER_TG_ID + 1
    )

    assert account.user_id == user.id
    assert account.telegram_user_id == OWNER_TG_ID
    assert account.telegram_chat_id == OWNER_TG_ID + 1
    assert account.username == "owner" and account.first_name == "Owner"
    assert account.is_active is True and account.unlinked_at is None
    assert ensure_aware(account.linked_at) == T0
    (row,) = await codes(db_session, user.id)
    assert row.used_at is not None and row.used_by_telegram_user_id == OWNER_TG_ID

    found = await service.active_account_for_telegram_user(OWNER_TG_ID)
    assert found is not None and found.user_id == user.id
    integ = await integration(db_session, user.id)
    assert integ is not None
    assert integ.status == IntegrationStatus.CONNECTED
    assert integ.account_label == "@owner"
    assert integ.external_account_id == str(OWNER_TG_ID)
    assert integ.last_error is None


async def test_account_label_falls_back_to_first_name(
    service: TelegramLinkService, db_session: AsyncSession
) -> None:
    user = await make_user(db_session)
    issued = await service.issue_code(user.id)
    await service.redeem(issued.code, telegram_user=tg(username=None), chat_id=OWNER_TG_ID)
    integ = await integration(db_session, user.id)
    assert integ is not None and integ.account_label == "Owner"


async def test_expired_code_is_rejected(
    service: TelegramLinkService, db_session: AsyncSession, clock: Clock
) -> None:
    user = await make_user(db_session)
    issued = await service.issue_code(user.id)
    clock.advance(minutes=10)
    with pytest.raises(LinkCodeError) as excinfo:
        await service.redeem(issued.code, telegram_user=tg(), chat_id=OWNER_TG_ID)
    assert issued.code not in str(excinfo.value)
    assert await service.account_for_user(user.id) is None


async def test_reused_code_is_rejected(
    service: TelegramLinkService, db_session: AsyncSession
) -> None:
    user = await make_user(db_session)
    issued = await service.issue_code(user.id)
    await service.redeem(issued.code, telegram_user=tg(), chat_id=OWNER_TG_ID)
    with pytest.raises(LinkCodeError) as excinfo:
        await service.redeem(issued.code, telegram_user=tg(), chat_id=OWNER_TG_ID)
    assert str(excinfo.value) == "This link code is invalid or has expired."


async def test_unknown_code_is_rejected(
    service: TelegramLinkService, db_session: AsyncSession
) -> None:
    await make_user(db_session)
    with pytest.raises(LinkCodeError) as excinfo:
        await service.redeem("A" * 32, telegram_user=tg(), chat_id=OWNER_TG_ID)
    assert str(excinfo.value) == "This link code is invalid or has expired."


@pytest.mark.parametrize(
    "bad", ["", "short", "a" * 19, "a" * 65, "abc def ghi jkl mno pqr", "x" * 20 + "!", "é" * 25]
)
async def test_invalid_format_never_queries(clock: Clock, bad: str) -> None:
    class NoSession:
        def __getattr__(self, name: str) -> object:
            raise AssertionError(f"database touched via {name}")

    service = TelegramLinkService(NoSession(), settings(), now=clock)  # type: ignore[arg-type]
    with pytest.raises(LinkCodeError) as excinfo:
        await service.redeem(bad, telegram_user=tg(), chat_id=OWNER_TG_ID)
    assert str(excinfo.value) == "This link code is invalid or has expired."


async def test_conflict_with_another_users_active_link(
    service: TelegramLinkService, db_session: AsyncSession
) -> None:
    alice = await make_user(db_session)
    bob = await make_user(db_session)
    await service.redeem(
        (await service.issue_code(alice.id)).code, telegram_user=tg(), chat_id=OWNER_TG_ID
    )
    bob_code = await service.issue_code(bob.id)

    with pytest.raises(TelegramAccountConflictError) as excinfo:
        await service.redeem(bob_code.code, telegram_user=tg(), chat_id=OWNER_TG_ID)
    assert excinfo.value.status_code == 409
    assert bob_code.code not in excinfo.value.message

    assert await service.account_for_user(bob.id) is None
    still = await service.active_account_for_telegram_user(OWNER_TG_ID)
    assert still is not None and still.user_id == alice.id
    # Nothing was written for Bob: his code is untouched and no integration exists.
    (row,) = await codes(db_session, bob.id)
    assert row.used_at is None
    assert await integration(db_session, bob.id) is None


async def test_inactive_link_of_another_user_is_replaced(
    service: TelegramLinkService, db_session: AsyncSession
) -> None:
    alice = await make_user(db_session)
    bob = await make_user(db_session)
    await service.redeem(
        (await service.issue_code(alice.id)).code, telegram_user=tg(), chat_id=OWNER_TG_ID
    )
    assert await service.unlink(alice.id) is True

    account = await service.redeem(
        (await service.issue_code(bob.id)).code, telegram_user=tg(), chat_id=OWNER_TG_ID
    )
    assert account.user_id == bob.id
    db_session.expunge_all()
    assert await service.account_for_user(alice.id) is None


async def test_relink_to_different_telegram_account_resets_conversation(
    service: TelegramLinkService, db_session: AsyncSession, clock: Clock
) -> None:
    user = await make_user(db_session)
    user_id = user.id
    await service.redeem(
        (await service.issue_code(user_id)).code, telegram_user=tg(), chat_id=OWNER_TG_ID
    )
    conversation = Conversation(user_id=user_id)
    db_session.add(conversation)
    await db_session.flush()
    account = await service.account_for_user(user_id)
    assert account is not None
    account.conversation_id = conversation.id
    await db_session.commit()
    account_id = account.id

    # While the link is active, a code redeemed from another Telegram account is refused:
    # moving the channel needs an explicit unlink first.
    clock.advance(seconds=30)
    with pytest.raises(TelegramAccountConflictError):
        await service.redeem(
            (await service.issue_code(user_id)).code,
            telegram_user=tg(STRANGER_TG_ID, username="other"),
            chat_id=STRANGER_TG_ID,
        )
    await db_session.rollback()
    assert await service.unlink(user_id) is True

    clock.advance(seconds=30)
    relinked = await service.redeem(
        (await service.issue_code(user_id)).code,
        telegram_user=tg(STRANGER_TG_ID, username="other"),
        chat_id=STRANGER_TG_ID,
    )
    assert relinked.id == account_id  # one row per user, updated in place
    assert relinked.telegram_user_id == STRANGER_TG_ID
    assert relinked.telegram_chat_id == STRANGER_TG_ID
    assert relinked.conversation_id is None
    assert ensure_aware(relinked.linked_at) == T0 + timedelta(minutes=1)
    assert await service.active_account_for_telegram_user(OWNER_TG_ID) is None
    integ = await integration(db_session, user_id)
    assert integ is not None and integ.external_account_id == str(STRANGER_TG_ID)
    assert integ.account_label == "@other"


async def test_relink_with_same_account_keeps_conversation(
    service: TelegramLinkService, db_session: AsyncSession
) -> None:
    user = await make_user(db_session)
    await service.redeem(
        (await service.issue_code(user.id)).code, telegram_user=tg(), chat_id=OWNER_TG_ID
    )
    conversation = Conversation(user_id=user.id)
    db_session.add(conversation)
    await db_session.flush()
    account = await service.account_for_user(user.id)
    assert account is not None
    account.conversation_id = conversation.id
    await db_session.commit()

    relinked = await service.redeem(
        (await service.issue_code(user.id)).code,
        telegram_user=tg(username="renamed"),
        chat_id=OWNER_TG_ID,
    )
    assert relinked.conversation_id == conversation.id
    assert relinked.username == "renamed"
    count = await db_session.scalar(select(func.count()).select_from(TelegramAccount))
    assert count == 1


async def test_unlink_then_relink_with_new_code(
    service: TelegramLinkService, db_session: AsyncSession
) -> None:
    user = await make_user(db_session)
    await service.redeem(
        (await service.issue_code(user.id)).code, telegram_user=tg(), chat_id=OWNER_TG_ID
    )
    pending = await service.issue_code(user.id)

    assert await service.unlink(user.id) is True
    account = await service.account_for_user(user.id)
    assert account is not None and account.is_active is False
    assert account.unlinked_at is not None
    assert await service.active_account_for_telegram_user(OWNER_TG_ID) is None
    integ = await integration(db_session, user.id)
    assert integ is not None and integ.status == IntegrationStatus.REVOKED
    # Unlinking revoked the pending code.
    with pytest.raises(LinkCodeError):
        await service.redeem(pending.code, telegram_user=tg(), chat_id=OWNER_TG_ID)
    assert await service.unlink(user.id) is False

    relinked = await service.redeem(
        (await service.issue_code(user.id)).code, telegram_user=tg(), chat_id=OWNER_TG_ID
    )
    assert relinked.is_active is True and relinked.unlinked_at is None
    integ = await integration(db_session, user.id)
    assert integ is not None and integ.status == IntegrationStatus.CONNECTED


async def test_unlink_without_link_returns_false(
    service: TelegramLinkService, db_session: AsyncSession
) -> None:
    user = await make_user(db_session)
    assert await service.unlink(user.id) is False
    assert await integration(db_session, user.id) is None


# --- PostgreSQL race -----------------------------------------------------------------------


@pytest.mark.postgres
async def test_concurrent_double_redeem_has_one_winner(migrated_postgres_url: object) -> None:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from app.database.base import Base

    engine = create_async_engine(migrated_postgres_url, poolclass=NullPool)  # type: ignore[arg-type]
    factory: Factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as setup:
            user = await make_user(setup)
            issued = await TelegramLinkService(setup, settings()).issue_code(user.id)

        async def attempt(tg_id: int) -> str:
            async with factory() as session:
                try:
                    await TelegramLinkService(session, settings()).redeem(
                        issued.code, telegram_user=tg(tg_id), chat_id=tg_id
                    )
                except LinkCodeError:
                    return "rejected"
                return "linked"

        for _ in range(5):
            results = await asyncio.gather(attempt(OWNER_TG_ID), attempt(STRANGER_TG_ID))
            assert sorted(results) == ["linked", "rejected"]
            async with factory() as check:
                (row,) = (await check.scalars(select(TelegramLinkCode))).all()
                accounts = (await check.scalars(select(TelegramAccount))).all()
                assert len(accounts) == 1
                assert row.used_by_telegram_user_id == accounts[0].telegram_user_id
                # Reset the code for another round.
                row.used_at = None
                row.used_by_telegram_user_id = None
                await check.delete(accounts[0])
                await check.commit()
    finally:
        tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
        async with engine.begin() as conn:
            await conn.execute(text(f"TRUNCATE {tables} CASCADE"))
        await engine.dispose()

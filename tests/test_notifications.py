"""NotificationService on SQLite and (with $TEST_DATABASE_URL) PostgreSQL. No network."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.notifications.service as service_module
from app.core.config import Settings
from app.models import (
    Notification,
    NotificationChannel,
    NotificationStatus,
    NotificationType,
    TelegramAccount,
    User,
)
from app.notifications.channels import TelegramChannelAdapter, render_telegram_text
from app.notifications.service import NotificationDraft, NotificationService
from app.telegram.errors import (
    TelegramAuthError,
    TelegramBadRequestError,
    TelegramError,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotConfiguredError,
    TelegramNotFoundError,
    TelegramRateLimitError,
    TelegramServerError,
    TelegramTimeoutError,
)
from app.utils.time import ensure_aware
from tests.fakes import make_user
from tests.telegram_fakes import FakeBot

T0 = datetime(2026, 12, 22, 6, 30, tzinfo=UTC)
BODY_MARKER = "Top secret body 4242"
KEYBOARD = {"inline_keyboard": [[{"text": "OK", "callback_data": "apr:a:abc"}]]}


class Clock:
    def __init__(self, now: datetime = T0) -> None:
        self.current = now

    def __call__(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += timedelta(seconds=seconds)


class Harness:
    def __init__(self, session: AsyncSession, **settings: Any) -> None:
        self.session = session
        self.bot = FakeBot()
        self.clock = Clock()
        self.sleeps: list[float] = []
        self.settings = Settings(_env_file=None, environment="test", **settings)
        self.service = self.make_service(session)

    async def _sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    def make_service(self, session: AsyncSession) -> NotificationService:
        return NotificationService(session, self.settings, self.bot, self.clock, sleep=self._sleep)


@pytest.fixture
def h(db_session: AsyncSession) -> Harness:
    return Harness(db_session)


async def linked_user(
    session: AsyncSession, *, active: bool = True, chat_id: int | None = None
) -> User:
    user = await make_user(session)
    tg_id = uuid.uuid4().int % 10**12 + 1
    session.add(
        TelegramAccount(
            user_id=user.id,
            telegram_user_id=tg_id,
            telegram_chat_id=chat_id if chat_id is not None else tg_id,
            is_active=active,
            linked_at=T0,
        )
    )
    await session.commit()
    return user


def draft(user: User, **overrides: Any) -> NotificationDraft:
    values: dict[str, Any] = {
        "user_id": user.id,
        "notification_type": NotificationType.SYSTEM,
        "title": "Hello & welcome",
        "message": BODY_MARKER,
    }
    values.update(overrides)
    return NotificationDraft(**values)


async def account(session: AsyncSession, user: User) -> TelegramAccount:
    row = await session.scalar(
        select(TelegramAccount)
        .where(TelegramAccount.user_id == user.id)
        .execution_options(populate_existing=True)
    )
    assert row is not None
    return row


# --- success ---------------------------------------------------------------------------------


async def test_success_marks_sent(h: Harness) -> None:
    user = await linked_user(h.session, chat_id=555)
    row = await h.service.notify(draft(user, payload={"reply_markup": KEYBOARD, "x": 1}))

    assert row.status is NotificationStatus.SENT
    assert row.attempts == 1
    assert row.sent_at is not None and ensure_aware(row.sent_at) == T0
    assert row.provider_message_id == "1001"
    assert row.delivered_at is None  # Telegram has no delivery receipts for bots
    assert row.failed_at is None and row.error_summary is None
    assert row.next_attempt_at is None
    assert row.scheduled_at is not None and ensure_aware(row.scheduled_at) == T0

    (sent,) = h.bot.sent()
    assert sent["chat_id"] == 555
    assert sent["text"] == f"<b>Hello &amp; welcome</b>\n\n{BODY_MARKER}"
    assert sent["reply_markup"] == KEYBOARD
    assert sent["parse_mode"] == "HTML"


async def test_render_escapes_title_but_not_message() -> None:
    row = Notification(title="<a & b>", message="<i>x</i>")
    assert render_telegram_text(row) == "<b>&lt;a &amp; b&gt;</b>\n\n<i>x</i>"


async def test_no_reply_markup_by_default(h: Harness) -> None:
    user = await linked_user(h.session)
    await h.service.notify(draft(user))
    assert h.bot.sent()[0]["reply_markup"] is None


async def test_create_stores_queued_without_sending(h: Harness) -> None:
    user = await linked_user(h.session)
    row = await h.service.create(draft(user, title="x" * 300))
    assert row.status is NotificationStatus.QUEUED
    assert row.attempts == 0
    assert row.next_attempt_at is not None and ensure_aware(row.next_attempt_at) == T0
    assert len(row.title) == 200
    assert row.channel is NotificationChannel.TELEGRAM
    assert h.bot.sent() == []


# --- permanent failures ----------------------------------------------------------------------


async def test_not_linked_fails(h: Harness) -> None:
    user = await make_user(h.session)
    row = await h.service.notify(draft(user))
    assert row.status is NotificationStatus.FAILED
    assert row.error_summary is not None
    assert row.error_summary.startswith("telegram_not_linked")
    assert row.failed_at is not None
    assert row.attempts == 1
    assert h.bot.sent() == []
    assert await h.service.is_linked(user.id) is False


async def test_inactive_account_counts_as_not_linked(h: Harness) -> None:
    user = await linked_user(h.session, active=False)
    assert await h.service.is_linked(user.id) is False
    row = await h.service.notify(draft(user))
    assert row.status is NotificationStatus.FAILED
    assert row.error_summary is not None
    assert row.error_summary.startswith("telegram_not_linked")
    assert h.bot.sent() == []


async def test_forbidden_fails_and_keeps_link(h: Harness) -> None:
    user = await linked_user(h.session)
    h.bot.fail(
        "send_message",
        TelegramForbiddenError("Forbidden: bot was blocked by the user", error_code=403),
    )
    row = await h.service.notify(draft(user))
    assert row.status is NotificationStatus.FAILED
    assert row.error_summary is not None
    assert row.error_summary.startswith("chat_unreachable: Forbidden: bot was blocked")
    assert "link left active" in row.error_summary
    assert row.failed_at is not None
    assert (await account(h.session, user)).is_active is True
    assert len(h.bot.sent()) == 1
    assert h.sleeps == []


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (TelegramBadRequestError("Bad Request: chat not found", error_code=400), "bad_request"),
        (TelegramAuthError("Unauthorized", error_code=401), "telegram_auth_failed"),
        (TelegramNotFoundError("Not Found", error_code=404), "telegram_auth_failed"),
        (TelegramNotConfiguredError("token not set"), "telegram_not_configured"),
        (TelegramError("weird"), "telegram_error"),
    ],
)
async def test_permanent_errors(h: Harness, error: TelegramError, code: str) -> None:
    user = await linked_user(h.session)
    h.bot.fail("send_message", error)
    row = await h.service.notify(draft(user))
    assert row.status is NotificationStatus.FAILED
    assert row.error_summary is not None and row.error_summary.split(":")[0] == code
    assert row.attempts == 1
    assert len(h.bot.sent()) == 1
    assert h.sleeps == []


async def test_error_summary_is_redacted_and_has_no_message_text(h: Harness) -> None:
    user = await linked_user(h.session)
    h.bot.fail("send_message", TelegramBadRequestError("oops bearer abcdefghijklmnop"))
    row = await h.service.notify(draft(user))
    assert row.error_summary is not None
    assert "abcdefghijklmnop" not in row.error_summary
    assert "[REDACTED]" in row.error_summary
    assert BODY_MARKER not in row.error_summary


# --- rate limits -----------------------------------------------------------------------------


async def test_short_rate_limit_retries_inline(h: Harness) -> None:
    user = await linked_user(h.session)
    h.bot.fail("send_message", TelegramRateLimitError("Too Many Requests", retry_after=2))
    row = await h.service.notify(draft(user))
    assert h.sleeps == [2]
    assert row.status is NotificationStatus.SENT
    assert row.attempts == 2
    assert len(h.bot.sent()) == 2


async def test_long_rate_limit_stays_queued(h: Harness) -> None:
    user = await linked_user(h.session)
    h.bot.fail("send_message", TelegramRateLimitError("Too Many Requests", retry_after=60))
    row = await h.service.notify(draft(user))
    assert h.sleeps == []
    assert row.status is NotificationStatus.QUEUED
    assert row.attempts == 1
    assert row.next_attempt_at is not None
    assert ensure_aware(row.next_attempt_at) == T0 + timedelta(seconds=60)
    assert row.error_summary is not None and row.error_summary.startswith("rate_limited")
    assert row.failed_at is None and row.sent_at is None


async def test_rate_limit_with_attempts_exhausted_fails(db_session: AsyncSession) -> None:
    h = Harness(db_session, notification_max_attempts=1)
    user = await linked_user(h.session)
    h.bot.fail("send_message", TelegramRateLimitError("Too Many Requests", retry_after=1))
    row = await h.service.notify(draft(user))
    assert row.status is NotificationStatus.FAILED
    assert row.error_summary is not None
    assert row.error_summary.startswith("retries_exhausted: rate_limited")
    assert h.sleeps == []


# --- transient errors ------------------------------------------------------------------------


async def test_server_error_retries_then_succeeds(h: Harness) -> None:
    user = await linked_user(h.session)
    h.bot.fail("send_message", TelegramServerError("Bad Gateway", error_code=502))
    row = await h.service.notify(draft(user))
    assert h.sleeps == [0.5]
    assert row.status is NotificationStatus.SENT
    assert row.attempts == 2
    assert len(h.bot.sent()) == 2


async def test_transient_errors_exhaust_to_failed(h: Harness) -> None:
    user = await linked_user(h.session)
    h.bot.fail(
        "send_message",
        TelegramServerError("Bad Gateway", error_code=502),
        TelegramNetworkError("connection refused"),
        TelegramServerError("Bad Gateway", error_code=502),
    )
    row = await h.service.notify(draft(user))
    assert h.sleeps == [0.5, 1.0]
    assert row.status is NotificationStatus.FAILED
    assert row.attempts == 3
    assert row.error_summary is not None and row.error_summary.startswith("retries_exhausted")
    assert row.failed_at is not None
    assert len(h.bot.sent()) == 3


async def test_transient_errors_beyond_inline_budget_requeue(db_session: AsyncSession) -> None:
    h = Harness(db_session, notification_max_attempts=5)
    user = await linked_user(h.session)
    h.bot.fail("send_message", *(TelegramNetworkError("reset") for _ in range(3)))
    row = await h.service.notify(draft(user))
    assert h.sleeps == [0.5, 1.0]
    assert row.status is NotificationStatus.QUEUED
    assert row.attempts == 3
    assert row.next_attempt_at is not None and ensure_aware(row.next_attempt_at) > T0
    assert len(h.bot.sent()) == 3

    # A later scheduler run picks it up once due and finishes it.
    h.clock.advance(3600)
    assert await h.service.deliver_due() == 1
    final = await h.service.deliver(row)  # already SENT: no resend
    assert final.status is NotificationStatus.SENT
    assert final.attempts == 4
    assert len(h.bot.sent()) == 4


# --- unknown outcome -------------------------------------------------------------------------


async def test_timeout_is_unknown_and_never_resent(h: Harness) -> None:
    user = await linked_user(h.session)
    h.bot.fail("send_message", TelegramTimeoutError("timed out"))
    row = await h.service.notify(draft(user))
    assert row.status is NotificationStatus.UNKNOWN
    assert row.error_summary is not None
    assert row.error_summary.startswith("timeout_delivery_unknown")
    assert row.sent_at is None and row.failed_at is None
    assert h.sleeps == []

    again = await h.service.deliver(row)
    assert again.status is NotificationStatus.UNKNOWN
    h.clock.advance(86_400)
    assert await h.service.deliver_due() == 0
    assert len(h.bot.sent()) == 1


# --- idempotency -----------------------------------------------------------------------------


async def test_dedupe_returns_one_row_and_sends_once(h: Harness) -> None:
    user = await linked_user(h.session)
    first = await h.service.notify(draft(user, dedupe_key="k1"))
    second = await h.service.notify(draft(user, dedupe_key="k1", title="changed"))
    assert first.id == second.id
    assert second.title == "Hello & welcome"
    assert len(h.bot.sent()) == 1
    count = await h.session.scalar(
        select(func.count()).select_from(Notification).where(Notification.user_id == user.id)
    )
    assert count == 1


async def test_dedupe_key_is_per_user(h: Harness) -> None:
    alice = await linked_user(h.session)
    bob = await linked_user(h.session)
    a = await h.service.notify(draft(alice, dedupe_key="same"))
    b = await h.service.notify(draft(bob, dedupe_key="same"))
    assert a.id != b.id
    assert len(h.bot.sent()) == 2


async def test_create_race_returns_existing_row(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await linked_user(h.session)
    winner = await h.service.create(draft(user, dedupe_key="race"))

    original = NotificationService._find_by_dedupe
    calls = {"n": 0}

    async def miss_first(
        self: NotificationService, user_id: uuid.UUID, key: str
    ) -> Notification | None:
        calls["n"] += 1
        if calls["n"] == 1:
            return None  # as if the other request had not committed yet
        return await original(self, user_id, key)

    monkeypatch.setattr(NotificationService, "_find_by_dedupe", miss_first)
    loser = await h.service.create(draft(user, dedupe_key="race"))
    assert loser.id == winner.id
    assert calls["n"] == 2


async def test_create_race_keeps_the_callers_transaction(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dedupe conflict rolls back only a savepoint: the caller's loaded objects stay
    usable (no expiry, so no lazy load / MissingGreenlet) and its pending work survives."""
    user = await linked_user(h.session)
    winner = await h.service.create(draft(user, dedupe_key="race"))
    original = NotificationService._find_by_dedupe
    calls = {"n": 0}

    async def miss_first(
        self: NotificationService, user_id: uuid.UUID, key: str
    ) -> Notification | None:
        calls["n"] += 1
        return None if calls["n"] == 1 else await original(self, user_id, key)

    monkeypatch.setattr(NotificationService, "_find_by_dedupe", miss_first)
    tg = await account(h.session, user)
    tg.username = "pending_change"  # the caller's uncommitted work
    pending = Notification(
        user_id=user.id,
        channel=NotificationChannel.TELEGRAM,
        notification_type=NotificationType.SYSTEM,
        title="caller",
        message="caller",
        status=NotificationStatus.QUEUED,
        attempts=0,
    )
    h.session.add(pending)
    for commit in (True, False):
        calls["n"] = 0
        loser = await h.service.create(draft(user, dedupe_key="race"), commit=commit)
        assert loser.id == winner.id
        assert tg.username == "pending_change"  # not expired
        assert user.created_at is not None  # a loaded object is still readable
    await h.session.commit()
    assert (await account(h.session, user)).username == "pending_change"
    titles = set(
        (
            await h.session.scalars(
                select(Notification.title).where(Notification.user_id == user.id)
            )
        ).all()
    )
    assert titles == {"caller", winner.title}


async def test_create_without_commit_is_flushed_only(h: Harness) -> None:
    if h.session.get_bind().dialect.name != "postgresql":
        # pysqlite autocommits around a SAVEPOINT that opens the transaction.
        pytest.skip("needs real savepoints")
    user = await linked_user(h.session)
    row = await h.service.create(draft(user, dedupe_key="later"), commit=False)
    assert row.id is not None and row.status is NotificationStatus.QUEUED
    await h.session.rollback()
    assert await h.session.scalar(select(func.count()).select_from(Notification)) == 0


async def test_sent_row_is_never_resent(h: Harness) -> None:
    user = await linked_user(h.session)
    row = await h.service.notify(draft(user))
    for _ in range(3):
        row = await h.service.deliver(row)
    assert row.status is NotificationStatus.SENT
    assert row.attempts == 1
    assert len(h.bot.sent()) == 1


async def test_failed_row_is_not_redelivered(h: Harness) -> None:
    user = await make_user(h.session)
    first = await h.service.notify(draft(user, dedupe_key="f"))
    again = await h.service.notify(draft(user, dedupe_key="f"))
    assert again.id == first.id and again.status is NotificationStatus.FAILED
    assert again.attempts == 1


# --- scheduler entry point -------------------------------------------------------------------


async def test_deliver_due_picks_only_due_rows(h: Harness) -> None:
    user = await linked_user(h.session)
    due_late = await h.service.create(draft(user, title="late"))
    h.clock.advance(-60)
    due_early = await h.service.create(draft(user, title="early"))
    h.clock.advance(60)
    future = await h.service.create(draft(user, title="future"))
    future.next_attempt_at = T0 + timedelta(hours=1)
    sent = await h.service.notify(draft(user, title="already sent"))
    await h.session.commit()
    h.bot.calls.clear()

    assert await h.service.deliver_due(limit=10) == 2
    assert h.bot.texts == ["<b>early</b>\n\n" + BODY_MARKER, "<b>late</b>\n\n" + BODY_MARKER]
    for row, status in [
        (due_early, NotificationStatus.SENT),
        (due_late, NotificationStatus.SENT),
        (future, NotificationStatus.QUEUED),
        (sent, NotificationStatus.SENT),
    ]:
        await h.session.refresh(row)
        assert row.status is status
    assert await h.service.deliver_due() == 0


async def test_deliver_due_respects_limit(h: Harness) -> None:
    user = await linked_user(h.session)
    for i in range(3):
        await h.service.create(draft(user, title=f"n{i}"))
    assert await h.service.deliver_due(limit=2) == 2
    assert len(h.bot.sent()) == 2


async def test_history_is_persisted(h: Harness, session_factory: Any) -> None:
    user = await linked_user(h.session)
    h.bot.fail("send_message", TelegramRateLimitError("Too Many Requests", retry_after=30))
    row = await h.service.notify(draft(user, notification_type=NotificationType.REMINDER))
    h.clock.advance(31)
    assert await h.service.deliver_due() == 1

    async with session_factory() as fresh:
        stored = await fresh.get(Notification, row.id)
        assert stored is not None
        assert stored.status is NotificationStatus.SENT
        assert stored.attempts == 2
        assert stored.notification_type is NotificationType.REMINDER
        assert stored.error_summary is not None
        assert stored.error_summary.startswith("rate_limited")  # last failure kept
        assert stored.sent_at is not None
        assert ensure_aware(stored.sent_at) == T0 + timedelta(seconds=31)
        assert stored.provider_message_id == "1001"  # failed calls get no id
        assert stored.message == BODY_MARKER


# --- logging ---------------------------------------------------------------------------------


class RecordingLogger:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def info(self, event: str, **kwargs: Any) -> None:
        self.events.append((event, kwargs))

    warning = error = debug = exception = info


async def test_logs_hold_no_message_text(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = RecordingLogger()
    monkeypatch.setattr(service_module, "logger", recorder)
    user = await linked_user(h.session)
    h.bot.fail("send_message", TelegramServerError("Bad Gateway"))
    await h.service.notify(draft(user, title="Secret title 99"))

    assert recorder.events
    allowed = {"notification_id", "notification_type", "status", "error_class"}
    for _event, fields in recorder.events:
        assert set(fields) <= allowed
        flat = repr(fields)
        assert BODY_MARKER not in flat and "Secret title 99" not in flat
    assert ("TelegramServerError") in [f["error_class"] for _, f in recorder.events]
    assert recorder.events[-1][1]["status"] == "sent"


# --- concurrency (PostgreSQL) ----------------------------------------------------------------


@pytest.fixture
async def pg_factory(
    migrated_postgres_url: URL,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    from app.database.base import Base

    engine = create_async_engine(migrated_postgres_url, poolclass=NullPool)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
        async with engine.begin() as conn:
            await conn.execute(text(f"TRUNCATE {tables} CASCADE"))
        await engine.dispose()


class SlowBot(FakeBot):
    async def send_message(self, *args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(0.05)
        return await super().send_message(*args, **kwargs)


@pytest.mark.postgres
async def test_concurrent_deliver_sends_once(
    pg_factory: async_sessionmaker[AsyncSession],
) -> None:
    settings = Settings(_env_file=None, environment="test")
    bot = SlowBot()
    async with pg_factory() as setup:
        user = await linked_user(setup)
        row = await NotificationService(setup, settings, bot).create(draft(user))

    async def attempt() -> Notification:
        async with pg_factory() as session:
            service = NotificationService(session, settings, bot)
            return await service.deliver(row)

    results = await asyncio.gather(*(attempt() for _ in range(4)))
    assert len(bot.sent()) == 1
    statuses = sorted(r.status.value for r in results)
    assert statuses.count("sent") >= 1
    assert set(statuses) <= {"sent", "sending"}

    async with pg_factory() as check:
        stored = await check.get(Notification, row.id)
        assert stored is not None
        assert stored.status is NotificationStatus.SENT
        assert stored.attempts == 1


async def test_adapter_reports_link_state(h: Harness) -> None:
    adapter = TelegramChannelAdapter(h.session, h.bot)
    linked = await linked_user(h.session)
    unlinked = await make_user(h.session)
    assert await adapter.is_linked(linked.id) is True
    assert await adapter.is_linked(unlinked.id) is False

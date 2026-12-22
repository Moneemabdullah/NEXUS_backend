"""POST /api/v1/webhooks/telegram: authentication, body limits, ledger deduplication,
rate limiting and failure handling. Runs on SQLite and (with $TEST_DATABASE_URL) PostgreSQL.

The update handler is replaced with a recording fake; nothing talks to Telegram or Groq.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import Delete, Update, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

import app.database.session as session_module
from app.models import User
from app.models.enums import TelegramUpdateStatus
from app.models.telegram import TelegramAccount, TelegramUpdate
from app.telegram import handler as handler_module
from app.telegram import webhook as webhook_module
from app.telegram.dependencies import get_telegram_bot
from app.telegram.errors import TelegramForbiddenError
from app.telegram.handler import TelegramDeps
from app.telegram.schemas import TgUpdate
from app.telegram.webhook import STALE_PROCESSING_SECONDS
from tests.fakes import FakeProvider, api_client, build_api
from tests.telegram_fakes import (
    OWNER_TG_ID,
    STRANGER_TG_ID,
    FakeBot,
    callback_update,
    media_update,
    message_update,
)

Factory = async_sessionmaker[AsyncSession]
URL = "/api/v1/webhooks/telegram"
SECRET = "test-webhook-secret_123_0123456789abcdef"  # noqa: S105  (test value)
HEADERS = {"X-Telegram-Bot-Api-Secret-Token": SECRET}


@dataclass
class RecordingHandler:
    outcome: str = "message"
    error: Exception | None = None
    delay: float = 0.0
    calls: list[int] = field(default_factory=list)

    async def __call__(self, update: TgUpdate, deps: TelegramDeps) -> str:
        assert isinstance(deps, TelegramDeps)
        self.calls.append(update.update_id)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.outcome


@pytest.fixture
async def factory(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Factory]:
    monkeypatch.setattr(
        session_module, "get_session_factory", lambda settings=None: session_factory
    )
    yield session_factory


@pytest.fixture
def handler(monkeypatch: pytest.MonkeyPatch) -> RecordingHandler:
    fake = RecordingHandler()
    monkeypatch.setattr(handler_module, "handle_update", fake)
    return fake


@pytest.fixture
def bot() -> FakeBot:
    return FakeBot()


def make_app(bot: FakeBot, **overrides: Any) -> FastAPI:
    values: dict[str, Any] = {"telegram_webhook_secret": SECRET, "dev_auth_enabled": False}
    values.update(overrides)
    application = build_api(provider=FakeProvider(), **values)
    application.dependency_overrides[get_telegram_bot] = lambda: bot
    return application


@pytest.fixture
async def client(factory: Factory, bot: FakeBot) -> AsyncIterator[httpx.AsyncClient]:
    async with api_client(make_app(bot)) as c:
        yield c


async def ledger(factory: Factory) -> list[TelegramUpdate]:
    async with factory() as s:
        rows = await s.scalars(select(TelegramUpdate).order_by(TelegramUpdate.telegram_update_id))
        return list(rows.all())


async def seed(factory: Factory, *rows: TelegramUpdate) -> None:
    async with factory() as s:
        s.add_all(rows)
        await s.commit()


def ledger_row(
    update_id: int,
    *,
    user_id: int | None = OWNER_TG_ID,
    status: TelegramUpdateStatus = TelegramUpdateStatus.PROCESSED,
    age: timedelta = timedelta(0),
    attempts: int = 1,
) -> TelegramUpdate:
    when = datetime.now(UTC) - age
    return TelegramUpdate(
        telegram_update_id=update_id,
        update_type="message",
        telegram_user_id=user_id,
        processing_status=status,
        attempts=attempts,
        created_at=when,
        updated_at=when,
    )


async def link_owner(factory: Factory) -> None:
    async with factory() as s:
        user = User(email="owner@example.com")
        s.add(user)
        await s.flush()
        s.add(
            TelegramAccount(
                user_id=user.id,
                telegram_user_id=OWNER_TG_ID,
                telegram_chat_id=OWNER_TG_ID,
                linked_at=datetime.now(UTC),
            )
        )
        await s.commit()


def assert_envelope(response: httpx.Response, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    error: dict[str, Any] = response.json()["error"]
    assert error["code"] == code
    return error


# --- happy path -------------------------------------------------------------------------------


async def test_valid_update_is_processed_once_and_recorded(
    client: httpx.AsyncClient, factory: Factory, handler: RecordingHandler
) -> None:
    handler.outcome = "command:/tasks"
    response = await client.post(URL, json=message_update(1, "/tasks"), headers=HEADERS)
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert handler.calls == [1]
    (row,) = await ledger(factory)
    assert row.processing_status == TelegramUpdateStatus.PROCESSED
    assert row.outcome == "command:/tasks"
    assert row.update_type == "message"
    assert row.telegram_user_id == OWNER_TG_ID
    assert row.attempts == 1
    assert row.processed_at is not None
    assert row.error_summary is None


async def test_long_outcome_is_truncated(
    client: httpx.AsyncClient, factory: Factory, handler: RecordingHandler
) -> None:
    handler.outcome = "x" * 200
    assert (
        await client.post(URL, json=message_update(1, "hi"), headers=HEADERS)
    ).status_code == 200
    (row,) = await ledger(factory)
    assert row.outcome == "x" * 64


async def test_callback_query_passes_through(
    client: httpx.AsyncClient, factory: Factory, handler: RecordingHandler
) -> None:
    handler.outcome = "callback:approval"
    response = await client.post(URL, json=callback_update(7, "apr:1:approve"), headers=HEADERS)
    assert response.status_code == 200
    assert handler.calls == [7]
    (row,) = await ledger(factory)
    assert row.update_type == "callback_query"
    assert row.telegram_user_id == OWNER_TG_ID
    assert row.processing_status == TelegramUpdateStatus.PROCESSED
    assert row.outcome == "callback:approval"


# --- authentication ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [{}, {"X-Telegram-Bot-Api-Secret-Token": "wrong"}, {"X-Telegram-Bot-Api-Secret-Token": ""}],
)
async def test_missing_or_wrong_secret_is_rejected(
    client: httpx.AsyncClient,
    factory: Factory,
    handler: RecordingHandler,
    headers: dict[str, str],
) -> None:
    response = await client.post(URL, json=message_update(1, "hi"), headers=headers)
    error = assert_envelope(response, 401, "unauthorized")
    assert error["message"] == "Unauthorized"
    assert SECRET not in response.text
    assert handler.calls == []
    assert await ledger(factory) == []


async def test_wrong_secret_rejected_before_body_is_parsed(
    client: httpx.AsyncClient, factory: Factory, handler: RecordingHandler
) -> None:
    response = await client.post(
        URL, content=b"{not json", headers={"X-Telegram-Bot-Api-Secret-Token": "nope"}
    )
    assert_envelope(response, 401, "unauthorized")


async def test_unset_secret_rejects_everything(
    factory: Factory, bot: FakeBot, handler: RecordingHandler
) -> None:
    async with api_client(make_app(bot, telegram_webhook_secret=None)) as c:
        for headers in ({}, HEADERS):
            response = await c.post(URL, json=message_update(1, "hi"), headers=headers)
            assert_envelope(response, 503, "webhook_not_configured")
    assert handler.calls == []
    assert await ledger(factory) == []


async def test_no_get_endpoint(client: httpx.AsyncClient) -> None:
    assert (await client.get(URL, headers=HEADERS)).status_code == 405


# --- body validation ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        b"{not json SECRET-PAYLOAD",
        b'"SECRET-PAYLOAD"',
        b"[]",
        json.dumps({"message": {"text": "SECRET-PAYLOAD"}}).encode(),
        json.dumps({"update_id": "SECRET-PAYLOAD"}).encode(),
        json.dumps({"update_id": 2**70}).encode(),
        b"\xff\xfe SECRET-PAYLOAD",
    ],
)
async def test_invalid_body_is_400_without_echo(
    client: httpx.AsyncClient, factory: Factory, handler: RecordingHandler, body: bytes
) -> None:
    response = await client.post(
        URL, content=body, headers={**HEADERS, "Content-Type": "application/json"}
    )
    error = assert_envelope(response, 400, "bad_request")
    assert error["details"] is None
    assert "SECRET-PAYLOAD" not in response.text
    assert handler.calls == []
    assert await ledger(factory) == []


async def test_oversized_body_is_413(
    client: httpx.AsyncClient, factory: Factory, handler: RecordingHandler
) -> None:
    raw = message_update(1, "hi")
    raw["padding"] = "a" * (256 * 1024)
    response = await client.post(URL, content=json.dumps(raw).encode(), headers=HEADERS)
    assert_envelope(response, 413, "payload_too_large")
    assert handler.calls == []
    assert await ledger(factory) == []


async def test_oversized_streamed_body_without_length_is_413(
    client: httpx.AsyncClient, handler: RecordingHandler
) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(40):
            yield b" " * 10_000

    response = await client.post(URL, content=chunks(), headers=HEADERS)
    assert_envelope(response, 413, "payload_too_large")
    assert handler.calls == []


# --- deduplication ------------------------------------------------------------------------------


async def test_duplicate_after_processing_is_not_reprocessed(
    client: httpx.AsyncClient, factory: Factory, handler: RecordingHandler
) -> None:
    first = await client.post(URL, json=message_update(5, "hi"), headers=HEADERS)
    second = await client.post(URL, json=message_update(5, "hi"), headers=HEADERS)
    assert first.json() == {"ok": True}
    assert second.status_code == 200
    assert second.json() == {"ok": True, "duplicate": True}
    assert handler.calls == [5]
    (row,) = await ledger(factory)
    assert row.attempts == 1


@pytest.mark.parametrize("status", [TelegramUpdateStatus.IGNORED, TelegramUpdateStatus.FAILED])
async def test_duplicate_of_finished_update(
    client: httpx.AsyncClient,
    factory: Factory,
    handler: RecordingHandler,
    status: TelegramUpdateStatus,
) -> None:
    await seed(factory, ledger_row(9, status=status, age=timedelta(hours=1)))
    response = await client.post(URL, json=message_update(9, "hi"), headers=HEADERS)
    assert response.json() == {"ok": True, "duplicate": True}
    assert handler.calls == []


async def test_in_flight_duplicate_is_retried_not_acknowledged(
    client: httpx.AsyncClient, factory: Factory, handler: RecordingHandler
) -> None:
    """A 200 here would stop Telegram's retries and lose the update if the owner dies."""
    await seed(
        factory, ledger_row(11, status=TelegramUpdateStatus.PROCESSING, age=timedelta(seconds=30))
    )
    response = await client.post(URL, json=message_update(11, "hi"), headers=HEADERS)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "update_in_progress"
    assert handler.calls == []
    (row,) = await ledger(factory)
    assert row.processing_status == TelegramUpdateStatus.PROCESSING
    assert row.attempts == 1


async def test_stale_processing_is_reclaimed(
    client: httpx.AsyncClient, factory: Factory, handler: RecordingHandler
) -> None:
    stale = timedelta(seconds=STALE_PROCESSING_SECONDS + 60)
    await seed(
        factory, ledger_row(12, status=TelegramUpdateStatus.PROCESSING, age=stale, attempts=2)
    )
    response = await client.post(URL, json=message_update(12, "/tasks"), headers=HEADERS)
    assert response.json() == {"ok": True}
    assert handler.calls == [12]
    (row,) = await ledger(factory)
    assert row.processing_status == TelegramUpdateStatus.PROCESSED
    assert row.attempts == 3
    assert row.outcome == "message"


async def test_reclaimed_plain_message_is_abandoned_not_rerun(
    client: httpx.AsyncClient, factory: Factory, handler: RecordingHandler, bot: FakeBot
) -> None:
    """The dead attempt may have committed tool side effects; running the turn again could
    repeat them, so the person is told to resend instead."""
    stale = timedelta(seconds=STALE_PROCESSING_SECONDS + 60)
    await seed(
        factory, ledger_row(13, status=TelegramUpdateStatus.PROCESSING, age=stale, attempts=1)
    )
    response = await client.post(URL, json=message_update(13, "create a task"), headers=HEADERS)
    assert response.json() == {"ok": True}
    assert handler.calls == []
    (row,) = await ledger(factory)
    assert row.processing_status == TelegramUpdateStatus.FAILED
    assert row.outcome == "failed:abandoned"
    assert any("send it again" in t for t in bot.texts)


async def test_reclaimed_document_update_is_abandoned_not_rerun(
    client: httpx.AsyncClient, factory: Factory, handler: RecordingHandler, bot: FakeBot
) -> None:
    """A document runs download + extraction + an agent turn: like a plain message, a
    reclaimed one is never re-run (the import and turn may have been committed)."""
    stale = timedelta(seconds=STALE_PROCESSING_SECONDS + 60)
    await seed(
        factory, ledger_row(14, status=TelegramUpdateStatus.PROCESSING, age=stale, attempts=1)
    )
    raw = media_update(
        14, document={"file_id": "f1", "file_name": "routine.pdf"}, caption="/import this"
    )
    response = await client.post(URL, json=raw, headers=HEADERS)
    assert response.json() == {"ok": True}
    assert handler.calls == []
    assert bot.sent("get_file") == [] and bot.sent("download_file") == []
    (row,) = await ledger(factory)
    assert row.processing_status == TelegramUpdateStatus.FAILED
    assert row.outcome == "failed:abandoned"
    assert any("send it again" in t for t in bot.texts)


# --- unsupported updates ----------------------------------------------------------------------


async def test_unsupported_update_is_ignored(
    client: httpx.AsyncClient, factory: Factory, handler: RecordingHandler
) -> None:
    raw = {"update_id": 20, "channel_post": {"message_id": 1, "text": "x"}}
    response = await client.post(URL, json=raw, headers=HEADERS)
    assert response.json() == {"ok": True}
    assert handler.calls == []
    (row,) = await ledger(factory)
    assert row.update_type == "unsupported"
    assert row.telegram_user_id is None
    assert row.processing_status == TelegramUpdateStatus.IGNORED
    assert row.outcome == "ignored:unsupported"


async def test_edited_message_is_ignored(
    client: httpx.AsyncClient, factory: Factory, handler: RecordingHandler, bot: FakeBot
) -> None:
    raw = message_update(21, "edited text")
    raw["edited_message"] = raw.pop("message")
    response = await client.post(URL, json=raw, headers=HEADERS)
    assert response.json() == {"ok": True}
    assert handler.calls == []
    (row,) = await ledger(factory)
    assert row.update_type == "edited_message"
    assert row.processing_status == TelegramUpdateStatus.IGNORED
    assert row.outcome == "ignored:unsupported"
    assert bot.calls == []


# --- rate limiting --------------------------------------------------------------------------------


async def test_linked_sender_over_minute_limit_is_ignored(
    factory: Factory, bot: FakeBot, handler: RecordingHandler
) -> None:
    await link_owner(factory)
    await seed(factory, *(ledger_row(100 + i, age=timedelta(seconds=5)) for i in range(3)))
    # An old update outside the window does not count.
    await seed(factory, ledger_row(99, age=timedelta(minutes=5)))
    async with api_client(make_app(bot, telegram_max_updates_per_minute=4)) as c:
        ok = await c.post(URL, json=message_update(200, "hi"), headers=HEADERS)
        limited = await c.post(URL, json=message_update(201, "hi"), headers=HEADERS)
    assert ok.json() == {"ok": True} and limited.json() == {"ok": True}
    assert handler.calls == [200]
    rows = {r.telegram_update_id: r for r in await ledger(factory)}
    assert rows[200].processing_status == TelegramUpdateStatus.PROCESSED
    assert rows[201].processing_status == TelegramUpdateStatus.IGNORED
    assert rows[201].outcome == "ignored:rate_limited"
    assert bot.calls == []  # never reply to rate-limited updates


async def test_linked_sender_is_not_subject_to_unlinked_limit(
    factory: Factory, bot: FakeBot, handler: RecordingHandler
) -> None:
    await link_owner(factory)
    await seed(factory, *(ledger_row(100 + i, age=timedelta(minutes=10)) for i in range(5)))
    async with api_client(make_app(bot, telegram_max_unlinked_updates_per_hour=2)) as c:
        response = await c.post(URL, json=message_update(200, "hi"), headers=HEADERS)
    assert response.status_code == 200
    assert handler.calls == [200]


async def test_unlinked_sender_over_hourly_limit_is_ignored(
    factory: Factory, bot: FakeBot, handler: RecordingHandler
) -> None:
    await seed(
        factory,
        *(ledger_row(100 + i, user_id=STRANGER_TG_ID, age=timedelta(minutes=20)) for i in range(2)),
        ledger_row(98, user_id=STRANGER_TG_ID, age=timedelta(hours=2)),
        # Other senders' updates do not count.
        *(ledger_row(300 + i, user_id=OWNER_TG_ID, age=timedelta(minutes=1)) for i in range(5)),
    )
    async with api_client(make_app(bot, telegram_max_unlinked_updates_per_hour=3)) as c:
        ok = await c.post(
            URL, json=message_update(200, "LINK-1", user_id=STRANGER_TG_ID), headers=HEADERS
        )
        limited = await c.post(
            URL, json=message_update(201, "LINK-2", user_id=STRANGER_TG_ID), headers=HEADERS
        )
    assert ok.status_code == 200 and limited.status_code == 200
    assert handler.calls == [200]
    rows = {r.telegram_update_id: r for r in await ledger(factory)}
    assert rows[201].processing_status == TelegramUpdateStatus.IGNORED
    assert rows[201].outcome == "ignored:rate_limited_unlinked"
    assert bot.calls == []


async def test_inactive_account_counts_as_unlinked(
    factory: Factory, bot: FakeBot, handler: RecordingHandler
) -> None:
    await link_owner(factory)
    async with factory() as s:
        account = await s.scalar(select(TelegramAccount))
        assert account is not None
        account.is_active = False
        await s.commit()
    await seed(factory, *(ledger_row(100 + i, age=timedelta(minutes=10)) for i in range(2)))
    async with api_client(make_app(bot, telegram_max_unlinked_updates_per_hour=2)) as c:
        await c.post(URL, json=message_update(200, "hi"), headers=HEADERS)
    assert handler.calls == []
    (row,) = [r for r in await ledger(factory) if r.telegram_update_id == 200]
    assert row.outcome == "ignored:rate_limited_unlinked"


# --- failures ---------------------------------------------------------------------------------


async def test_handler_exception_is_recorded_as_failed_and_apologised(
    client: httpx.AsyncClient, factory: Factory, handler: RecordingHandler, bot: FakeBot
) -> None:
    handler.error = RuntimeError("boom with PRIVATE user content")
    response = await client.post(URL, json=message_update(30, "private stuff"), headers=HEADERS)
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    (row,) = await ledger(factory)
    assert row.processing_status == TelegramUpdateStatus.FAILED
    assert row.error_summary == "RuntimeError"
    assert row.outcome == "failed"
    (sent,) = bot.sent()
    assert sent["chat_id"] == OWNER_TG_ID
    assert "PRIVATE" not in sent["text"] and "boom" not in sent["text"]
    # A redelivery of the failed update is not retried.
    again = await client.post(URL, json=message_update(30, "private stuff"), headers=HEADERS)
    assert again.json() == {"ok": True, "duplicate": True}
    assert handler.calls == [30]


async def test_callback_handler_failure_apologises_to_callback_chat(
    client: httpx.AsyncClient, factory: Factory, handler: RecordingHandler, bot: FakeBot
) -> None:
    handler.error = ValueError("x")
    response = await client.post(URL, json=callback_update(31, "d", chat_id=4242), headers=HEADERS)
    assert response.status_code == 200
    assert [c["chat_id"] for c in bot.sent()] == [4242]


async def test_failed_apology_still_returns_200(
    client: httpx.AsyncClient, factory: Factory, handler: RecordingHandler, bot: FakeBot
) -> None:
    handler.error = RuntimeError("boom")
    bot.fail("send_message", TelegramForbiddenError("Forbidden: bot was blocked by the user"))
    response = await client.post(URL, json=message_update(32, "hi"), headers=HEADERS)
    assert response.status_code == 200
    (row,) = await ledger(factory)
    assert row.processing_status == TelegramUpdateStatus.FAILED


async def test_ledger_write_failure_is_503(
    client: httpx.AsyncClient,
    factory: Factory,
    handler: RecordingHandler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken_commit(self: AsyncSession) -> None:
        raise OperationalError("INSERT", {}, ConnectionError("db down"))

    monkeypatch.setattr(AsyncSession, "commit", broken_commit)
    response = await client.post(URL, json=message_update(40, "hi"), headers=HEADERS)
    assert_envelope(response, 503, "service_unavailable")
    assert "db down" not in response.text
    assert handler.calls == []
    monkeypatch.undo()
    assert await ledger(factory) == []


# --- logging ------------------------------------------------------------------------------------


async def test_logs_contain_no_text_username_or_secret(
    factory: Factory, bot: FakeBot, handler: RecordingHandler
) -> None:
    application = make_app(bot, log_level="DEBUG")
    with capture_logs() as logs:
        async with api_client(application) as c:
            await c.post(
                URL,
                json=message_update(50, "MESSAGE-TEXT-XYZ", username="USERNAME-XYZ"),
                headers=HEADERS,
            )
            handler.error = RuntimeError("ERROR-TEXT-XYZ")
            await c.post(
                URL,
                json=message_update(51, "MESSAGE-TEXT-XYZ", username="USERNAME-XYZ"),
                headers=HEADERS,
            )
            await c.post(URL, json=message_update(51, "again"), headers=HEADERS)
            await c.post(URL, json=message_update(52, "MESSAGE-TEXT-XYZ"), headers={})
            await c.post(URL, content=b"{MESSAGE-TEXT-XYZ", headers=HEADERS)
    events = {entry["event"] for entry in logs}
    assert {
        "telegram_update_processed",
        "telegram_update_failed",
        "telegram_update_duplicate",
    } <= events
    dump = repr(logs)
    for forbidden in ("MESSAGE-TEXT-XYZ", "USERNAME-XYZ", "ERROR-TEXT-XYZ", SECRET):
        assert forbidden not in dump
    allowed = {"event", "log_level", "update_id", "update_type", "status", "outcome"}
    for entry in logs:
        if str(entry["event"]).startswith("telegram_update_"):
            assert set(entry) <= allowed, entry


# --- concurrency (PostgreSQL) -------------------------------------------------------------------


async def test_concurrent_deliveries_process_exactly_once(
    factory: Factory, bot: FakeBot, handler: RecordingHandler
) -> None:
    bind = factory.kw["bind"]
    if bind.dialect.name != "postgresql":
        pytest.skip("needs real concurrent connections (PostgreSQL)")
    handler.delay = 0.3
    async with api_client(make_app(bot)) as c:
        responses = await asyncio.gather(
            *(c.post(URL, json=message_update(60, "hi"), headers=HEADERS) for _ in range(4))
        )
    bodies = [r.json() for r in responses if r.status_code == 200]
    assert bodies.count({"ok": True}) == 1
    # Losers either saw it in flight (503, Telegram retries) or already done (200 duplicate).
    for r in responses:
        assert r.status_code in (200, 503)
        if r.status_code == 503:
            assert r.json()["error"]["code"] == "update_in_progress"
    assert handler.calls == [60]
    (row,) = await ledger(factory)
    assert row.processing_status == TelegramUpdateStatus.PROCESSED
    assert row.attempts == 1


async def test_concurrent_stale_reclaim_has_one_winner(
    factory: Factory, bot: FakeBot, handler: RecordingHandler
) -> None:
    bind = factory.kw["bind"]
    if bind.dialect.name != "postgresql":
        pytest.skip("needs real concurrent connections (PostgreSQL)")
    stale = timedelta(seconds=STALE_PROCESSING_SECONDS + 60)
    await seed(factory, ledger_row(61, status=TelegramUpdateStatus.PROCESSING, age=stale))
    handler.delay = 0.3
    async with api_client(make_app(bot)) as c:
        responses = await asyncio.gather(
            *(c.post(URL, json=message_update(61, "/tasks"), headers=HEADERS) for _ in range(4))
        )
    assert [r.status_code for r in responses].count(200) >= 1
    assert all(r.status_code in (200, 503) for r in responses)
    assert handler.calls == [61]
    (row,) = await ledger(factory)
    assert row.attempts == 2
    assert row.processing_status == TelegramUpdateStatus.PROCESSED


# --- ledger failures after the claim ----------------------------------------------------------


ORIGINAL_EXECUTE = AsyncSession.execute
ORIGINAL_RATE_LIMIT = webhook_module._rate_limit_outcome


def _restore(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo this section's patches only (``monkeypatch.undo`` would also drop the session
    factory patched by the ``factory`` fixture)."""
    monkeypatch.setattr(AsyncSession, "execute", ORIGINAL_EXECUTE)
    monkeypatch.setattr(webhook_module, "_rate_limit_outcome", ORIGINAL_RATE_LIMIT)


def _fail_ledger_writes(monkeypatch: pytest.MonkeyPatch, kinds: tuple[type, ...]) -> list[str]:
    """Make ``AsyncSession.execute`` raise for UPDATE/DELETE statements on the ledger only;
    returns the list of statement kinds that were refused."""
    original = ORIGINAL_EXECUTE
    refused: list[str] = []

    async def execute(self: AsyncSession, statement: Any, *args: Any, **kwargs: Any) -> Any:
        table = getattr(statement, "table", None)
        if isinstance(statement, kinds) and getattr(table, "name", None) == "telegram_updates":
            refused.append(type(statement).__name__)
            raise OperationalError("UPDATE", {}, ConnectionError("db down"))
        return await original(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", execute)
    return refused


async def test_rate_limit_lookup_failure_releases_claim_and_is_503(
    client: httpx.AsyncClient,
    factory: Factory,
    handler: RecordingHandler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(*_args: Any, **_kwargs: Any) -> str | None:
        raise OperationalError("SELECT", {}, ConnectionError("db down"))

    monkeypatch.setattr(webhook_module, "_rate_limit_outcome", broken)
    with capture_logs() as logs:
        response = await client.post(URL, json=message_update(60, "hi"), headers=HEADERS)
    assert_envelope(response, 503, "service_unavailable")
    assert "db down" not in response.text
    assert handler.calls == []
    # The claim was released, so Telegram's retry is processed normally right away.
    assert await ledger(factory) == []
    (event,) = [e for e in logs if e["event"] == "telegram_ledger_unavailable"]
    assert event["error_type"] == "OperationalError"

    _restore(monkeypatch)
    retry = await client.post(URL, json=message_update(60, "hi"), headers=HEADERS)
    assert retry.json() == {"ok": True}
    assert handler.calls == [60]
    (row,) = await ledger(factory)
    assert row.processing_status == TelegramUpdateStatus.PROCESSED


async def test_rate_limit_failure_with_unreleasable_claim_is_503_then_in_flight(
    client: httpx.AsyncClient,
    factory: Factory,
    handler: RecordingHandler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(*_args: Any, **_kwargs: Any) -> str | None:
        raise OperationalError("SELECT", {}, ConnectionError("db down"))

    monkeypatch.setattr(webhook_module, "_rate_limit_outcome", broken)
    refused = _fail_ledger_writes(monkeypatch, (Delete,))
    response = await client.post(URL, json=message_update(61, "hi"), headers=HEADERS)
    assert_envelope(response, 503, "service_unavailable")
    assert refused == ["Delete"]
    (row,) = await ledger(factory)
    assert row.processing_status == TelegramUpdateStatus.PROCESSING

    # Until the row goes stale, a redelivery is told the update is still in flight.
    _restore(monkeypatch)
    again = await client.post(URL, json=message_update(61, "hi"), headers=HEADERS)
    assert_envelope(again, 503, "update_in_progress")
    assert handler.calls == []


async def test_finalize_failure_after_success_is_logged_not_raised(
    client: httpx.AsyncClient,
    factory: Factory,
    handler: RecordingHandler,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refused = _fail_ledger_writes(monkeypatch, (Update,))
    with capture_logs() as logs:
        response = await client.post(URL, json=message_update(62, "hi"), headers=HEADERS)
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert handler.calls == [62]
    assert refused == ["Update"]
    (event,) = [e for e in logs if e["event"] == "telegram_update_finalize_failed"]
    assert event["error_type"] == "OperationalError"
    assert "db down" not in repr(logs)
    # The row stays PROCESSING: a redelivery is answered "in flight", never re-run.
    _restore(monkeypatch)
    (row,) = await ledger(factory)
    assert row.processing_status == TelegramUpdateStatus.PROCESSING
    again = await client.post(URL, json=message_update(62, "hi"), headers=HEADERS)
    assert_envelope(again, 503, "update_in_progress")
    assert handler.calls == [62]


async def test_finalize_failure_after_handler_error_still_apologises(
    client: httpx.AsyncClient,
    factory: Factory,
    handler: RecordingHandler,
    bot: FakeBot,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler.error = RuntimeError("boom")
    _fail_ledger_writes(monkeypatch, (Update,))
    with capture_logs() as logs:
        response = await client.post(URL, json=message_update(63, "hi"), headers=HEADERS)
    assert response.status_code == 200
    assert [c["chat_id"] for c in bot.sent()] == [OWNER_TG_ID]
    events = [e["event"] for e in logs]
    assert "telegram_update_finalize_failed" in events
    _restore(monkeypatch)
    (row,) = await ledger(factory)
    assert row.processing_status == TelegramUpdateStatus.PROCESSING


async def test_finish_returns_false_on_os_error(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(factory, ledger_row(64, status=TelegramUpdateStatus.PROCESSING))
    (row,) = await ledger(factory)

    async def unreachable(self: AsyncSession, *_args: Any, **_kwargs: Any) -> Any:
        raise OSError("network unreachable")

    async with factory() as s:
        monkeypatch.setattr(AsyncSession, "execute", unreachable)
        ok = await webhook_module._finish(
            s, row.id, TelegramUpdateStatus.PROCESSED, "message", datetime.now(UTC)
        )
        _restore(monkeypatch)
        assert ok is False
        # Still usable after the rollback.
        assert await webhook_module._finish(
            s, row.id, TelegramUpdateStatus.PROCESSED, "message", datetime.now(UTC)
        )
    (done,) = await ledger(factory)
    assert done.processing_status == TelegramUpdateStatus.PROCESSED

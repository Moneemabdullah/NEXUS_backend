"""HTTP API: /api/v1/notifications on in-memory SQLite with a fake Telegram bot."""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.database.session as session_module
from app.api.v1.notifications import router as notifications_router
from app.models import (
    Notification,
    NotificationChannel,
    NotificationStatus,
    NotificationType,
    TelegramAccount,
    User,
)
from app.telegram.dependencies import get_telegram_bot
from app.telegram.errors import TelegramError, TelegramForbiddenError, TelegramTimeoutError
from tests.fakes import ALICE, BOB, api_client, build_api, make_user, sqlite_engine
from tests.telegram_fakes import OWNER_TG_ID, FakeBot

Factory = async_sessionmaker[AsyncSession]
URL = "/api/v1/notifications"
T0 = datetime(2026, 12, 22, 6, 0, tzinfo=UTC)


@pytest.fixture
async def factory(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Factory]:
    engine = await sqlite_engine()
    f = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(session_module, "get_session_factory", lambda settings=None: f)
    yield f
    await engine.dispose()


@pytest.fixture
def bot() -> FakeBot:
    return FakeBot()


@pytest.fixture
def application(bot: FakeBot) -> FastAPI:
    application = build_api()
    # Until the lead mounts the router in app/api/v1/__init__.py, include it here.
    if not any(getattr(r, "path", "").startswith(URL) for r in application.routes):
        application.include_router(notifications_router, prefix="/api/v1")
    application.dependency_overrides[get_telegram_bot] = lambda: bot
    return application


@pytest.fixture
async def client(factory: Factory, application: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with api_client(application) as c:
        yield c


async def user_named(factory: Factory, email: str, *, linked: bool = False) -> User:
    async with factory() as s:
        user = await make_user(s, email=email)
        if linked:
            s.add(
                TelegramAccount(
                    user_id=user.id,
                    telegram_user_id=OWNER_TG_ID,
                    telegram_chat_id=OWNER_TG_ID,
                    linked_at=T0,
                )
            )
            await s.commit()
        return user


async def add_rows(factory: Factory, user: User, specs: list[dict[str, object]]) -> list[str]:
    ids: list[str] = []
    async with factory() as s:
        for i, spec in enumerate(specs):
            row = Notification(
                user_id=user.id,
                channel=NotificationChannel.TELEGRAM,
                notification_type=spec.get("type", NotificationType.SYSTEM),
                title=f"n{i}",
                message="body",
                payload={"reply_markup": {"inline_keyboard": [[{"callback_data": "apr:a:x"}]]}},
                status=spec.get("status", NotificationStatus.SENT),
                attempts=1,
                created_at=T0 + timedelta(minutes=i),
            )
            s.add(row)
            await s.flush()
            ids.append(str(row.id))
        await s.commit()
    return ids


# --- auth ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [("GET", URL), ("GET", f"{URL}/{uuid.uuid4()}"), ("POST", f"{URL}/test")],
)
async def test_requires_auth(client: httpx.AsyncClient, method: str, path: str) -> None:
    response = await client.request(method, path)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"


# --- test endpoint ---------------------------------------------------------------------------


async def test_test_endpoint_409_when_not_linked(
    client: httpx.AsyncClient, factory: Factory, bot: FakeBot
) -> None:
    await user_named(factory, "alice@example.com")
    response = await client.post(f"{URL}/test", headers=ALICE)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "telegram_not_linked"
    assert bot.sent() == []
    listed = await client.get(URL, headers=ALICE)
    assert listed.json()["total"] == 0


async def test_test_endpoint_sends_and_returns_201(
    client: httpx.AsyncClient, factory: Factory, bot: FakeBot
) -> None:
    await user_named(factory, "alice@example.com", linked=True)
    response = await client.post(f"{URL}/test", headers=ALICE, json={"message": "<b>hi</b> & bye"})
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "sent"
    assert body["notification_type"] == "test"
    assert body["channel"] == "telegram"
    assert body["message"] == "&lt;b&gt;hi&lt;/b&gt; &amp; bye"
    assert body["provider_message_id"] == "1001"
    assert body["delivered_at"] is None
    assert body["sent_at"] is not None
    assert body["attempts"] == 1
    assert "payload" not in body
    (sent,) = bot.sent()
    assert sent["chat_id"] == OWNER_TG_ID
    assert sent["text"] == "<b>NEXUS test notification</b>\n\n&lt;b&gt;hi&lt;/b&gt; &amp; bye"


async def test_test_endpoint_default_message(
    client: httpx.AsyncClient, factory: Factory, bot: FakeBot
) -> None:
    await user_named(factory, "alice@example.com", linked=True)
    response = await client.post(f"{URL}/test", headers=ALICE)
    assert response.status_code == 201
    assert response.json()["message"]
    assert len(bot.sent()) == 1


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (
            TelegramForbiddenError("Forbidden: bot was blocked by the user"),
            "failed",
            "chat_unreachable",
        ),
        (TelegramTimeoutError("timed out"), "unknown", "timeout_delivery_unknown"),
    ],
)
async def test_test_endpoint_returns_real_status(
    client: httpx.AsyncClient,
    factory: Factory,
    bot: FakeBot,
    error: TelegramError,
    status: str,
    code: str,
) -> None:
    await user_named(factory, "alice@example.com", linked=True)
    bot.fail("send_message", error)
    response = await client.post(f"{URL}/test", headers=ALICE, json={"message": "secret words"})
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == status
    assert body["error_summary"].startswith(code)
    assert "secret words" not in body["error_summary"]


@pytest.mark.parametrize("payload", [{"message": "x" * 501}, {"message": ""}, {"other": 1}])
async def test_test_endpoint_validation(
    client: httpx.AsyncClient, factory: Factory, bot: FakeBot, payload: dict[str, object]
) -> None:
    await user_named(factory, "alice@example.com", linked=True)
    response = await client.post(f"{URL}/test", headers=ALICE, json=payload)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert bot.sent() == []


async def test_test_endpoint_accepts_500_chars(client: httpx.AsyncClient, factory: Factory) -> None:
    await user_named(factory, "alice@example.com", linked=True)
    response = await client.post(f"{URL}/test", headers=ALICE, json={"message": "x" * 500})
    assert response.status_code == 201


# --- list / get ------------------------------------------------------------------------------


async def test_list_newest_first_with_pagination(
    client: httpx.AsyncClient, factory: Factory
) -> None:
    alice = await user_named(factory, "alice@example.com")
    ids = await add_rows(factory, alice, [{} for _ in range(5)])
    page1 = (await client.get(URL, headers=ALICE, params={"limit": 2})).json()
    assert page1["total"] == 5 and page1["limit"] == 2 and page1["offset"] == 0
    assert [i["id"] for i in page1["items"]] == [ids[4], ids[3]]
    page3 = (await client.get(URL, headers=ALICE, params={"limit": 2, "offset": 4})).json()
    assert [i["id"] for i in page3["items"]] == [ids[0]]
    for item in page1["items"]:
        assert "payload" not in item
    assert "callback_data" not in str(page1)


async def test_list_filters(client: httpx.AsyncClient, factory: Factory) -> None:
    alice = await user_named(factory, "alice@example.com")
    ids = await add_rows(
        factory,
        alice,
        [
            {"status": NotificationStatus.SENT, "type": NotificationType.TEST},
            {"status": NotificationStatus.FAILED, "type": NotificationType.TEST},
            {"status": NotificationStatus.FAILED, "type": NotificationType.REMINDER},
        ],
    )

    async def listed(**params: str) -> list[str]:
        response = await client.get(URL, headers=ALICE, params=params)
        assert response.status_code == 200, response.text
        return [i["id"] for i in response.json()["items"]]

    assert await listed(status="failed") == [ids[2], ids[1]]
    assert await listed(notification_type="test") == [ids[1], ids[0]]
    assert await listed(status="failed", notification_type="test") == [ids[1]]
    assert await listed(channel="telegram") == [ids[2], ids[1], ids[0]]
    assert await listed(status="queued") == []
    bad = await client.get(URL, headers=ALICE, params={"status": "nope"})
    assert bad.status_code == 422


async def test_list_and_get_are_user_scoped(client: httpx.AsyncClient, factory: Factory) -> None:
    alice = await user_named(factory, "alice@example.com")
    await user_named(factory, "bob@example.com")
    (alice_id,) = await add_rows(factory, alice, [{}])

    own = await client.get(f"{URL}/{alice_id}", headers=ALICE)
    assert own.status_code == 200
    assert own.json()["id"] == alice_id
    assert "payload" not in own.json()

    other = await client.get(f"{URL}/{alice_id}", headers=BOB)
    assert other.status_code == 404
    assert other.json()["error"]["code"] == "not_found"
    assert (await client.get(URL, headers=BOB)).json()["total"] == 0

    missing = await client.get(f"{URL}/{uuid.uuid4()}", headers=ALICE)
    assert missing.status_code == 404
    assert (await client.get(f"{URL}/not-a-uuid", headers=ALICE)).status_code == 422


async def test_test_notification_appears_in_history(
    client: httpx.AsyncClient, factory: Factory
) -> None:
    await user_named(factory, "alice@example.com", linked=True)
    created = (await client.post(f"{URL}/test", headers=ALICE)).json()
    listed = (await client.get(URL, headers=ALICE, params={"notification_type": "test"})).json()
    assert [i["id"] for i in listed["items"]] == [created["id"]]
    fetched = (await client.get(f"{URL}/{created['id']}", headers=ALICE)).json()
    assert fetched["status"] == "sent"

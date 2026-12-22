"""HTTP API: /api/v1/reminders on in-memory SQLite with a fixed clock."""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.database.session as session_module
from app.api.v1.google_sync import get_clock
from app.models import (
    ReminderKind,
    ReminderStatus,
    ReminderTargetType,
    ScheduleItem,
    ScheduleItemKind,
    ScheduleItemStatus,
    TelegramAccount,
)
from tests.fakes import ALICE, BOB, api_client, build_api, make_user, sqlite_engine
from tests.telegram_fakes import OWNER_TG_ID

Factory = async_sessionmaker[AsyncSession]
URL = "/api/v1/reminders"
T0 = datetime(2026, 12, 23, 6, 0, tzinfo=UTC)  # 12:00 Asia/Dhaka


@pytest.fixture
async def factory(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Factory]:
    engine = await sqlite_engine()
    f = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(session_module, "get_session_factory", lambda settings=None: f)
    yield f
    await engine.dispose()


@pytest.fixture
def application() -> FastAPI:
    application = build_api()
    application.dependency_overrides[get_clock] = lambda: lambda: T0
    return application


@pytest.fixture
async def client(factory: Factory, application: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with api_client(application) as c:
        yield c


async def alice_exam(factory: Factory, *, linked: bool = False) -> uuid.UUID:
    async with factory() as s:
        user = await make_user(s, email="alice@example.com")
        item = ScheduleItem(
            user_id=user.id,
            kind=ScheduleItemKind.EXAM,
            title="Physics",
            starts_at=T0 + timedelta(days=5),
            ends_at=T0 + timedelta(days=5, hours=2),
            timezone="Asia/Dhaka",
            status=ScheduleItemStatus.CONFIRMED,
            dedupe_key="exam1",
        )
        s.add(item)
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
        return item.id


async def test_create_duplicate_read_patch_cancel(
    client: httpx.AsyncClient, factory: Factory
) -> None:
    item_id = await alice_exam(factory)
    body = {"target_type": "schedule_item", "target_id": str(item_id), "offset_minutes": 1440}
    created = await client.post(URL, json=body, headers=ALICE)
    assert created.status_code == 201, created.text
    assert created.headers["cache-control"] == "no-store"
    data = created.json()
    assert data["delivery"] == "in_app_only"
    assert data["delivery_status"] == "scheduled"
    assert data["kind"] == "exam"
    assert data["remind_at_local"] == "Sun 2026-12-27 09:00"
    assert data["duplicate"] is False
    again = await client.post(URL, json=body, headers=ALICE)
    assert again.status_code == 200 and again.json()["duplicate"] is True
    assert again.json()["id"] == data["id"]

    one = await client.get(f"{URL}/{data['id']}", headers=ALICE)
    assert one.status_code == 200 and one.json()["notification_status"] is None

    patched = await client.patch(f"{URL}/{data['id']}", json={"offset_minutes": 60}, headers=ALICE)
    assert patched.status_code == 200, patched.text
    assert patched.json()["offset_minutes"] == 60

    cancelled = await client.post(f"{URL}/{data['id']}/cancel", headers=ALICE)
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"


async def test_validation_and_errors(client: httpx.AsyncClient, factory: Factory) -> None:
    item_id = await alice_exam(factory)
    both = {
        "target_type": "schedule_item",
        "target_id": str(item_id),
        "offset_minutes": 60,
        "remind_at": "2026-12-24T10:00:00+06:00",
    }
    assert (await client.post(URL, json=both, headers=ALICE)).status_code == 422
    past = {
        "target_type": "schedule_item",
        "target_id": str(item_id),
        "remind_at": "2026-12-22T10:00:00+06:00",
    }
    res = await client.post(URL, json=past, headers=ALICE)
    assert res.status_code == 422 and res.json()["error"]["code"] == "reminder_in_past"
    custom = {"target_type": "custom", "remind_at": "2026-12-24T10:00:00+06:00"}
    res = await client.post(URL, json=custom, headers=ALICE)
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "custom_needs_title_and_time"
    custom["title"] = "Call the bank"
    res = await client.post(URL, json=custom, headers=ALICE)
    assert res.status_code == 201 and res.json()["kind"] == "custom"


async def test_user_isolation(client: httpx.AsyncClient, factory: Factory) -> None:
    item_id = await alice_exam(factory, linked=True)
    body = {"target_type": "schedule_item", "target_id": str(item_id), "offset_minutes": 120}
    created = (await client.post(URL, json=body, headers=ALICE)).json()
    assert created["delivery"] == "automation_not_configured"  # linked, but no tick secret
    assert (await client.post(URL, json=body, headers=BOB)).status_code == 404
    assert (await client.get(f"{URL}/{created['id']}", headers=BOB)).status_code == 404
    assert (await client.post(f"{URL}/{created['id']}/cancel", headers=BOB)).status_code == 404
    listed = (await client.get(URL, headers=BOB)).json()
    assert listed["total"] == 0
    mine = (await client.get(URL, headers=ALICE)).json()
    assert mine["total"] == 1 and mine["items"][0]["id"] == created["id"]


async def test_list_filters(client: httpx.AsyncClient, factory: Factory) -> None:
    item_id = await alice_exam(factory)
    for offset in (4320, 1440, 120):
        body = {"target_type": "schedule_item", "target_id": str(item_id), "offset_minutes": offset}
        assert (await client.post(URL, json=body, headers=ALICE)).status_code == 201
    res = await client.get(URL, params={"from": "2026-12-25", "to": "2026-12-28"}, headers=ALICE)
    assert res.status_code == 200
    assert [i["offset_minutes"] for i in res.json()["items"]] == [4320, 1440]
    sched = await client.get(URL, params={"status": "scheduled", "limit": 1}, headers=ALICE)
    assert sched.json()["total"] == 3 and len(sched.json()["items"]) == 1
    none = await client.get(URL, params={"status": ReminderStatus.SENT.value}, headers=ALICE)
    assert none.json()["total"] == 0
    by_target = await client.get(URL, params={"target_id": str(item_id)}, headers=ALICE)
    assert by_target.json()["total"] == 3
    assert all(
        i["target_type"] == ReminderTargetType.SCHEDULE_ITEM for i in by_target.json()["items"]
    )


async def test_preferences(client: httpx.AsyncClient, factory: Factory) -> None:
    await alice_exam(factory)
    prefs = await client.get(f"{URL}/preferences", headers=ALICE)
    assert prefs.status_code == 200
    by_kind = {p["kind"]: p for p in prefs.json()}
    assert len(by_kind) == len(ReminderKind)
    assert by_kind["exam"]["offsets_minutes"] == [4320, 1440, 120]
    assert by_kind["exam"]["is_default"] is True
    put = await client.put(
        f"{URL}/preferences/class",
        json={"offsets_minutes": [15], "enabled": True, "day_offset_time": "08:00"},
        headers=ALICE,
    )
    assert put.status_code == 200, put.text
    assert put.json()["offsets_minutes"] == [15] and put.json()["day_offset_time"] == "08:00:00"
    bad = await client.put(
        f"{URL}/preferences/exam", json={"offsets_minutes": [50000]}, headers=ALICE
    )
    assert bad.status_code == 422
    custom = await client.put(
        f"{URL}/preferences/custom", json={"offsets_minutes": [10]}, headers=ALICE
    )
    assert custom.status_code == 422 and custom.json()["error"]["code"] == "invalid_kind"

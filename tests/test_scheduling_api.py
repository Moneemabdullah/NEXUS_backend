"""HTTP API: /api/v1/schedule (agenda, items, routines) on in-memory SQLite."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, time

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.database.session as session_module
from app.api.v1.google_sync import get_clock
from app.models import CalendarEvent, DataSource, User, UserProfile
from app.models.enums import ClassSlotType, RoutineStatus
from app.models.scheduling import ClassRoutine, ClassSlot
from tests.fakes import ALICE, BOB, api_client, build_api, make_user, sqlite_engine

Factory = async_sessionmaker[AsyncSession]
URL = "/api/v1/schedule"
NOW = datetime(2026, 12, 23, 6, 0, tzinfo=UTC)  # Wed 23 Dec 12:00 Dhaka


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
    clock: Callable[[], datetime] = lambda: NOW  # noqa: E731
    application.dependency_overrides[get_clock] = lambda: clock
    return application


@pytest.fixture
async def client(factory: Factory, application: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with api_client(application) as c:
        yield c


async def user_named(factory: Factory, email: str) -> User:
    async with factory() as s:
        user = await make_user(s, email=email)
        s.add(UserProfile(user_id=user.id, timezone="Asia/Dhaka"))
        await s.commit()
        return user


EXAM = {
    "kind": "exam",
    "course_code": "CSE220",
    "date": "2026-12-24",
    "start_time": "10:00",
    "end_time": "12:00",
}


async def test_requires_auth(client: httpx.AsyncClient, factory: Factory) -> None:
    response = await client.get(f"{URL}/items")
    assert response.status_code == 401


async def test_items_crud_and_fixed_owner_change(
    client: httpx.AsyncClient, factory: Factory
) -> None:
    await user_named(factory, "alice@example.com")
    created = await client.post(f"{URL}/items", json=EXAM, headers=ALICE)
    assert created.status_code == 201, created.text
    assert created.headers["cache-control"] == "no-store"
    body = created.json()
    item = body["item"]
    assert item["title"] == "CSE220 exam" and item["fixed_commitment"] is True
    assert item["starts_at"].startswith("2026-12-24T04:00:00")
    assert body["created"] is True and body["conflicts"] == []

    again = await client.post(f"{URL}/items", json=EXAM, headers=ALICE)
    assert again.status_code == 200 and again.json()["duplicate"] is True

    invalid = await client.post(
        f"{URL}/items", json={**EXAM, "kind": "meeting", "end_time": None}, headers=ALICE
    )
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "invalid_schedule_item"
    extra = await client.post(
        f"{URL}/items", json={**EXAM, "user_id": str(uuid.uuid4())}, headers=ALICE
    )
    assert extra.status_code == 422

    # The authenticated owner may change a fixed commitment directly.
    patched = await client.patch(
        f"{URL}/items/{item['id']}", json={"start_time": "14:00"}, headers=ALICE
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["starts_at"].startswith("2026-12-24T08:00:00")
    assert patched.json()["ends_at"].startswith("2026-12-24T10:00:00")

    listed = await client.get(f"{URL}/items", params={"kind": "exam"}, headers=ALICE)
    assert listed.json()["total"] == 1
    one = await client.get(f"{URL}/items/{item['id']}", headers=ALICE)
    assert one.status_code == 200


async def test_user_isolation(client: httpx.AsyncClient, factory: Factory) -> None:
    await user_named(factory, "alice@example.com")
    await user_named(factory, "bob@example.com")
    created = (await client.post(f"{URL}/items", json=EXAM, headers=ALICE)).json()["item"]
    for response in (
        await client.get(f"{URL}/items/{created['id']}", headers=BOB),
        await client.patch(f"{URL}/items/{created['id']}", json={"title": "x"}, headers=BOB),
    ):
        assert response.status_code == 404
    assert (await client.get(f"{URL}/items", headers=BOB)).json()["total"] == 0
    agenda = await client.get(f"{URL}/agenda", params={"start": "2026-12-24"}, headers=BOB)
    assert agenda.json()["count"] == 0
    assert (await client.get(f"{URL}/routines", headers=BOB)).json() == []


async def test_agenda_and_routines(client: httpx.AsyncClient, factory: Factory) -> None:
    alice = await user_named(factory, "alice@example.com")
    async with factory() as s:
        s.add(
            CalendarEvent(
                user_id=alice.id,
                title="Dentist",
                starts_at=datetime(2026, 12, 24, 2, tzinfo=UTC),
                ends_at=datetime(2026, 12, 24, 3, tzinfo=UTC),
                source=DataSource.GOOGLE_CALENDAR,
                status="confirmed",
            )
        )
        routine = ClassRoutine(
            user_id=alice.id, name="Spring", timezone="Asia/Dhaka", status=RoutineStatus.ACTIVE
        )
        s.add(routine)
        await s.flush()
        s.add(
            ClassSlot(
                routine_id=routine.id,
                user_id=alice.id,
                weekday=3,
                start_time=time(13),
                end_time=time(14, 30),
                course_code="MAT110",
                slot_type=ClassSlotType.LAB,
                dedupe_key="k",
            )
        )
        await s.commit()
    await client.post(f"{URL}/items", json=EXAM, headers=ALICE)
    response = await client.get(
        f"{URL}/agenda", params={"start": "2026-12-24", "end": "2026-12-25"}, headers=ALICE
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["timezone"] == "Asia/Dhaka"
    assert [(i["source"], i["start_local"]) for i in body["items"]] == [
        ("calendar_event", "08:00"),
        ("schedule_item", "10:00"),
        ("class_slot", "13:00"),
    ]
    assert body["items"][0]["untrusted"] is True
    only = await client.get(
        f"{URL}/agenda", params={"start": "2026-12-24", "kinds": ["class"]}, headers=ALICE
    )
    assert [i["kind"] for i in only.json()["items"]] == ["class"]
    too_long = await client.get(
        f"{URL}/agenda", params={"start": "2026-12-01", "end": "2027-01-15"}, headers=ALICE
    )
    assert too_long.status_code == 422
    backwards = await client.get(
        f"{URL}/agenda", params={"start": "2026-12-24", "end": "2026-12-20"}, headers=ALICE
    )
    assert backwards.status_code == 422
    routines = (await client.get(f"{URL}/routines", headers=ALICE)).json()
    assert len(routines) == 1
    assert routines[0]["slots"][0]["weekday_name"] == "Thursday"
    assert routines[0]["slots"][0]["slot_type"] == "lab"

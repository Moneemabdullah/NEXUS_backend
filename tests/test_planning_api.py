"""HTTP API /api/v1/planning: preferences, generate/read/regenerate plans, block patches,
explanations and workload. Runs on SQLite and, with $TEST_DATABASE_URL, on PostgreSQL."""

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.database.session as session_module
from app.api.v1.google_sync import get_clock
from app.models import CalendarEvent, Task, User
from tests.fakes import ALICE, BOB, FIXED_NOW, api_client, build_api, make_user

Factory = async_sessionmaker[AsyncSession]
API = "/api/v1/planning"
TODAY = "2026-12-22"  # FIXED_NOW is 12:30 Asia/Dhaka
TOMORROW = "2026-12-23"


@pytest.fixture
def factory(session_factory: Factory, monkeypatch: pytest.MonkeyPatch) -> Iterator[Factory]:
    monkeypatch.setattr(
        session_module, "get_session_factory", lambda settings=None: session_factory
    )
    yield session_factory


@pytest.fixture
async def client(factory: Factory) -> AsyncIterator[httpx.AsyncClient]:
    application = build_api()
    application.dependency_overrides[get_clock] = lambda: lambda: FIXED_NOW
    async with api_client(application) as c:
        yield c


@pytest.fixture
async def alice(factory: Factory) -> User:
    async with factory() as s:
        user = await make_user(s, email="alice@example.com")
        s.add(Task(user_id=user.id, title="Write report", estimated_minutes=90))
        s.add(
            Task(
                user_id=user.id,
                title="Read chapter",
                estimated_minutes=60,
                due_at=FIXED_NOW + timedelta(days=1),
            )
        )
        await s.commit()
        return user


def ok(response: httpx.Response, status: int = 200) -> Any:
    assert response.status_code == status, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def error_code(response: httpx.Response, status: int) -> str:
    assert response.status_code == status, response.text
    code: str = response.json()["error"]["code"]
    return code


async def test_requires_authentication(client: httpx.AsyncClient) -> None:
    assert (await client.get(f"{API}/plans/{TODAY}")).status_code == 401


async def test_preferences_round_trip(client: httpx.AsyncClient, alice: User) -> None:
    prefs = ok(await client.get(f"{API}/preferences", headers=ALICE))
    assert prefs["stored"] is False and prefs["revision"] == 0
    assert prefs["timezone"] == "Asia/Dhaka"
    body = {
        "revision": 0,
        "buffer_minutes": 15,
        "personal_time": [{"start": "19:00", "end": "20:00"}],
    }
    updated = ok(await client.put(f"{API}/preferences", headers=ALICE, json=body))
    assert updated["stored"] is True and updated["revision"] == 1
    assert updated["buffer_minutes"] == 15
    window = updated["personal_time"][0]
    assert (window["start"][:5], window["end"][:5]) == ("19:00", "20:00")
    stale = await client.put(f"{API}/preferences", headers=ALICE, json=body)
    assert error_code(stale, 409) == "revision_conflict"
    bad = await client.put(
        f"{API}/preferences",
        headers=ALICE,
        json={"revision": 1, "focus_start": "20:00", "focus_end": "08:00"},
    )
    assert bad.status_code == 422
    unknown = await client.put(f"{API}/preferences", headers=ALICE, json={"revision": 1, "x": 1})
    assert unknown.status_code == 422


async def test_generate_read_and_stability(client: httpx.AsyncClient, alice: User) -> None:
    empty = ok(await client.get(f"{API}/plans/{TODAY}", headers=ALICE))
    assert empty["exists"] is False and empty["blocks"] == []
    first = ok(await client.post(f"{API}/plans/generate", headers=ALICE, json={"days": 2}))
    assert first["changed"] is True
    assert [d["date"] for d in first["days"]] == [TODAY, TOMORROW]
    blocks = [b for d in first["days"] for b in d["blocks"] if b["kind"] == "task"]
    assert sum(b["planned_minutes"] for b in blocks) == 150
    assert blocks[0]["task_title"] == "Read chapter"  # due tomorrow goes first
    assert all(b["start_local"] >= "12:40" for b in first["days"][0]["blocks"])
    again = ok(await client.post(f"{API}/plans/generate", headers=ALICE, json={"days": 2}))
    assert again["changed"] is False
    day = ok(await client.get(f"{API}/plans/{TODAY}", headers=ALICE))
    assert day["exists"] is True and day["revision"] == 1 and day["status"] == "draft"
    week = ok(await client.get(f"{API}/plans", headers=ALICE, params={"days": 3}))
    assert len(week["days"]) == 3 and len(week["workload"]) == 3
    load = ok(await client.get(f"{API}/workload", headers=ALICE, params={"days": 2}))
    assert load[0]["date"] == TODAY and load[0]["planned_minutes"] >= 60
    past = await client.post(f"{API}/plans/2026-12-20/regenerate", headers=ALICE)
    assert error_code(past, 422) == "planning_error"
    regen = ok(
        await client.post(
            f"{API}/plans/{TODAY}/regenerate", headers=ALICE, json={"force_reshuffle": True}
        )
    )
    assert regen["revision"] == 2
    too_many = await client.post(f"{API}/plans/generate", headers=ALICE, json={"days": 30})
    assert too_many.status_code == 422


async def test_block_patch_explain_and_conflicts(
    client: httpx.AsyncClient, alice: User, factory: Factory
) -> None:
    generated = ok(await client.post(f"{API}/plans/generate", headers=ALICE, json={}))
    block = generated["days"][0]["blocks"][0]
    block_id = block["id"]
    explained = ok(await client.get(f"{API}/blocks/{block_id}/explanation", headers=ALICE))
    assert "due_soon" in {r["code"] for r in explained["reasons"]}

    start = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)  # 15:00 Dhaka tomorrow
    duration = timedelta(minutes=block["planned_minutes"])
    async with factory() as s:
        s.add(
            CalendarEvent(
                user_id=alice.id,
                title="Meeting",
                starts_at=start,
                ends_at=start + timedelta(hours=1),
            )
        )
        await s.commit()
    conflict = await client.patch(
        f"{API}/blocks/{block_id}",
        headers=ALICE,
        json={"starts_at": start.isoformat(), "ends_at": (start + duration).isoformat()},
    )
    assert error_code(conflict, 422) == "block_conflict"
    assert conflict.json()["error"]["details"][0]["kind"] == "calendar_event"
    wrong = await client.patch(
        f"{API}/blocks/{block_id}",
        headers=ALICE,
        json={
            "starts_at": (start + timedelta(hours=2)).isoformat(),
            "ends_at": (start + timedelta(hours=2, minutes=5)).isoformat(),
        },
    )
    assert error_code(wrong, 422) == "planning_error"
    later = start + timedelta(hours=2)
    moved = ok(
        await client.patch(
            f"{API}/blocks/{block_id}",
            headers=ALICE,
            json={"starts_at": later.isoformat(), "ends_at": (later + duration).isoformat()},
        )
    )
    assert moved["pinned"] is True and moved["plan_date"] == TOMORROW
    assert moved["start_local"] == "17:00"
    done = ok(
        await client.patch(
            f"{API}/blocks/{block_id}", headers=ALICE, json={"status": "done", "actual_minutes": 50}
        )
    )
    assert done["status"] == "done"
    async with factory() as s:
        assert await s.scalar(select(Task.id).where(Task.user_id == alice.id)) is not None

    # Bob cannot see or touch Alice's block.
    assert error_code(await client.get(f"{API}/blocks/{block_id}/explanation", headers=BOB), 404)
    assert error_code(
        await client.patch(f"{API}/blocks/{block_id}", headers=BOB, json={"pinned": False}), 404
    )
    bob_day = ok(await client.get(f"{API}/plans/{TOMORROW}", headers=BOB))
    assert bob_day["blocks"] == []

"""HTTP API: /api/v1/tasks on in-memory SQLite (owner scoping, dedupe, progress,
dependencies, breakdown, overdue, carry-over delegation)."""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.database.session as session_module
from app.api.v1.google_sync import get_clock
from app.models import PlanBlock, PlanBlockStatus, Schedule, Task, User
from app.planning.service import CarryOverResult, PlanningService
from app.schemas.tasks import CarryOverRead
from tests.conftest import make_settings
from tests.fakes import ALICE, BOB, api_client, build_api, make_user, sqlite_engine

Factory = async_sessionmaker[AsyncSession]
URL = "/api/v1/tasks"
NOW = datetime(2026, 12, 22, 6, 30, tzinfo=UTC)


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
    application.dependency_overrides[get_clock] = lambda: lambda: NOW
    return application


@pytest.fixture
async def client(factory: Factory, application: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with factory() as s:
        await make_user(s, email="alice@example.com")
        await make_user(s, email="bob@example.com")
    async with api_client(application) as c:
        yield c


async def _create(client: httpx.AsyncClient, **body: Any) -> dict[str, Any]:
    response = await client.post(URL, headers=ALICE, json=body)
    assert response.status_code == 201, response.text
    data: dict[str, Any] = response.json()
    return data


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", URL),
        ("POST", URL),
        ("GET", f"{URL}/overdue"),
        ("GET", f"{URL}/{uuid.uuid4()}"),
        ("POST", f"{URL}/{uuid.uuid4()}/complete"),
    ],
)
async def test_requires_auth(client: httpx.AsyncClient, method: str, path: str) -> None:
    response = await client.request(method, path)
    assert response.status_code == 401


async def test_create_duplicate_and_get(client: httpx.AsyncClient) -> None:
    body = {"title": "Pay rent", "due_at": "2026-12-31T10:00:00+06:00", "category": "errand"}
    created = await _create(client, **body)
    assert created["duplicate"] is False
    assert created["category"] == "errand"
    assert created["original_due_at"] == created["due_at"]
    again = await client.post(URL, headers=ALICE, json={**body, "title": "pay RENT"})
    assert again.status_code == 200
    assert again.json()["duplicate"] is True
    assert again.json()["id"] == created["id"]
    response = await client.get(f"{URL}/{created['id']}", headers=ALICE)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    detail = response.json()
    assert detail["depends_on"] == [] and detail["subtasks"] == []
    listed = await client.get(URL, headers=ALICE)
    assert listed.json()["total"] == 1


async def test_owner_isolation(client: httpx.AsyncClient) -> None:
    task = await _create(client, title="Alice only")
    for method, path, body in [
        ("GET", f"{URL}/{task['id']}", None),
        ("PATCH", f"{URL}/{task['id']}", {"title": "mine"}),
        ("POST", f"{URL}/{task['id']}/complete", None),
        ("POST", f"{URL}/{task['id']}/progress", {"progress_percent": 10}),
        ("POST", f"{URL}/{task['id']}/breakdown", {"steps": [{"title": "s"}]}),
    ]:
        response = await client.request(method, path, headers=BOB, json=body)
        assert response.status_code == 404, (method, path)
        assert response.json()["error"]["code"] == "not_found"
    assert (await client.get(URL, headers=BOB)).json()["total"] == 0


async def test_create_validation(client: httpx.AsyncClient) -> None:
    for body in [
        {"title": ""},
        {"title": "x", "due_at": "2026-12-31T10:00:00"},
        {"title": "x", "user_id": str(uuid.uuid4())},
        {"title": "x", "estimated_minutes": 0},
    ]:
        response = await client.post(URL, headers=ALICE, json=body)
        assert response.status_code == 422, body
    bad_rule = await client.post(URL, headers=ALICE, json={"title": "x", "recurrence_rule": "X"})
    assert bad_rule.status_code == 422
    assert bad_rule.json()["error"]["code"] == "invalid_recurrence"


async def test_patch_progress_complete(client: httpx.AsyncClient) -> None:
    task = await _create(
        client, title="Essay", due_at="2026-12-23T12:00:00+00:00", estimated_minutes=100
    )
    tid = task["id"]
    patched = await client.patch(
        f"{URL}/{tid}",
        headers=ALICE,
        json={"due_at": "2026-12-25T12:00:00+00:00", "priority": "urgent"},
    )
    assert patched.status_code == 200, patched.text
    data = patched.json()
    assert data["priority"] == "urgent"
    assert data["due_at"].startswith("2026-12-25T12:00:00")
    assert data["original_due_at"].startswith("2026-12-23T12:00:00")

    progress = await client.post(
        f"{URL}/{tid}/progress",
        headers=ALICE,
        json={"progress_percent": 30, "spent_minutes_delta": 25},
    )
    assert progress.status_code == 200
    assert progress.json()["status"] == "in_progress"
    assert progress.json()["remaining_minutes"] == 70

    status_patch = await client.patch(f"{URL}/{tid}", headers=ALICE, json={"status": "blocked"})
    assert status_patch.json()["status"] == "blocked"

    done = await client.post(f"{URL}/{tid}/complete", headers=ALICE)
    assert done.status_code == 200
    assert done.json()["status"] == "done"
    assert done.json()["progress_percent"] == 100
    assert done.json()["completed_at"] is not None


async def test_overdue_and_upcoming(client: httpx.AsyncClient) -> None:
    late = await _create(client, title="Late", due_at="2026-12-21T10:00:00+00:00")
    soon = await _create(client, title="Soon", due_at="2026-12-24T10:00:00+00:00")
    await _create(client, title="Far", due_at="2027-02-24T10:00:00+00:00")
    overdue = (await client.get(f"{URL}/overdue", headers=ALICE)).json()
    assert [t["id"] for t in overdue["items"]] == [late["id"]]
    assert overdue["items"][0]["overdue"] is True
    upcoming = (await client.get(f"{URL}/upcoming?days=7", headers=ALICE)).json()
    assert [t["id"] for t in upcoming["items"]] == [soon["id"]]
    assert (await client.get(f"{URL}/upcoming?days=31", headers=ALICE)).status_code == 422


async def test_dependencies_and_breakdown(client: httpx.AsyncClient) -> None:
    a = await _create(client, title="A")
    b = await _create(client, title="B")
    added = await client.post(
        f"{URL}/{b['id']}/dependencies", headers=ALICE, json={"depends_on_task_id": a["id"]}
    )
    assert added.status_code == 201
    assert added.json() == {"task_id": b["id"], "depends_on_task_id": a["id"], "created": True}
    again = await client.post(
        f"{URL}/{b['id']}/dependencies", headers=ALICE, json={"depends_on_task_id": a["id"]}
    )
    assert again.status_code == 200
    cycle = await client.post(
        f"{URL}/{a['id']}/dependencies", headers=ALICE, json={"depends_on_task_id": b["id"]}
    )
    assert cycle.status_code == 409
    assert cycle.json()["error"]["code"] == "dependency_cycle"
    detail = (await client.get(f"{URL}/{b['id']}", headers=ALICE)).json()
    assert detail["depends_on"] == [a["id"]]
    deleted = await client.delete(f"{URL}/{b['id']}/dependencies/{a['id']}", headers=ALICE)
    assert deleted.status_code == 204
    missing = await client.delete(f"{URL}/{b['id']}/dependencies/{a['id']}", headers=ALICE)
    assert missing.status_code == 404

    steps = {"steps": [{"title": "One", "estimated_minutes": 30}, {"title": "Two"}]}
    broken = await client.post(f"{URL}/{a['id']}/breakdown", headers=ALICE, json=steps)
    assert broken.status_code == 201
    subtasks = broken.json()
    assert [s["title"] for s in subtasks] == ["One", "Two"]
    detail = (await client.get(f"{URL}/{a['id']}", headers=ALICE)).json()
    assert [s["id"] for s in detail["subtasks"]] == [s["id"] for s in subtasks]
    second = (await client.get(f"{URL}/{subtasks[1]['id']}", headers=ALICE)).json()
    assert second["depends_on"] == [subtasks[0]["id"]]


async def test_list_filters(client: httpx.AsyncClient) -> None:
    await _create(client, title="Work", kind="work")
    await _create(client, title="Gym", category="health")
    work = (await client.get(f"{URL}?kind=work", headers=ALICE)).json()
    assert [t["title"] for t in work["items"]] == ["Work"]
    health = (await client.get(f"{URL}?category=health", headers=ALICE)).json()
    assert [t["title"] for t in health["items"]] == ["Gym"]
    page = (await client.get(f"{URL}?limit=1&offset=1", headers=ALICE)).json()
    assert page["total"] == 2 and len(page["items"]) == 1


async def test_reschedule_unfinished_delegates_to_planning(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[date, str]] = []
    block_id = uuid.UUID(int=1)

    class FakePlanning:
        def __init__(self, session: Any, settings: Any, user_id: Any, *, now: Any) -> None:
            pass

        async def carry_over_unfinished(self, from_day: date, to: str, **_: Any) -> CarryOverResult:
            calls.append((from_day, to))
            return CarryOverResult(
                from_date=from_day, carried_block_ids=(block_id,), task_ids=(), plan=None
            )

    import app.api.v1.tasks as tasks_api

    monkeypatch.setattr(tasks_api, "PlanningService", FakePlanning)
    response = await client.post(f"{URL}/reschedule-unfinished", headers=ALICE, json={})
    assert response.status_code == 200, response.text
    assert response.json() == {
        "from_date": "2026-12-22",
        "to": "tomorrow",
        "carried_block_ids": [str(block_id)],
        "task_ids": [],
        "plan_changed": None,
        "plan_ids": [],
        "warnings": [],
        "due_dates_changed": False,
    }
    assert calls == [(date(2026, 12, 22), "tomorrow")]
    explicit = await client.post(
        f"{URL}/reschedule-unfinished",
        headers=ALICE,
        json={"from_date": "2026-12-20", "to": "next_free"},
    )
    assert explicit.status_code == 200
    assert calls[-1] == (date(2026, 12, 20), "next_free")


async def test_reschedule_unfinished_with_the_real_planner(
    client: httpx.AsyncClient, factory: Factory
) -> None:
    task = await _create(
        client, title="Essay", due_at=(NOW + timedelta(days=3)).isoformat(), estimated_minutes=60
    )
    task_id = uuid.UUID(task["id"])
    async with factory() as s:
        user = await s.scalar(select(User).where(User.email == "alice@example.com"))
        assert user is not None
        planning = PlanningService(s, make_settings(), user.id, now=NOW)
        today = await planning.today()
        await planning.generate(today, 3, commit=True)
        todays = (
            await s.scalars(
                select(PlanBlock.id)
                .join(Schedule, Schedule.id == PlanBlock.plan_id)
                .where(
                    Schedule.user_id == user.id,
                    Schedule.plan_date == today,
                    PlanBlock.task_id == task_id,
                    PlanBlock.status == PlanBlockStatus.PROPOSED,
                )
            )
        ).all()
    assert todays, "the planner should place the essay today"
    response = await client.post(f"{URL}/reschedule-unfinished", headers=ALICE, json={})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["from_date"] == today.isoformat() and body["to"] == "tomorrow"
    assert sorted(body["carried_block_ids"]) == sorted(str(b) for b in todays)
    assert body["task_ids"] == [str(task_id)]
    assert body["plan_changed"] is True and body["plan_ids"]
    assert body["due_dates_changed"] is False
    assert set(body) == set(CarryOverRead.model_fields)
    after = (await client.get(f"{URL}/{task_id}", headers=ALICE)).json()
    assert after["due_at"] == task["due_at"]
    async with factory() as s:
        row = await s.get(Task, task_id)
        assert row is not None and row.reschedule_count == 1
        assert row.not_before is not None
        moved = await s.get(PlanBlock, todays[0])
        assert moved is not None and moved.status == PlanBlockStatus.MOVED


async def test_upcoming_window_respects_clock(client: httpx.AsyncClient) -> None:
    due = (NOW + timedelta(days=2)).isoformat()
    task = await _create(client, title="Soon", due_at=due)
    items = (await client.get(f"{URL}/upcoming?days=1", headers=ALICE)).json()["items"]
    assert items == []
    items = (await client.get(f"{URL}/upcoming?days=2", headers=ALICE)).json()["items"]
    assert [t["id"] for t in items] == [task["id"]]

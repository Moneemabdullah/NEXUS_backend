"""Phase 6 user isolation sweep: user B never sees or changes user A's data.

Two users each own tasks (with a dependency), a confirmed exam, a generated plan with blocks,
a reminder, a document import with an item, a daily report and automation runs. Then:

* every Phase 6 REST route (discovered from the app's OpenAPI schema by prefix, so a new route
  fails ``test_every_phase6_route_is_covered`` until it is added to ``CATALOG``) is called as B
  with A's ids: B gets 404 (or only its own data), the response never contains any id of a row
  A owns, and A's rows are byte-for-byte unchanged;
* every write tool is run through ``execute_tool`` with a ``ToolContext`` for B and A's ids:
  B gets a not-found ``ToolError`` and A's rows are unchanged.

Authentication is the dev header (``X-Dev-User-Email``, test environment only): each email is
its own user. Runs on SQLite and, with $TEST_DATABASE_URL, on migrated PostgreSQL.
"""

import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.database.session as session_module
from app.agent.activity import ActivityLogger
from app.agent.executor import execute_tool
from app.agent.tools.base import ToolContext
from app.agent.tools.builtin import build_default_registry
from app.agent.tools.registry import ToolRegistry
from app.api.v1.automation import get_automation_session_factory
from app.api.v1.google_sync import get_clock
from app.database.base import Base
from app.models import (
    DocumentImport,
    DocumentImportItem,
    DocumentImportStatus,
    DocumentKindHint,
    ImportItemStatus,
    ImportItemType,
    PlanBlock,
    PlanBlockKind,
    User,
)
from app.telegram.dependencies import get_telegram_bot
from tests.conftest import make_settings
from tests.fakes import ALICE, BOB, FIXED_NOW, api_client, build_api
from tests.telegram_fakes import FakeBot

Factory = async_sessionmaker[AsyncSession]
CRON = "c" * 40
TODAY = "2026-12-22"  # FIXED_NOW is 12:30 Asia/Dhaka
YESTERDAY = "2026-12-21"  # only A has a report for this date
EXAM_DAY = "2026-12-24"
A_MARK = "ALICE-SECRET"
B_MARK = "bob-own"
PREFIXES = ("tasks", "schedule", "planning", "reminders", "reports", "documents", "automation")


# --- route discovery ---------------------------------------------------------------------------


def discover_routes() -> list[tuple[str, str]]:
    """(METHOD, path template) of every Phase 6 route, from the app's own OpenAPI schema."""
    spec = build_api().openapi()
    found: list[tuple[str, str]] = []
    for path, operations in spec["paths"].items():
        if not any(path.startswith(f"/api/v1/{prefix}") for prefix in PREFIXES):
            continue
        for method in operations:
            if method in ("get", "post", "put", "patch", "delete"):
                found.append((method.upper(), path))
    return sorted(found)


ROUTES = discover_routes()


# --- fixtures: two users with a full set of Phase 6 data ----------------------------------------


@dataclass
class Ids:
    user: uuid.UUID
    task: uuid.UUID
    task2: uuid.UUID
    item: uuid.UUID
    reminder: uuid.UUID
    block: uuid.UUID
    import_id: uuid.UUID
    report: uuid.UUID


@dataclass
class World:
    client: httpx.AsyncClient
    factory: Factory
    a: Ids
    b: Ids


def ok(response: httpx.Response, *status: int) -> Any:
    assert response.status_code in (status or (200,)), response.text
    return response.json()


async def _seed(c: httpx.AsyncClient, factory: Factory, headers: dict[str, str], mark: str) -> Ids:
    ok(await c.put("/api/v1/planning/preferences", headers=headers, json={"revision": 0}))
    task = ok(
        await c.post(
            "/api/v1/tasks",
            headers=headers,
            json={
                "title": f"{mark} thesis chapter",
                "priority": "high",
                "due_at": "2026-12-24T18:00:00+06:00",
                "estimated_minutes": 180,
            },
        ),
        201,
    )
    task2 = ok(
        await c.post(
            "/api/v1/tasks",
            headers=headers,
            json={"title": f"{mark} literature notes", "estimated_minutes": 60},
        ),
        201,
    )
    ok(
        await c.post(
            f"/api/v1/tasks/{task['id']}/dependencies",
            headers=headers,
            json={"depends_on_task_id": task2["id"]},
        ),
        200,
        201,
    )
    created = ok(
        await c.post(
            "/api/v1/schedule/items",
            headers=headers,
            json={
                "kind": "exam",
                "title": f"{mark} final exam",
                "date": EXAM_DAY,
                "start_time": "10:00",
                "end_time": "12:00",
            },
        ),
        201,
    )
    item = created["item"]
    plan = ok(
        await c.post(
            "/api/v1/planning/plans/generate",
            headers=headers,
            json={"start_date": TODAY, "days": 2},
        )
    )
    blocks = [b for day in plan["days"] for b in day["blocks"] if b["kind"] == "task"]
    assert blocks, plan
    reminder = ok(
        await c.post(
            "/api/v1/reminders",
            headers=headers,
            json={"target_type": "task", "target_id": task["id"], "offset_minutes": 60},
        ),
        201,
    )
    report = ok(await c.post(f"/api/v1/reports/daily/{TODAY}/generate", headers=headers))
    if mark == A_MARK:
        ok(await c.post(f"/api/v1/reports/daily/{YESTERDAY}/generate", headers=headers))
    ok(await c.post("/api/v1/automation/jobs/reminder_dispatch/run", headers=headers))
    ok(await c.post("/api/v1/automation/jobs/plan_generation/run", headers=headers))

    async with factory() as s:
        email = headers["X-Dev-User-Email"]
        user = await s.scalar(select(User).where(User.email == email))
        assert user is not None
        doc = DocumentImport(
            user_id=user.id,
            content_sha256=uuid.uuid4().hex * 2,
            mime_type="application/pdf",
            file_name=f"{mark} routine.pdf",
            size_bytes=1234,
            kind_hint=DocumentKindHint.EXAM_ROUTINE,
            status=DocumentImportStatus.NEEDS_CLARIFICATION,
            item_count=1,
            ambiguous_count=1,
            expires_at=FIXED_NOW + timedelta(days=7),
        )
        s.add(doc)
        await s.flush()
        s.add(
            DocumentImportItem(
                import_id=doc.id,
                user_id=user.id,
                position=1,
                item_type=ImportItemType.EXAM,
                title=f"{mark} imported exam",
                course_code="CSE 4101",
                confidence=0.4,
                status=ImportItemStatus.NEEDS_CLARIFICATION,
            )
        )
        await s.commit()
        block = await s.scalar(
            select(PlanBlock).where(
                PlanBlock.user_id == user.id,
                PlanBlock.kind == PlanBlockKind.TASK,
                PlanBlock.task_id == uuid.UUID(task["id"]),
            )
        )
        assert block is not None
        return Ids(
            user=user.id,
            task=uuid.UUID(task["id"]),
            task2=uuid.UUID(task2["id"]),
            item=uuid.UUID(item["id"]),
            reminder=uuid.UUID(reminder["id"]),
            block=block.id,
            import_id=doc.id,
            report=uuid.UUID(report["id"]),
        )


@pytest.fixture
def factory(session_factory: Factory, monkeypatch: pytest.MonkeyPatch) -> Iterator[Factory]:
    monkeypatch.setattr(
        session_module, "get_session_factory", lambda settings=None: session_factory
    )
    yield session_factory


@pytest.fixture
async def world(factory: Factory) -> AsyncIterator[World]:
    application = build_api(cron_secret=CRON, briefing_ai_summary=False)
    application.dependency_overrides[get_clock] = lambda: lambda: FIXED_NOW
    application.dependency_overrides[get_automation_session_factory] = lambda: factory
    application.dependency_overrides[get_telegram_bot] = lambda: FakeBot()
    async with api_client(application) as c:
        a = await _seed(c, factory, ALICE, A_MARK)
        b = await _seed(c, factory, BOB, B_MARK)
        yield World(client=c, factory=factory, a=a, b=b)


# --- what A owns -------------------------------------------------------------------------------


Snapshot = dict[str, list[tuple[Any, ...]]]


async def snapshot(session: AsyncSession, user_id: uuid.UUID) -> Snapshot:
    """Every row A owns, in every table with a ``user_id`` column (plus A's user row)."""
    result: Snapshot = {}
    for table in Base.metadata.sorted_tables:
        if table.name == "users":
            query = select(table).where(table.c.id == user_id)
        elif "user_id" in table.c:
            query = select(table).where(table.c.user_id == user_id)
        else:
            continue
        rows = (await session.execute(query)).all()
        result[table.name] = sorted((tuple(r) for r in rows), key=repr)
    return result


def owned_ids(snap: Snapshot) -> set[str]:
    ids: set[str] = set()
    for table in Base.metadata.sorted_tables:
        if table.name not in snap or "id" not in table.c:
            continue
        index = list(table.c.keys()).index("id")
        ids.update(str(row[index]) for row in snap[table.name])
    return ids


async def a_snapshot(world: World) -> Snapshot:
    async with world.factory() as s:
        return await snapshot(s, world.a.user)


def assert_no_leak(text: str, forbidden: set[str], context: object, *, sent: str = "") -> None:
    """No id of a row A owns, and no A text, unless B itself sent it (an echo, not a leak)."""
    if A_MARK not in sent:
        assert A_MARK not in text, context
    leaked = sorted(i for i in forbidden if i in text)
    assert not leaked, (context, leaked)


# --- the route catalog -------------------------------------------------------------------------

NOT_FOUND = frozenset({404})
OWN = frozenset({200, 201, 204})


@dataclass(frozen=True)
class Case:
    method: str
    url: str
    expect: frozenset[int]
    json: Any = None
    params: dict[str, str] = field(default_factory=dict)
    # For "own" list routes: none of A's ids may appear, and B's own id should.
    b_sees: str | None = None


Builder = Callable[[Ids, Ids], list[Case]]
V1 = "/api/v1"


def _cases(method: str, *build: Callable[[Ids, Ids], Case]) -> Builder:
    return lambda a, b: [f(a, b) for f in build]


CATALOG: dict[tuple[str, str], Builder] = {
    # planning
    ("GET", "/api/v1/planning/preferences"): _cases(
        "GET", lambda a, b: Case("GET", f"{V1}/planning/preferences", OWN)
    ),
    ("PUT", "/api/v1/planning/preferences"): _cases(
        "PUT",
        # B's own revision is 1 after seeding; 409 is fine for a stale one.
        lambda a, b: Case(
            "PUT",
            f"{V1}/planning/preferences",
            OWN | {409},
            json={"revision": 1, "buffer_minutes": 20},
        ),
    ),
    ("POST", "/api/v1/planning/plans/generate"): _cases(
        "POST",
        lambda a, b: Case(
            "POST",
            f"{V1}/planning/plans/generate",
            OWN,
            json={"start_date": TODAY, "days": 2, "force_reshuffle": True},
            b_sees=str(b.task),
        ),
    ),
    ("GET", "/api/v1/planning/plans"): _cases(
        "GET",
        lambda a, b: Case(
            "GET",
            f"{V1}/planning/plans",
            OWN,
            params={"start_date": TODAY, "days": "3"},
            b_sees=str(b.block),
        ),
    ),
    ("GET", "/api/v1/planning/plans/{plan_date}"): _cases(
        "GET",
        lambda a, b: Case("GET", f"{V1}/planning/plans/{TODAY}", OWN, b_sees=str(b.block)),
    ),
    ("POST", "/api/v1/planning/plans/{plan_date}/regenerate"): _cases(
        "POST",
        lambda a, b: Case(
            "POST",
            f"{V1}/planning/plans/{TODAY}/regenerate",
            OWN,
            json={"force_reshuffle": True},
        ),
    ),
    ("PATCH", "/api/v1/planning/blocks/{block_id}"): lambda a, b: [
        Case("PATCH", f"{V1}/planning/blocks/{a.block}", NOT_FOUND, json={"pinned": True}),
        Case("PATCH", f"{V1}/planning/blocks/{a.block}", NOT_FOUND, json={"status": "done"}),
    ],
    ("GET", "/api/v1/planning/blocks/{block_id}/explanation"): _cases(
        "GET",
        lambda a, b: Case("GET", f"{V1}/planning/blocks/{a.block}/explanation", NOT_FOUND),
    ),
    ("GET", "/api/v1/planning/workload"): _cases(
        "GET",
        lambda a, b: Case(
            "GET", f"{V1}/planning/workload", OWN, params={"start_date": TODAY, "days": "3"}
        ),
    ),
    # tasks
    ("POST", "/api/v1/tasks"): lambda a, b: [
        Case("POST", f"{V1}/tasks", OWN, json={"title": "bob new"}),
        # A's thesis title must not be found as a "duplicate" of B's create.
        Case(
            "POST",
            f"{V1}/tasks",
            OWN,
            json={"title": f"{A_MARK} thesis chapter", "due_at": "2026-12-24T18:00:00+06:00"},
        ),
        Case(
            "POST",
            f"{V1}/tasks",
            NOT_FOUND | {422},
            json={"title": "x", "parent_task_id": str(a.task)},
        ),
        Case(
            "POST",
            f"{V1}/tasks",
            NOT_FOUND | {422},
            json={"title": "x", "schedule_item_id": str(a.item)},
        ),
        Case(
            "POST",
            f"{V1}/tasks",
            NOT_FOUND | {422},
            json={"title": "x", "depends_on": [str(a.task)]},
        ),
    ],
    ("GET", "/api/v1/tasks"): _cases(
        "GET", lambda a, b: Case("GET", f"{V1}/tasks", OWN, b_sees=str(b.task))
    ),
    ("GET", "/api/v1/tasks/upcoming"): _cases(
        "GET",
        lambda a, b: Case(
            "GET", f"{V1}/tasks/upcoming", OWN, params={"days": "14"}, b_sees=str(b.task)
        ),
    ),
    ("GET", "/api/v1/tasks/overdue"): _cases(
        "GET", lambda a, b: Case("GET", f"{V1}/tasks/overdue", OWN)
    ),
    ("POST", "/api/v1/tasks/reschedule-unfinished"): _cases(
        "POST",
        lambda a, b: Case(
            "POST",
            f"{V1}/tasks/reschedule-unfinished",
            OWN,
            json={"from_date": TODAY, "to": "tomorrow"},
        ),
    ),
    ("GET", "/api/v1/tasks/{task_id}"): _cases(
        "GET", lambda a, b: Case("GET", f"{V1}/tasks/{a.task}", NOT_FOUND)
    ),
    ("PATCH", "/api/v1/tasks/{task_id}"): lambda a, b: [
        Case("PATCH", f"{V1}/tasks/{a.task}", NOT_FOUND, json={"title": "hijacked"}),
        Case("PATCH", f"{V1}/tasks/{a.task}", NOT_FOUND, json={"status": "cancelled"}),
    ],
    ("POST", "/api/v1/tasks/{task_id}/complete"): _cases(
        "POST", lambda a, b: Case("POST", f"{V1}/tasks/{a.task}/complete", NOT_FOUND)
    ),
    ("POST", "/api/v1/tasks/{task_id}/progress"): _cases(
        "POST",
        lambda a, b: Case(
            "POST",
            f"{V1}/tasks/{a.task}/progress",
            NOT_FOUND,
            json={"progress_percent": 50, "spent_minutes_delta": 30},
        ),
    ),
    ("POST", "/api/v1/tasks/{task_id}/dependencies"): lambda a, b: [
        Case(
            "POST",
            f"{V1}/tasks/{a.task}/dependencies",
            NOT_FOUND,
            json={"depends_on_task_id": str(a.task2)},
        ),
        # B's own task cannot depend on A's task...
        Case(
            "POST",
            f"{V1}/tasks/{b.task2}/dependencies",
            NOT_FOUND,
            json={"depends_on_task_id": str(a.task)},
        ),
        # ...and A's task cannot be made to depend on B's.
        Case(
            "POST",
            f"{V1}/tasks/{a.task2}/dependencies",
            NOT_FOUND,
            json={"depends_on_task_id": str(b.task2)},
        ),
    ],
    ("DELETE", "/api/v1/tasks/{task_id}/dependencies/{depends_on_task_id}"): lambda a, b: [
        Case("DELETE", f"{V1}/tasks/{a.task}/dependencies/{a.task2}", NOT_FOUND),
        Case("DELETE", f"{V1}/tasks/{b.task}/dependencies/{a.task2}", NOT_FOUND),
    ],
    ("POST", "/api/v1/tasks/{task_id}/breakdown"): _cases(
        "POST",
        lambda a, b: Case(
            "POST",
            f"{V1}/tasks/{a.task}/breakdown",
            NOT_FOUND,
            json={"steps": [{"title": "step one"}]},
        ),
    ),
    # reminders
    ("POST", "/api/v1/reminders"): lambda a, b: [
        Case(
            "POST",
            f"{V1}/reminders",
            NOT_FOUND,
            json={"target_type": "task", "target_id": str(a.task), "offset_minutes": 30},
        ),
        Case(
            "POST",
            f"{V1}/reminders",
            NOT_FOUND,
            json={
                "target_type": "schedule_item",
                "target_id": str(a.item),
                "offset_minutes": 30,
            },
        ),
    ],
    ("GET", "/api/v1/reminders"): lambda a, b: [
        Case("GET", f"{V1}/reminders", OWN, b_sees=str(b.reminder)),
        Case("GET", f"{V1}/reminders", OWN, params={"target_id": str(a.task)}),
    ],
    ("GET", "/api/v1/reminders/preferences"): _cases(
        "GET", lambda a, b: Case("GET", f"{V1}/reminders/preferences", OWN)
    ),
    ("PUT", "/api/v1/reminders/preferences/{kind}"): _cases(
        "PUT",
        lambda a, b: Case(
            "PUT", f"{V1}/reminders/preferences/task", OWN, json={"offsets_minutes": [30]}
        ),
    ),
    ("GET", "/api/v1/reminders/{reminder_id}"): _cases(
        "GET", lambda a, b: Case("GET", f"{V1}/reminders/{a.reminder}", NOT_FOUND)
    ),
    ("PATCH", "/api/v1/reminders/{reminder_id}"): _cases(
        "PATCH",
        lambda a, b: Case(
            "PATCH", f"{V1}/reminders/{a.reminder}", NOT_FOUND, json={"offset_minutes": 15}
        ),
    ),
    ("POST", "/api/v1/reminders/{reminder_id}/cancel"): _cases(
        "POST", lambda a, b: Case("POST", f"{V1}/reminders/{a.reminder}/cancel", NOT_FOUND)
    ),
    # automation: the tick is CRON_SECRET-only; a user header gets 401.
    ("GET", "/api/v1/automation/tick"): _cases(
        "GET", lambda a, b: Case("GET", f"{V1}/automation/tick", frozenset({401}))
    ),
    ("POST", "/api/v1/automation/tick"): _cases(
        "POST", lambda a, b: Case("POST", f"{V1}/automation/tick", frozenset({401}))
    ),
    ("GET", "/api/v1/automation/status"): _cases(
        "GET", lambda a, b: Case("GET", f"{V1}/automation/status", OWN)
    ),
    ("GET", "/api/v1/automation/runs"): _cases(
        "GET", lambda a, b: Case("GET", f"{V1}/automation/runs", OWN)
    ),
    ("GET", "/api/v1/automation/failures"): _cases(
        "GET", lambda a, b: Case("GET", f"{V1}/automation/failures", OWN)
    ),
    ("POST", "/api/v1/automation/jobs/{job_type}/run"): lambda a, b: [
        Case("POST", f"{V1}/automation/jobs/{job}/run", OWN)
        for job in ("reminder_dispatch", "plan_generation", "daily_report", "task_maintenance")
    ],
    ("PATCH", "/api/v1/automation/jobs/{job_type}"): _cases(
        "PATCH",
        lambda a, b: Case(
            "PATCH", f"{V1}/automation/jobs/reminder_dispatch", OWN, json={"enabled": False}
        ),
    ),
    # reports
    ("GET", "/api/v1/reports/daily"): _cases(
        "GET", lambda a, b: Case("GET", f"{V1}/reports/daily", OWN, b_sees=str(b.report))
    ),
    ("GET", "/api/v1/reports/daily/{report_date}"): lambda a, b: [
        Case("GET", f"{V1}/reports/daily/{YESTERDAY}", NOT_FOUND),
        Case("GET", f"{V1}/reports/daily/{TODAY}", OWN, b_sees=str(b.report)),
    ],
    ("POST", "/api/v1/reports/daily/{report_date}/generate"): _cases(
        "POST", lambda a, b: Case("POST", f"{V1}/reports/daily/{YESTERDAY}/generate", OWN)
    ),
    # schedule
    ("GET", "/api/v1/schedule/agenda"): _cases(
        "GET",
        lambda a, b: Case(
            "GET",
            f"{V1}/schedule/agenda",
            OWN,
            params={"start": TODAY, "end": "2026-12-26"},
            b_sees=str(b.item),
        ),
    ),
    ("GET", "/api/v1/schedule/items"): lambda a, b: [
        Case("GET", f"{V1}/schedule/items", OWN, b_sees=str(b.item)),
        Case("GET", f"{V1}/schedule/items", OWN, params={"q": A_MARK}),
    ],
    ("POST", "/api/v1/schedule/items"): _cases(
        "POST",
        # Same exam as A's: never reported as a duplicate of A's row.
        lambda a, b: Case(
            "POST",
            f"{V1}/schedule/items",
            OWN,
            json={
                "kind": "exam",
                "title": f"{A_MARK} final exam",
                "date": EXAM_DAY,
                "start_time": "10:00",
                "end_time": "12:00",
            },
        ),
    ),
    ("GET", "/api/v1/schedule/items/{item_id}"): _cases(
        "GET", lambda a, b: Case("GET", f"{V1}/schedule/items/{a.item}", NOT_FOUND)
    ),
    ("PATCH", "/api/v1/schedule/items/{item_id}"): lambda a, b: [
        Case("PATCH", f"{V1}/schedule/items/{a.item}", NOT_FOUND, json={"location": "Room 9"}),
        Case("PATCH", f"{V1}/schedule/items/{a.item}", NOT_FOUND, json={"status": "cancelled"}),
    ],
    ("GET", "/api/v1/schedule/routines"): _cases(
        "GET", lambda a, b: Case("GET", f"{V1}/schedule/routines", OWN)
    ),
    # documents
    ("GET", "/api/v1/documents/imports"): _cases(
        "GET",
        lambda a, b: Case("GET", f"{V1}/documents/imports", OWN, b_sees=str(b.import_id)),
    ),
    ("GET", "/api/v1/documents/imports/{import_id}"): _cases(
        "GET", lambda a, b: Case("GET", f"{V1}/documents/imports/{a.import_id}", NOT_FOUND)
    ),
}


def test_every_phase6_route_is_covered() -> None:
    """A new Phase 6 route must be added to CATALOG (and so to the sweep)."""
    assert len(ROUTES) >= 40, ROUTES
    missing = [route for route in ROUTES if route not in CATALOG]
    assert not missing, f"add these routes to CATALOG: {missing}"
    stale = [route for route in CATALOG if route not in ROUTES]
    assert not stale, f"routes no longer exist: {stale}"


@pytest.mark.parametrize(("method", "path"), ROUTES, ids=[f"{m} {p}" for m, p in ROUTES])
async def test_route_never_exposes_or_changes_other_users_data(
    world: World, method: str, path: str
) -> None:
    builder = CATALOG.get((method, path))
    assert builder is not None, f"{method} {path} is not in CATALOG"
    before = await a_snapshot(world)
    a_ids = owned_ids(before)
    assert str(world.a.task) in a_ids and str(world.a.block) in a_ids

    for case in builder(world.a, world.b):
        response = await world.client.request(
            case.method, case.url, headers=BOB, json=case.json, params=case.params or None
        )
        context = (case.method, case.url, case.json, case.params, response.text[:500])
        assert response.status_code in case.expect, context
        if response.status_code == 404:
            assert response.json()["error"]["code"].endswith("not_found"), context
        # Ids B itself sent may be echoed back in an error; anything else A owns may not.
        sent = f"{case.url} {case.json} {case.params}"
        assert_no_leak(response.text, {i for i in a_ids if i not in sent}, context, sent=sent)
        if case.b_sees is not None:
            assert case.b_sees in response.text, context
        assert await a_snapshot(world) == before, context

    # A still sees all of its own data.
    alice = await world.client.get(f"{V1}/tasks/{world.a.task}", headers=ALICE)
    assert alice.status_code == 200 and A_MARK in alice.text


# --- write tools through the executor ----------------------------------------------------------


@dataclass(frozen=True)
class ToolCase:
    tool: str
    args: Callable[[Ids, Ids], dict[str, Any]]
    approved: bool = False


TOOL_CASES: list[ToolCase] = [
    ToolCase("update_task", lambda a, b: {"task_id": str(a.task), "title": "hijacked"}),
    ToolCase(
        "update_task", lambda a, b: {"task_id": str(a.task), "due_at": None}
    ),  # explicit null clears
    ToolCase(
        "record_task_progress",
        lambda a, b: {"task_id": str(a.task), "progress_percent": 100},
    ),
    ToolCase(
        "add_task_dependency",
        lambda a, b: {"task_id": str(b.task2), "depends_on_task_id": str(a.task)},
    ),
    ToolCase(
        "remove_task_dependency",
        lambda a, b: {"task_id": str(a.task), "depends_on_task_id": str(a.task2)},
    ),
    ToolCase(
        "break_down_task",
        lambda a, b: {"task_id": str(a.task), "steps": [{"title": "step"}]},
    ),
    ToolCase("move_plan_block", lambda a, b: {"block_id": str(a.block), "to": "next_free"}),
    ToolCase("move_plan_block", lambda a, b: {"block_id": str(a.block), "to": "tomorrow"}),
    ToolCase("pin_plan_block", lambda a, b: {"block_id": str(a.block), "pinned": True}),
    ToolCase("explain_plan_block", lambda a, b: {"block_id": str(a.block)}),
    ToolCase("update_reminder", lambda a, b: {"reminder_id": str(a.reminder), "offset_minutes": 5}),
    ToolCase("cancel_reminder", lambda a, b: {"reminder_id": str(a.reminder)}),
    ToolCase(
        "set_reminder",
        lambda a, b: {"target_type": "task", "target_id": str(a.task), "offsets_minutes": [30]},
    ),
    ToolCase("update_schedule_item", lambda a, b: {"item_id": str(a.item), "title": "hijacked"}),
    ToolCase("update_schedule_item", lambda a, b: {"item_id": str(a.item), "status": "cancelled"}),
    ToolCase(
        "change_fixed_commitment",
        lambda a, b: {"item_id": str(a.item), "location": "Elsewhere"},
        approved=True,
    ),
    ToolCase(
        "change_fixed_commitment",
        lambda a, b: {"item_id": str(a.item), "status": "cancelled"},
        approved=True,
    ),
    ToolCase("get_document_import", lambda a, b: {"import_id": str(a.import_id)}),
    ToolCase(
        "update_import_item",
        lambda a, b: {"import_id": str(a.import_id), "position": 1, "confirm": True},
    ),
    ToolCase(
        "update_import_item",
        lambda a, b: {"import_id": str(a.import_id), "position": 1, "skip": True},
    ),
    ToolCase("set_import_date_order", lambda a, b: {"import_id": str(a.import_id), "order": "mdy"}),
    ToolCase(
        "record_checkin",
        lambda a, b: {"date": TODAY, "items": [{"task_id": str(a.task), "outcome": "done"}]},
    ),
    ToolCase(
        "record_checkin",
        lambda a, b: {
            "date": TODAY,
            "items": [{"block_id": str(a.block), "outcome": "partial", "minutes_spent": 30}],
        },
    ),
]


def _registry() -> ToolRegistry:
    return build_default_registry()


def test_tool_cases_cover_required_tools() -> None:
    registry = _registry()
    required = {
        "update_task",
        "record_task_progress",
        "move_plan_block",
        "pin_plan_block",
        "update_reminder",
        "cancel_reminder",
        "update_schedule_item",
        "change_fixed_commitment",
        "get_document_import",
        "update_import_item",
        "record_checkin",
    }
    covered = {case.tool for case in TOOL_CASES}
    assert required <= covered
    for name in covered:
        assert registry.get(name) is not None, name


@pytest.mark.parametrize(
    "case",
    TOOL_CASES,
    ids=[f"{c.tool}-{i}" for i, c in enumerate(TOOL_CASES)],
)
async def test_tool_refuses_other_users_ids(world: World, case: ToolCase) -> None:
    registry = _registry()
    tool = registry.get(case.tool)
    assert tool is not None
    before = await a_snapshot(world)
    a_ids = owned_ids(before)
    raw = case.args(world.a, world.b)
    args = ToolRegistry.validate_arguments(tool, raw)

    async with world.factory() as s:
        ctx = ToolContext(
            session=s,
            user_id=world.b.user,
            settings=make_settings(),
            timezone="Asia/Dhaka",
            now=lambda: FIXED_NOW,
            approval_id=uuid.uuid4() if case.approved else None,
        )
        outcome = await execute_tool(
            tool, args, ctx, ActivityLogger(s, world.b.user), default_timeout=10
        )
        # A's rows are untouched even inside B's open transaction.
        assert await snapshot(s, world.a.user) == before, outcome
        await s.commit()

    assert outcome.status == "failed", outcome
    assert outcome.error is not None
    assert "internal error" not in outcome.error, outcome.error
    assert "not found" in outcome.error.lower(), outcome.error
    sent = str(raw)
    assert_no_leak(str(outcome.error), {i for i in a_ids if i not in sent}, case)
    assert await a_snapshot(world) == before


async def test_cancel_reminders_by_target_ignores_other_users(world: World) -> None:
    """``cancel_reminder`` by target is not an error for a foreign target: it cancels nothing."""
    registry = _registry()
    tool = registry.get("cancel_reminder")
    assert tool is not None
    before = await a_snapshot(world)
    args = ToolRegistry.validate_arguments(tool, {"target_id": str(world.a.task), "all": True})
    async with world.factory() as s:
        ctx = ToolContext(
            session=s,
            user_id=world.b.user,
            settings=make_settings(),
            timezone="Asia/Dhaka",
            now=lambda: FIXED_NOW,
        )
        outcome = await execute_tool(
            tool, args, ctx, ActivityLogger(s, world.b.user), default_timeout=10
        )
        await s.commit()
    assert outcome.status == "succeeded", outcome
    assert outcome.result is not None and outcome.result["cancelled_count"] == 0
    assert await a_snapshot(world) == before

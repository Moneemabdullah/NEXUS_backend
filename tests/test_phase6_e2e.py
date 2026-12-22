"""Phase 6 end to end through the HTTP API, with fakes only (no network, no real Groq).

task -> exam -> plan (blocks avoid the exam) -> reminder -> automation tick -> task done
(pending reminders cancelled) -> daily report. Then a multi-source plan: a Google Calendar
event and a Classroom assignment synced through FakeHttp + SyncCoordinator, an active class
routine, a confirmed exam and manual tasks, planned over three days. Runs on SQLite and, with
$TEST_DATABASE_URL, on migrated PostgreSQL (the dual-backend ``session_factory`` fixture).
"""

import itertools
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.database.session as session_module
from app.api.v1.automation import get_automation_session_factory
from app.api.v1.google_sync import get_clock
from app.integrations.google.calendar import CALENDAR_API
from app.integrations.google.classroom import CLASSROOM_API
from app.integrations.sync import SyncCoordinator
from app.models import (
    CalendarEvent,
    ClassRoutine,
    ClassSlot,
    PlanBlockKind,
    Priority,
    RoutineStatus,
    ScheduleItem,
    ScheduleItemKind,
    ScheduleItemStatus,
    Task,
    TaskKind,
    UserProfile,
)
from app.planning.service import DailyPlanView, PlanningService
from app.tasks.service import TaskService
from app.telegram.dependencies import get_telegram_bot
from tests.fakes import ALICE, FIXED_NOW, api_client, build_api, fixed_now, make_user
from tests.google_fakes import FakeHttp, connect_google, google_settings, use_google
from tests.telegram_fakes import FakeBot

Factory = async_sessionmaker[AsyncSession]
CRON = "c" * 40  # matches [A-Za-z0-9_-]{32,256}
TODAY = "2026-12-22"  # FIXED_NOW is 12:30 Asia/Dhaka
EXAM_DAY = "2026-12-23"


@pytest.fixture
def factory(session_factory: Factory, monkeypatch: pytest.MonkeyPatch) -> Iterator[Factory]:
    monkeypatch.setattr(
        session_module, "get_session_factory", lambda settings=None: session_factory
    )
    yield session_factory


@pytest.fixture
async def client(factory: Factory) -> AsyncIterator[httpx.AsyncClient]:
    async with factory() as s:
        await make_user(s, email="alice@example.com")
    application = build_api(cron_secret=CRON, briefing_ai_summary=False)
    application.dependency_overrides[get_clock] = lambda: lambda: FIXED_NOW
    application.dependency_overrides[get_automation_session_factory] = lambda: factory
    application.dependency_overrides[get_telegram_bot] = lambda: FakeBot()
    async with api_client(application) as c:
        yield c


def ok(response: httpx.Response, status: int = 200) -> Any:
    assert response.status_code == status, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


async def test_phase6_daily_workflow(client: httpx.AsyncClient) -> None:
    # 0. Stored planning preferences make the user eligible for automation.
    prefs = ok(
        await client.put(
            "/api/v1/planning/preferences",
            headers=ALICE,
            json={"revision": 0, "buffer_minutes": 10},
        )
    )
    assert prefs["stored"] is True

    # 1. A task due after the exam.
    task = ok(
        await client.post(
            "/api/v1/tasks",
            headers=ALICE,
            json={
                "title": "Data Mining assignment",
                "kind": "assignment",
                "priority": "high",
                "due_at": "2026-12-24T12:00:00+06:00",
                "estimated_minutes": 240,
            },
        ),
        201,
    )
    assert task["duplicate"] is False and task["status"] != "done"

    # 2. An exam tomorrow, 10:00-12:00 local: a fixed commitment.
    created = ok(
        await client.post(
            "/api/v1/schedule/items",
            headers=ALICE,
            json={
                "kind": "exam",
                "title": "Data Mining exam",
                "course_code": "CSE 4101",
                "date": EXAM_DAY,
                "start_time": "10:00",
                "end_time": "12:00",
            },
        ),
        201,
    )
    exam = created["item"]
    assert exam["fixed_commitment"] is True
    exam_start, exam_end = parse(exam["starts_at"]), parse(exam["ends_at"])

    # 3. A plan for today and tomorrow: blocks never overlap the exam.
    plan = ok(
        await client.post(
            "/api/v1/planning/plans/generate",
            headers=ALICE,
            json={"start_date": TODAY, "days": 2},
        )
    )
    assert plan["changed"] is True
    blocks = [b for day in plan["days"] for b in day["blocks"]]
    task_blocks = [b for b in blocks if b["kind"] == "task" and b["task_id"] == task["id"]]
    assert task_blocks, plan
    for block in blocks:
        start, end = parse(block["starts_at"]), parse(block["ends_at"])
        assert end <= exam_start or start >= exam_end, block
    tomorrow = next(d for d in plan["days"] if d["date"] == EXAM_DAY)
    assert any(c["ref_id"] == exam["id"] for c in tomorrow["commitments"])

    # Same inputs again: deterministic no-op.
    again = ok(
        await client.post(
            "/api/v1/planning/plans/generate",
            headers=ALICE,
            json={"start_date": TODAY, "days": 2},
        )
    )
    assert again["changed"] is False

    # 4. A reminder one hour before the task is due.
    reminder = ok(
        await client.post(
            "/api/v1/reminders",
            headers=ALICE,
            json={"target_type": "task", "target_id": task["id"], "offset_minutes": 60},
        ),
        201,
    )
    assert reminder["status"] == "scheduled"
    assert reminder["delivery"] == "in_app_only"  # Telegram is not linked

    # 5. An automation tick authenticated with CRON_SECRET.
    assert (await client.post("/api/v1/automation/tick")).status_code == 401
    tick = ok(
        await client.post("/api/v1/automation/tick", headers={"Authorization": f"Bearer {CRON}"})
    )
    assert tick["ok"] is True and tick["trigger"] == "pinger"
    assert {
        "tick_id",
        "jobs_claimed",
        "jobs_succeeded",
        "jobs_failed",
        "jobs_skipped",
        "budget_exhausted",
        "runs",
    } <= tick.keys()
    assert tick["jobs_failed"] == 0, tick
    claimed = tick["jobs_claimed"]
    assert claimed > 0
    assert claimed == tick["jobs_succeeded"] + tick["jobs_failed"] + tick["jobs_skipped"]
    # Jobs whose precondition is unmet (Google not connected, no weather location) are
    # counted as skipped but record no run.
    assert len(tick["runs"]) <= claimed
    assert "reminder_dispatch" in {r["job_type"] for r in tick["runs"]}
    for run in tick["runs"]:
        assert {"job_type", "status"} <= run.keys()
    # Nothing was due yet: the reminder is still scheduled.
    still = ok(await client.get(f"/api/v1/reminders/{reminder['id']}", headers=ALICE))
    assert still["status"] == "scheduled"

    # 6. Completing the task cancels its pending reminders.
    done = ok(await client.post(f"/api/v1/tasks/{task['id']}/complete", headers=ALICE))
    assert done["status"] == "done"
    page = ok(
        await client.get("/api/v1/reminders", headers=ALICE, params={"target_id": task["id"]})
    )
    assert page["items"], page
    assert all(r["status"] == "cancelled" for r in page["items"])

    # 7. The daily report.
    assert (await client.get(f"/api/v1/reports/daily/{TODAY}", headers=ALICE)).status_code == 404
    generated = ok(await client.post(f"/api/v1/reports/daily/{TODAY}/generate", headers=ALICE))
    report = ok(await client.get(f"/api/v1/reports/daily/{TODAY}", headers=ALICE))
    assert report["id"] == generated["id"]
    assert report["report_date"] == TODAY
    assert report["status"] == "draft"  # the local day is still running
    assert {"planned", "completed", "incomplete", "upcoming_deadlines"} <= report["content"].keys()


# --- multi-source plan: Calendar + Classroom + class routine + exam + manual tasks ------------

DHAKA = ZoneInfo("Asia/Dhaka")
PLAN_START = date(2026, 12, 22)  # Tuesday; FIXED_NOW is 12:30 local
PLAN_DAYS = 3


def local(day: date, hh: int, mm: int = 0) -> datetime:
    return datetime.combine(day, time(hh, mm), tzinfo=DHAKA).astimezone(UTC)


def as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _google_http() -> FakeHttp:
    http = FakeHttp()
    http.add(
        "GET",
        CALENDAR_API + "/users/me/calendarList",
        json={
            "items": [
                {
                    "id": "primary",
                    "summary": "primary",
                    "timeZone": "Asia/Dhaka",
                    "accessRole": "owner",
                    "primary": True,
                    "selected": True,
                }
            ]
        },
    )
    http.add(
        "GET",
        CALENDAR_API + "/calendars/primary/events",
        json={
            "kind": "calendar#events",
            "nextSyncToken": "sync-1",
            "items": [
                {
                    "id": "ev-advisor",
                    "status": "confirmed",
                    "summary": "Advisor meeting",
                    # Wed 23 Dec 15:00-16:30 local
                    "start": {"dateTime": "2026-12-23T15:00:00+06:00"},
                    "end": {"dateTime": "2026-12-23T16:30:00+06:00"},
                    "updated": "2026-12-20T10:00:00.000Z",
                }
            ],
        },
    )
    http.add(
        "GET",
        CLASSROOM_API + "/courses",
        json={"courses": [{"id": "c1", "name": "CSE 101", "courseState": "ACTIVE"}]},
    )
    base = CLASSROOM_API + "/courses/c1"
    http.add(
        "GET",
        base + "/courseWork",
        json={
            "courseWork": [
                {
                    "id": "w1",
                    "title": "Problem set 4",
                    "state": "PUBLISHED",
                    "workType": "ASSIGNMENT",
                    "alternateLink": "https://classroom.google.com/w/w1",
                    "creationTime": "2026-12-20T00:00:00Z",
                    "updateTime": "2026-12-20T00:00:00Z",
                    # Classroom dues are UTC: 11:00Z == Thu 24 Dec 17:00 local.
                    "dueDate": {"year": 2026, "month": 12, "day": 24},
                    "dueTime": {"hours": 11, "minutes": 0},
                }
            ]
        },
    )
    http.add(
        "GET",
        base + "/courseWork/-/studentSubmissions",
        json={"studentSubmissions": [{"id": "s1", "courseWorkId": "w1", "state": "CREATED"}]},
    )
    http.add("GET", base + "/announcements", json={"announcements": []})
    return http


def _class_occurrences(slots: list[ClassSlot]) -> list[tuple[datetime, datetime]]:
    spans = []
    for offset in range(PLAN_DAYS):
        day = PLAN_START + timedelta(days=offset)
        for slot in slots:
            if slot.weekday == day.weekday():
                start = datetime.combine(day, slot.start_time, tzinfo=DHAKA).astimezone(UTC)
                end = datetime.combine(day, slot.end_time, tzinfo=DHAKA).astimezone(UTC)
                spans.append((start, end))
    return spans


def _block_key(views: list[DailyPlanView]) -> list[tuple[Any, ...]]:
    return [
        (b.id, b.task_id, as_utc(b.starts_at), as_utc(b.ends_at), b.kind, b.status)
        for view in views
        for b in view.blocks
    ]


async def test_multi_source_plan_respects_every_commitment(session_factory: Factory) -> None:
    settings = google_settings()
    async with session_factory() as s:
        user = await make_user(s, email="multi@example.com")
        s.add(
            UserProfile(
                user_id=user.id,
                timezone="Asia/Dhaka",
                workday_start=time(9, 0),
                workday_end=time(21, 0),
            )
        )
        await s.commit()
        await connect_google(
            s,
            user,
            settings,
            services=["calendar", "classroom"],
            expires_at=FIXED_NOW + timedelta(days=30),
        )

        # 1. Google Calendar + Classroom through the fake HTTP layer and SyncCoordinator.
        http = _google_http()
        with use_google(http):
            report = await SyncCoordinator(s, settings, user.id, now=fixed_now).sync(
                ["calendar", "classroom"]
            )
        outcomes = {r.source: r.outcome for r in report.results}
        assert outcomes["google_calendar"] == "succeeded", report
        assert outcomes["google_classroom"] == "succeeded", report
        events = list(
            await s.scalars(select(CalendarEvent).where(CalendarEvent.user_id == user.id))
        )
        assert [e.title for e in events] == ["Advisor meeting"]

        # 2. The Classroom coursework becomes an assignment task.
        tasks_service = TaskService(s, settings, user.id, now=fixed_now)
        created = await tasks_service.ensure_assignment_tasks(commit=True)
        assert len(created) == 1
        assignment = await s.get(Task, created[0])
        assert assignment is not None
        assert assignment.kind == TaskKind.ASSIGNMENT
        assert assignment.due_at is not None
        assert as_utc(assignment.due_at) == local(date(2026, 12, 24), 17)
        assert await tasks_service.ensure_assignment_tasks(commit=True) == []  # idempotent

        # 3. An active class routine: today 14:00, Wed 10:00, Thu 09:00 (local).
        routine = ClassRoutine(
            user_id=user.id, name="Spring", timezone="Asia/Dhaka", status=RoutineStatus.ACTIVE
        )
        s.add(routine)
        await s.flush()
        slots = [
            ClassSlot(
                routine_id=routine.id,
                user_id=user.id,
                weekday=wd,
                start_time=start,
                end_time=end,
                course_code=code,
                dedupe_key=f"slot-{code}",
            )
            for wd, start, end, code in [
                (1, time(14, 0), time(15, 30), "CSE101"),
                (2, time(10, 0), time(11, 30), "CSE205"),
                (3, time(9, 0), time(10, 30), "CSE310"),
            ]
        ]
        s.add_all(slots)

        # 4. A confirmed exam, Thu 13:00-15:00 local.
        exam = ScheduleItem(
            user_id=user.id,
            kind=ScheduleItemKind.EXAM,
            title="Algorithms midterm",
            starts_at=local(date(2026, 12, 24), 13),
            ends_at=local(date(2026, 12, 24), 15),
            timezone="Asia/Dhaka",
            status=ScheduleItemStatus.CONFIRMED,
            dedupe_key="exam-algo",
        )
        s.add(exam)

        # 5. Manual tasks with estimates and dues.
        manual = [
            Task(
                user_id=user.id,
                title="Lab report",
                estimated_minutes=90,
                priority=Priority.HIGH,
                due_at=local(date(2026, 12, 23), 20),
            ),
            Task(
                user_id=user.id,
                title="Essay draft",
                estimated_minutes=180,
                due_at=local(date(2026, 12, 24), 23, 59),
            ),
            Task(
                user_id=user.id,
                title="Capstone prototype",
                estimated_minutes=600,
                priority=Priority.HIGH,
                due_at=local(date(2026, 12, 25), 12),
            ),
            Task(
                user_id=user.id,
                title="Reading",
                estimated_minutes=60,
                priority=Priority.LOW,
                due_at=local(date(2026, 12, 26), 12),
            ),
        ]
        s.add_all(manual)
        await s.commit()
        user_id = user.id
        assignment_id = assignment.id

    # 6. A 3-day plan.
    async with session_factory() as s:
        planner = PlanningService(s, settings, user_id, now=fixed_now)
        outcome = await planner.generate(PLAN_START, PLAN_DAYS, commit=True)
        assert outcome.changed is True
        views = await planner.get_range(PLAN_START, PLAN_DAYS)
        tasks = {t.id: t for t in await s.scalars(select(Task).where(Task.user_id == user_id))}
        event_spans = [
            (as_utc(e.starts_at), as_utc(e.ends_at))
            for e in await s.scalars(select(CalendarEvent).where(CalendarEvent.user_id == user_id))
        ]
        stored_slots = list(await s.scalars(select(ClassSlot).where(ClassSlot.user_id == user_id)))
        exam_row = await s.scalar(select(ScheduleItem).where(ScheduleItem.user_id == user_id))
        assert exam_row is not None and exam_row.ends_at is not None
        exam_span = (as_utc(exam_row.starts_at), as_utc(exam_row.ends_at))

    busy = [*event_spans, *_class_occurrences(stored_slots), exam_span]
    assert len(busy) == 1 + 3 + 1  # one event, three class meetings, one exam
    # The planner saw every commitment.
    seen = {(c.ref_type, c.ref_id) for view in views for c in view.commitments}
    assert ("schedule_item", exam_row.id) in seen
    assert {("class_slot", slot.id) for slot in stored_slots} <= seen
    assert any(ref_type == "calendar_event" for ref_type, _ in seen)

    blocks = [b for view in views for b in view.blocks]
    task_blocks = [b for b in blocks if b.kind == PlanBlockKind.TASK]
    assert task_blocks, views
    for block in blocks:
        start, end = as_utc(block.starts_at), as_utc(block.ends_at)
        assert start < end
        for busy_start, busy_end in busy:
            assert end <= busy_start or start >= busy_end, (block.task_id, start, end)
    for block in task_blocks:
        assert block.task_id is not None
        due = tasks[block.task_id].due_at
        if due is not None:
            assert as_utc(block.ends_at) <= as_utc(due), (tasks[block.task_id].title, block)
    # Blocks never overlap each other.
    ordered = sorted(blocks, key=lambda b: as_utc(b.starts_at))
    for first, second in itertools.pairwise(ordered):
        assert as_utc(first.ends_at) <= as_utc(second.starts_at)

    # The Classroom assignment is planned, entirely before its due time.
    assignment_blocks = [b for b in task_blocks if b.task_id == assignment_id]
    assert assignment_blocks
    assignment_due = tasks[assignment_id].due_at
    assert assignment_due is not None
    assert max(as_utc(b.ends_at) for b in assignment_blocks) <= as_utc(assignment_due)
    # Every manual task due inside the window got time too.
    planned = {b.task_id for b in task_blocks}
    for task in tasks.values():
        if task.title in ("Lab report", "Essay draft"):
            assert task.id in planned, task.title

    # 7. Stable: regenerating with the same inputs changes nothing, in a fresh session too.
    async with session_factory() as s:
        planner = PlanningService(s, settings, user_id, now=fixed_now)
        again = await planner.generate(PLAN_START, PLAN_DAYS, commit=True)
        assert again.changed is False
        assert again.result.inputs_hash == outcome.result.inputs_hash
        assert _block_key(await planner.get_range(PLAN_START, PLAN_DAYS)) == _block_key(views)

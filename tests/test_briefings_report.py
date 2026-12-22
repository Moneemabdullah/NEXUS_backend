"""Daily report: content, idempotent upsert per day, draft -> final, the get_daily_report
tool, and the /reports API (user isolation)."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.tools.checkin import GetDailyReportArgs, get_daily_report
from app.briefings.render import recommendation_text, render_report
from app.briefings.report import generate_report
from app.models import (
    ChangeImportance,
    ChangeKind,
    ChangeSource,
    DailyReport,
    DailyReportStatus,
    ExternalChange,
    PlanBlockStatus,
    Schedule,
    Task,
    TaskCategory,
    TaskStatus,
)
from app.utils.time import ensure_aware
from tests.fakes import ALICE, BOB, api_client, build_api
from tests.test_briefings_support import (
    DAY,
    EVENING,
    local,
    make_owner,
    make_plan,
    make_task,
    settings,
    tool_ctx,
)

CFG = settings()


async def _day(session: AsyncSession) -> tuple[uuid.UUID, list[Task]]:
    user_id = await make_owner(session)
    essay = await make_task(session, user_id, "Essay", due_at=local(DAY + timedelta(days=3), 12))
    essay.category = TaskCategory.STUDY
    reading = await make_task(session, user_id, "Reading", estimated_minutes=None)
    gym = await make_task(session, user_id, "Gym")
    gym.category = TaskCategory.HEALTH
    gym.reschedule_count = 3
    _plan, blocks = await make_plan(
        session, user_id, DAY, [(essay, 10, 11, 60), (reading, 14, 15, 60), (gym, 18, 19, 60)]
    )
    blocks[0].status = PlanBlockStatus.DONE
    blocks[0].actual_minutes = 50
    essay.status = TaskStatus.DONE
    essay.completed_at = local(DAY, 11)
    blocks[1].status = PlanBlockStatus.PARTIAL
    blocks[1].actual_minutes = 20
    session.add(
        ExternalChange(
            user_id=user_id,
            source=ChangeSource.GOOGLE_CALENDAR,
            entity_type="event",
            entity_key="e1",
            change_kind=ChangeKind.CANCELLED,
            fingerprint="f",
            importance=ChangeImportance.HIGH,
            observed_at=local(DAY, 9),
        )
    )
    session.add(Schedule(user_id=user_id, plan_date=DAY + timedelta(days=1), overload_minutes=30))
    await session.commit()
    return user_id, [essay, reading, gym]


async def test_report_content(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as session:
        user_id, _tasks = await _day(session)
        report = await generate_report(session, CFG, user_id, DAY, now=EVENING)
    content = report.content
    assert [i["title"] for i in content["planned"]] == ["Essay", "Reading", "Gym"]
    assert [i["minutes"] for i in content["completed"]] == [50]
    assert [i["minutes"] for i in content["partial"]] == [20]
    assert [i["title"] for i in content["incomplete"]] == ["Gym"]  # 18-19 passed, not done
    assert content["minutes_by_category"] == {"study": 50, "uncategorized": 20}
    assert len(content["changes"]) == 1 and content["changes"][0]["kind"] == "cancelled"
    assert "overloaded_tomorrow" in content["recommendations"]
    assert "moved_3_times" in content["recommendations"]
    assert "no_estimates_1" in content["recommendations"]
    assert report.status is DailyReportStatus.DRAFT
    assert (report.planned_minutes, report.completed_minutes) == (180, 70)
    text = render_report(report)
    assert "Planned: 3 item(s), 180 min" in text and "Tomorrow is overloaded" in text
    assert recommendation_text("carried_over_2") == "2 task(s) were carried over."
    assert recommendation_text("bogus") is None


async def test_report_is_idempotent_per_day(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        user_id, tasks = await _day(session)
        first = await generate_report(session, CFG, user_id, DAY, now=EVENING)
        first_id, first_generated = first.id, first.generated_at
        again = await generate_report(session, CFG, user_id, DAY, now=EVENING)
        assert (again.id, again.revision) == (first_id, 1)
        assert ensure_aware(again.generated_at) == ensure_aware(first_generated)
        # A change bumps the revision; after midnight the report becomes final.
        tasks[2].status = TaskStatus.DONE
        tasks[2].completed_at = local(DAY, 19)
        await session.commit()
        after_midnight = local(DAY + timedelta(days=1), 0, 30)
        final = await generate_report(session, CFG, user_id, DAY, now=after_midnight)
        assert (final.id, final.revision, final.status) == (first_id, 2, DailyReportStatus.FINAL)
        assert await session.scalar(select(func.count()).select_from(DailyReport)) == 1


async def test_get_daily_report_tool_is_read_only(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        user_id, _ = await _day(session)
        result = await get_daily_report(
            tool_ctx(session, user_id, EVENING, CFG),
            GetDailyReportArgs(date=DAY),
        )
        assert result["counts"]["planned"] == 3 and result["stored"] is None
        assert await session.scalar(select(func.count()).select_from(DailyReport)) == 0


async def test_reports_api(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.v1.google_sync import get_clock
    from app.database import session as session_module
    from tests.fakes import sqlite_engine

    engine = await sqlite_engine()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(session_module, "get_session_factory", lambda settings=None: factory)
    application = build_api()
    application.dependency_overrides[get_clock] = lambda: lambda: EVENING
    async with api_client(application) as client:
        missing = await client.get(f"/api/v1/reports/daily/{DAY}", headers=ALICE)
        assert missing.status_code == 404
        created = await client.post(f"/api/v1/reports/daily/{DAY}/generate", headers=ALICE)
        assert created.status_code == 200, created.text
        assert created.headers["cache-control"] == "no-store"
        body = created.json()
        assert body["report_date"] == DAY.isoformat() and body["revision"] == 1
        assert body["content"]["planned"] == []
        again = await client.post(f"/api/v1/reports/daily/{DAY}/generate", headers=ALICE)
        assert again.json()["id"] == body["id"] and again.json()["revision"] == 1
        fetched = await client.get(f"/api/v1/reports/daily/{DAY}", headers=ALICE)
        assert fetched.status_code == 200 and fetched.json()["id"] == body["id"]
        listing = await client.get("/api/v1/reports/daily", headers=ALICE)
        assert listing.json()["total"] == 1
        # Bob sees none of Alice's reports.
        assert (await client.get(f"/api/v1/reports/daily/{DAY}", headers=BOB)).status_code == 404
        assert (await client.get("/api/v1/reports/daily", headers=BOB)).json()["total"] == 0

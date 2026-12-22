"""Automation runner, repository and housekeeping on SQLite and (when configured) PostgreSQL.

Handlers are fakes injected through ``runner.load_handler``; nothing calls Telegram, Google
or Groq. Times: T0 = 2026-12-23 02:00 UTC = 08:00 Asia/Dhaka (the default timezone).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.automation.runner as runner_module
from app.automation import housekeeping
from app.automation.registry import JOB_SPECS, JobSpec
from app.automation.repository import AutomationRepository
from app.automation.runner import (
    JobRunningError,
    run_due_job_inline,
    run_job_now,
    run_tick,
)
from app.domain.contracts import JobContext, JobHandler, JobResult
from app.models import (
    AutomationJob,
    AutomationRun,
    AutomationTick,
    DocumentImport,
    Integration,
    PlanningPreferences,
    Schedule,
    TelegramAccount,
)
from app.models.enums import (
    AutomationJobType,
    AutomationRunStatus,
    AutomationTrigger,
    DocumentImportStatus,
    IntegrationProvider,
    IntegrationStatus,
)
from tests.conftest import make_settings
from tests.fakes import make_user
from tests.telegram_fakes import OWNER_TG_ID, FakeBot

Factory = async_sessionmaker[AsyncSession]
J = AutomationJobType
T0 = datetime(2026, 12, 23, 2, 0, tzinfo=UTC)  # 08:00 Dhaka


def aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


class Clock:
    def __init__(self, start: datetime = T0) -> None:
        self.value = start

    def __call__(self) -> datetime:
        return self.value

    def advance(self, **kwargs: float) -> None:
        self.value += timedelta(**kwargs)


def ok(status: str = "succeeded", **kwargs: Any) -> JobHandler:
    async def handler(ctx: JobContext) -> JobResult:
        return JobResult(status, **kwargs)  # type: ignore[arg-type]

    return handler


class Recorder:
    """Fake handlers by job type; records the contexts they were called with."""

    def __init__(self, default: JobHandler | None = None) -> None:
        self.handlers: dict[AutomationJobType, JobHandler] = {}
        self.calls: list[tuple[AutomationJobType, JobContext]] = []
        self.default = default or ok()

    def set(self, job_type: AutomationJobType, handler: JobHandler) -> None:
        self.handlers[job_type] = handler

    def load(self, spec: JobSpec) -> JobHandler:
        inner = self.handlers.get(spec.job_type, self.default)

        async def wrapped(ctx: JobContext) -> JobResult:
            self.calls.append((spec.job_type, ctx))
            return await inner(ctx)

        return wrapped

    def called(self, job_type: AutomationJobType) -> list[JobContext]:
        return [ctx for t, ctx in self.calls if t == job_type]


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    rec = Recorder()
    monkeypatch.setattr(runner_module, "load_handler", rec.load)
    return rec


def settings(**overrides: Any) -> Any:
    values: dict[str, Any] = {"cron_secret": "c" * 40}
    values.update(overrides)
    return make_settings(**values)


async def linked_user(factory: Factory) -> uuid.UUID:
    async with factory() as s:
        user = await make_user(s)
        s.add(
            TelegramAccount(
                user_id=user.id,
                telegram_user_id=OWNER_TG_ID,
                telegram_chat_id=OWNER_TG_ID,
                linked_at=T0,
            )
        )
        await s.commit()
        return user.id


async def tick(
    factory: Factory, clock: Clock, *, cfg: Any = None, bot: FakeBot | None = None, **kw: Any
) -> runner_module.TickReport:
    return await run_tick(
        factory,
        cfg or settings(),
        bot or FakeBot(),
        trigger=kw.pop("trigger", AutomationTrigger.PINGER),
        external_execution_id=kw.pop("external_execution_id", None),
        now=clock,
        **kw,
    )


async def job(factory: Factory, user_id: uuid.UUID, job_type: AutomationJobType) -> AutomationJob:
    async with factory() as s:
        row = await s.scalar(
            select(AutomationJob).where(
                AutomationJob.user_id == user_id, AutomationJob.job_type == job_type
            )
        )
        assert row is not None
        return row


async def runs(factory: Factory, job_type: AutomationJobType | None = None) -> list[AutomationRun]:
    async with factory() as s:
        q = select(AutomationRun).order_by(AutomationRun.started_at, AutomationRun.created_at)
        if job_type is not None:
            q = q.where(AutomationRun.job_type == job_type)
        return list((await s.scalars(q)).all())


async def set_job(
    factory: Factory, user_id: uuid.UUID, job_type: AutomationJobType, **values: Any
) -> None:
    async with factory() as s:
        await s.execute(
            update(AutomationJob)
            .where(AutomationJob.user_id == user_id, AutomationJob.job_type == job_type)
            .values(**values)
        )
        await s.commit()


async def ensure(factory: Factory, user_id: uuid.UUID, clock: Clock, cfg: Any = None) -> None:
    async with factory() as s:
        await AutomationRepository(s, cfg or settings(), now=clock).ensure_jobs(user_id)


# --- ensure_jobs ---------------------------------------------------------------------------


async def test_ensure_jobs_creates_every_job_once(session_factory: Factory) -> None:
    user_id = await linked_user(session_factory)
    clock = Clock()
    await ensure(session_factory, user_id, clock)
    await ensure(session_factory, user_id, clock)  # idempotent
    async with session_factory() as s:
        rows = list((await s.scalars(select(AutomationJob))).all())
    assert {r.job_type for r in rows} == set(JOB_SPECS)
    assert len(rows) == len(JOB_SPECS)
    by_type = {r.job_type: r for r in rows}
    # Interval jobs are due at once; daily jobs at their next local occurrence.
    assert aware(by_type[J.REMINDER_DISPATCH].next_run_at) == T0
    # 07:30 Dhaka already passed at 08:00 -> tomorrow 07:30 Dhaka = 01:30 UTC.
    assert aware(by_type[J.MORNING_BRIEFING].next_run_at) == datetime(
        2026, 12, 24, 1, 30, tzinfo=UTC
    )
    assert aware(by_type[J.EVENING_CHECKIN].next_run_at) == datetime(
        2026, 12, 23, 15, 0, tzinfo=UTC
    )
    assert by_type[J.HOUSEKEEPING].priority == 90


async def test_eligible_users(session_factory: Factory) -> None:
    linked = await linked_user(session_factory)
    async with session_factory() as s:
        lonely = await make_user(s)
        with_prefs = await make_user(s)
        s.add(PlanningPreferences(user_id=with_prefs.id))
        inactive = await make_user(s)
        inactive.is_active = False
        s.add(PlanningPreferences(user_id=inactive.id))
        await s.commit()
        users = await AutomationRepository(s, settings()).eligible_users()
    assert set(users) == {linked, with_prefs.id}
    assert lonely.id not in users


async def test_prefs_revision_recomputes_daily_jobs_and_enabled(session_factory: Factory) -> None:
    user_id = await linked_user(session_factory)
    clock = Clock()
    await ensure(session_factory, user_id, clock)
    async with session_factory() as s:
        s.add(
            PlanningPreferences(
                user_id=user_id,
                morning_briefing_time=time(9, 0),
                evening_checkin_enabled=False,
            )
        )
        await s.commit()
    await ensure(session_factory, user_id, clock)
    morning = await job(session_factory, user_id, J.MORNING_BRIEFING)
    # 09:00 Dhaka today (03:00 UTC) is still ahead of 08:00.
    assert aware(morning.next_run_at) == datetime(2026, 12, 23, 3, 0, tzinfo=UTC)
    assert morning.prefs_revision == 1
    checkin = await job(session_factory, user_id, J.EVENING_CHECKIN)
    assert checkin.enabled is False
    # A manual override survives until the preferences change again.
    async with session_factory() as s:
        await AutomationRepository(s, settings()).set_enabled(user_id, J.EVENING_CHECKIN, True)
    await ensure(session_factory, user_id, clock)
    assert (await job(session_factory, user_id, J.EVENING_CHECKIN)).enabled is True


# --- tick: claiming, results, scheduling ------------------------------------------------------


async def test_tick_runs_due_jobs_in_priority_order(
    session_factory: Factory, recorder: Recorder
) -> None:
    user_id = await linked_user(session_factory)
    clock = Clock()
    await ensure(session_factory, user_id, clock)
    await set_job(session_factory, user_id, J.DAILY_REPORT, next_run_at=T0 - timedelta(minutes=1))
    await set_job(session_factory, user_id, J.TASK_MAINTENANCE, next_run_at=T0 - timedelta(hours=1))
    report = await tick(session_factory, clock)
    assert report.status == "finished"
    order = [t for t, _ in recorder.calls]
    # monitor (50) < daily_report (70) < task_maintenance (80); reminder_dispatch (10) first.
    assert order == [J.REMINDER_DISPATCH, J.MONITOR, J.DAILY_REPORT, J.TASK_MAINTENANCE]
    # google_sync / weather_refresh preconditions fail: claimed but not run, no history row.
    assert report.jobs_claimed == 6
    assert report.jobs_succeeded == 4
    assert {r.job_type for r in await runs(session_factory)} == set(order)
    for job_type in order:
        row = await job(session_factory, user_id, job_type)
        assert row.lease_owner is None and row.lease_expires_at is None  # lease released
        assert row.last_status is AutomationRunStatus.SUCCEEDED
    sync = await job(session_factory, user_id, J.GOOGLE_SYNC)
    assert sync.last_error == "precondition:google_connected"
    assert aware(sync.next_run_at) == T0 + timedelta(minutes=30)
    async with session_factory() as s:
        ticks = list((await s.scalars(select(AutomationTick))).all())
    assert len(ticks) == 1 and ticks[0].status == "finished" and ticks[0].jobs_claimed == 6


async def test_handler_context(session_factory: Factory, recorder: Recorder) -> None:
    user_id = await linked_user(session_factory)
    clock = Clock()
    await tick(session_factory, clock)
    ctx = recorder.called(J.REMINDER_DISPATCH)[0]
    assert ctx.user_id == user_id
    assert ctx.trigger is AutomationTrigger.PINGER
    assert ctx.run_key is None and ctx.force is False
    assert 0 < ctx.remaining() <= JOB_SPECS[J.REMINDER_DISPATCH].max_seconds


async def test_google_sync_runs_when_connected(
    session_factory: Factory, recorder: Recorder
) -> None:
    user_id = await linked_user(session_factory)
    async with session_factory() as s:
        s.add(
            Integration(
                user_id=user_id,
                provider=IntegrationProvider.GOOGLE,
                status=IntegrationStatus.CONNECTED,
            )
        )
        await s.commit()
    await tick(session_factory, Clock())
    assert len(recorder.called(J.GOOGLE_SYNC)) == 1


async def test_min_budget_skip(session_factory: Factory) -> None:
    user_id = await linked_user(session_factory)
    clock = Clock()
    await ensure(session_factory, user_id, clock)
    await set_job(
        session_factory, user_id, J.REMINDER_DISPATCH, next_run_at=T0 + timedelta(hours=1)
    )
    async with session_factory() as s:
        repo = AutomationRepository(s, settings(), now=clock)
        # 9 s left: monitor (8) fits, google_sync (20) does not even though it ranks higher.
        claimed = await repo.claim_next(T0, uuid.uuid4(), 9.0)
        assert claimed is not None and claimed.job_type is J.MONITOR
        # 4 s left: nothing fits (smallest minimum is 5 s).
        assert await repo.claim_next(T0, uuid.uuid4(), 4.0) is None


async def test_claim_respects_live_lease_and_exclude(session_factory: Factory) -> None:
    user_id = await linked_user(session_factory)
    clock = Clock()
    await ensure(session_factory, user_id, clock)
    async with session_factory() as s:
        repo = AutomationRepository(s, settings(), now=clock)
        first = await repo.claim_next(T0, uuid.uuid4(), 25.0)
        assert first is not None and first.job_type is J.REMINDER_DISPATCH
        assert aware(first.lease_expires_at) == T0 + timedelta(seconds=20 + 30 + 30)
        second = await repo.claim_next(T0, uuid.uuid4(), 25.0)
        assert second is not None and second.job_type is J.GOOGLE_SYNC  # first is leased
        third = await repo.claim_next(T0, uuid.uuid4(), 25.0, exclude=[])
        assert third is not None and third.job_type is J.MONITOR


async def test_failure_backoff_and_reset(session_factory: Factory, recorder: Recorder) -> None:
    user_id = await linked_user(session_factory)
    clock = Clock()

    async def boom(ctx: JobContext) -> JobResult:
        raise RuntimeError("secret detail that must not be stored")

    recorder.set(J.REMINDER_DISPATCH, boom)
    await tick(session_factory, clock)
    row = await job(session_factory, user_id, J.REMINDER_DISPATCH)
    assert row.consecutive_failures == 1
    assert aware(row.next_run_at) == T0 + timedelta(seconds=60)
    run = (await runs(session_factory, J.REMINDER_DISPATCH))[0]
    assert run.status is AutomationRunStatus.FAILED
    assert run.error_code == "exception" and run.error_summary == "RuntimeError"
    assert "secret" not in (row.last_error or "")

    clock.advance(seconds=61)
    await tick(session_factory, clock)
    row = await job(session_factory, user_id, J.REMINDER_DISPATCH)
    assert row.consecutive_failures == 2
    assert aware(row.next_run_at) == clock() + timedelta(seconds=120)
    assert (await runs(session_factory, J.REMINDER_DISPATCH))[-1].attempt == 2

    recorder.set(J.REMINDER_DISPATCH, ok(items=3))
    clock.advance(seconds=121)
    await tick(session_factory, clock)
    row = await job(session_factory, user_id, J.REMINDER_DISPATCH)
    assert row.consecutive_failures == 0
    assert row.last_error is None and aware(row.last_success_at) == clock()
    assert aware(row.next_run_at) == clock() + timedelta(minutes=1)


async def test_backoff_is_capped_and_retry_after_wins(
    session_factory: Factory, recorder: Recorder
) -> None:
    user_id = await linked_user(session_factory)
    clock = Clock()
    cfg = settings(automation_retry_max_seconds=100)
    await ensure(session_factory, user_id, clock, cfg)
    await set_job(session_factory, user_id, J.REMINDER_DISPATCH, consecutive_failures=9)
    recorder.set(J.REMINDER_DISPATCH, ok("failed", error_code="x"))
    recorder.set(J.MONITOR, ok("failed", error_code="rate_limited", retry_after_seconds=42))
    await tick(session_factory, clock, cfg=cfg)
    assert aware(
        (await job(session_factory, user_id, J.REMINDER_DISPATCH)).next_run_at
    ) == T0 + timedelta(seconds=100)
    assert aware((await job(session_factory, user_id, J.MONITOR)).next_run_at) == T0 + timedelta(
        seconds=42
    )


async def test_timeout_is_recorded(
    session_factory: Factory, recorder: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_id = await linked_user(session_factory)
    fast = {**JOB_SPECS}
    from dataclasses import replace

    fast[J.REMINDER_DISPATCH] = replace(JOB_SPECS[J.REMINDER_DISPATCH], max_seconds=0.05)
    monkeypatch.setattr(runner_module, "JOB_SPECS", fast)

    async def slow(ctx: JobContext) -> JobResult:
        await asyncio.sleep(5)
        return JobResult("succeeded")  # pragma: no cover

    recorder.set(J.REMINDER_DISPATCH, slow)
    report = await tick(session_factory, Clock())
    assert report.jobs_failed == 1
    run = (await runs(session_factory, J.REMINDER_DISPATCH))[0]
    assert run.status is AutomationRunStatus.TIMED_OUT and run.error_code == "timeout"
    assert (await job(session_factory, user_id, J.REMINDER_DISPATCH)).consecutive_failures == 1


async def test_stub_handlers_are_skipped_not_failures(session_factory: Factory) -> None:
    """The real (stub or finished) handlers of other workstreams run through the registry."""
    user_id = await linked_user(session_factory)
    clock = Clock()
    await ensure(session_factory, user_id, clock)
    # Only the stub-safe interval jobs are due; handlers run for real (no fake).
    report = await tick(session_factory, clock)
    assert report.jobs_failed == 0 or all(
        r.error_code != "handler_unavailable" for r in report.runs
    )
    for row in await runs(session_factory):
        assert row.error_code != "handler_unavailable"
    assert (await job(session_factory, user_id, J.REMINDER_DISPATCH)).lease_owner is None


async def test_unavailable_handler_fails_cleanly(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    await linked_user(session_factory)
    from dataclasses import replace

    broken = {**JOB_SPECS}
    broken[J.REMINDER_DISPATCH] = replace(JOB_SPECS[J.REMINDER_DISPATCH], handler="app.nope:run")
    monkeypatch.setattr(runner_module, "JOB_SPECS", broken)
    report = await tick(session_factory, Clock())
    assert any(r.error_code == "handler_unavailable" for r in report.runs)


async def test_invalid_handler_result_is_a_failure(
    session_factory: Factory, recorder: Recorder
) -> None:
    await linked_user(session_factory)

    async def bad(ctx: JobContext) -> Any:
        return {"status": "succeeded"}

    recorder.set(J.REMINDER_DISPATCH, bad)
    await tick(session_factory, Clock())
    run = (await runs(session_factory, J.REMINDER_DISPATCH))[0]
    assert run.status is AutomationRunStatus.FAILED and run.error_code == "invalid_result"


async def test_details_are_sanitized(session_factory: Factory, recorder: Recorder) -> None:
    await linked_user(session_factory)
    recorder.set(
        J.REMINDER_DISPATCH,
        ok("partial", items=2, details={"sent": 2, "flag": True, "big": "x" * 500}),
    )
    await tick(session_factory, Clock())
    run = (await runs(session_factory, J.REMINDER_DISPATCH))[0]
    assert run.status is AutomationRunStatus.PARTIAL and run.items == 2
    assert run.details["sent"] == 2 and run.details["flag"] is True
    assert len(run.details["big"]) == 120


async def test_budget_exhausted(session_factory: Factory, recorder: Recorder) -> None:
    await linked_user(session_factory)
    ticks = iter([0.0, 0.0, 0.0] + [100.0] * 50)
    report = await tick(session_factory, Clock(), monotonic=lambda: next(ticks))
    assert report.jobs_claimed == 1
    assert report.budget_exhausted is True


async def test_disabled_tick_does_nothing(session_factory: Factory, recorder: Recorder) -> None:
    await linked_user(session_factory)
    report = await tick(session_factory, Clock(), cfg=settings(automation_enabled=False))
    assert report.status == "disabled" and recorder.calls == []


async def test_duplicate_execution_id_and_throttle(
    session_factory: Factory, recorder: Recorder
) -> None:
    await linked_user(session_factory)
    clock = Clock()
    first = await tick(
        session_factory,
        clock,
        trigger=AutomationTrigger.VERCEL_SCHEDULE,
        external_execution_id="exec-1",
    )
    assert first.status == "finished"
    dup = await tick(
        session_factory,
        clock,
        trigger=AutomationTrigger.VERCEL_SCHEDULE,
        external_execution_id="exec-1",
    )
    assert dup.status == "duplicate" and dup.jobs_claimed == 0
    cfg = settings(automation_max_ticks_per_minute=2)
    second = await tick(session_factory, clock, cfg=cfg)
    assert second.status == "finished"
    third = await tick(session_factory, clock, cfg=cfg)
    assert third.status == "throttled"
    clock.advance(seconds=61)
    assert (await tick(session_factory, clock, cfg=cfg)).status == "finished"


# --- daily jobs: catch-up and missed -----------------------------------------------------------


async def test_daily_catch_up_runs_once(session_factory: Factory, recorder: Recorder) -> None:
    user_id = await linked_user(session_factory)
    clock = Clock()
    await ensure(session_factory, user_id, clock)
    # Morning briefing was due 07:30 Dhaka today (01:30 UTC); the tick arrives at 08:00.
    occurrence = datetime(2026, 12, 23, 1, 30, tzinfo=UTC)
    await set_job(session_factory, user_id, J.MORNING_BRIEFING, next_run_at=occurrence)
    await tick(session_factory, clock)
    calls = recorder.called(J.MORNING_BRIEFING)
    assert len(calls) == 1
    assert calls[0].run_key == "2026-12-23" and calls[0].scheduled_for == occurrence
    row = await job(session_factory, user_id, J.MORNING_BRIEFING)
    assert row.last_completed_key == "2026-12-23"
    assert aware(row.next_run_at) == occurrence + timedelta(days=1)
    clock.advance(minutes=20)
    await tick(session_factory, clock)
    assert len(recorder.called(J.MORNING_BRIEFING)) == 1


async def test_daily_never_runs_two_occurrences(
    session_factory: Factory, recorder: Recorder
) -> None:
    user_id = await linked_user(session_factory)
    clock = Clock()
    await ensure(session_factory, user_id, clock)
    # Three days without ticks: only today's occurrence (05:00 Dhaka) runs.
    await set_job(session_factory, user_id, J.PLAN_GENERATION, next_run_at=T0 - timedelta(days=3))
    await tick(session_factory, clock)
    calls = recorder.called(J.PLAN_GENERATION)
    assert [c.run_key for c in calls] == ["2026-12-23"]


async def test_daily_missed_beyond_lateness(session_factory: Factory, recorder: Recorder) -> None:
    user_id = await linked_user(session_factory)
    clock = Clock(datetime(2026, 12, 23, 5, 0, tzinfo=UTC))  # 11:00 Dhaka, 210 min late
    await ensure(session_factory, user_id, clock)
    await set_job(
        session_factory,
        user_id,
        J.MORNING_BRIEFING,
        next_run_at=datetime(2026, 12, 23, 1, 30, tzinfo=UTC),
    )
    report = await tick(session_factory, clock)
    assert recorder.called(J.MORNING_BRIEFING) == []
    missed = await runs(session_factory, J.MORNING_BRIEFING)
    assert len(missed) == 1
    assert missed[0].status is AutomationRunStatus.SKIPPED and missed[0].error_code == "missed"
    assert missed[0].run_key == "2026-12-23"
    assert any(r.job_type is J.MORNING_BRIEFING and r.error_code == "missed" for r in report.runs)
    row = await job(session_factory, user_id, J.MORNING_BRIEFING)
    assert aware(row.next_run_at) == datetime(2026, 12, 24, 1, 30, tzinfo=UTC)
    assert row.lease_owner is None


async def test_checkin_hard_stop_after_two_am(session_factory: Factory, recorder: Recorder) -> None:
    user_id = await linked_user(session_factory)
    async with session_factory() as s:
        s.add(PlanningPreferences(user_id=user_id, evening_checkin_time=time(23, 30)))
        await s.commit()
    # 02:10 Dhaka on the 24th: 160 min late (within 180) but past the 02:00 hard stop.
    clock = Clock(datetime(2026, 12, 23, 20, 10, tzinfo=UTC))
    await ensure(session_factory, user_id, clock)
    await set_job(
        session_factory,
        user_id,
        J.EVENING_CHECKIN,
        next_run_at=datetime(2026, 12, 23, 17, 30, tzinfo=UTC),
    )
    await tick(session_factory, clock)
    assert recorder.called(J.EVENING_CHECKIN) == []
    assert (await runs(session_factory, J.EVENING_CHECKIN))[0].error_code == "missed"


async def test_daily_retry_within_lateness_then_missed(
    session_factory: Factory, recorder: Recorder
) -> None:
    user_id = await linked_user(session_factory)
    clock = Clock(datetime(2026, 12, 23, 1, 31, tzinfo=UTC))  # 07:31 Dhaka
    cfg = settings(automation_retry_base_seconds=3600, automation_retry_max_seconds=3 * 3600)
    await ensure(session_factory, user_id, clock, cfg)
    await set_job(
        session_factory,
        user_id,
        J.MORNING_BRIEFING,
        next_run_at=datetime(2026, 12, 23, 1, 30, tzinfo=UTC),
    )
    recorder.set(J.MORNING_BRIEFING, ok("failed", error_code="boom"))
    await tick(session_factory, clock, cfg=cfg)  # fail #1 -> retry in 1 h
    clock.advance(hours=1)
    await tick(session_factory, clock, cfg=cfg)  # fail #2 (61 min late) -> retry in 2 h
    clock.advance(hours=2)
    await tick(session_factory, clock, cfg=cfg)  # 181 min late -> missed
    statuses = [(r.status, r.error_code) for r in await runs(session_factory, J.MORNING_BRIEFING)]
    assert statuses == [
        (AutomationRunStatus.FAILED, "boom"),
        (AutomationRunStatus.FAILED, "boom"),
        (AutomationRunStatus.SKIPPED, "missed"),
    ]
    assert len(recorder.called(J.MORNING_BRIEFING)) == 2


async def test_interval_jobs_do_not_backfill(session_factory: Factory, recorder: Recorder) -> None:
    user_id = await linked_user(session_factory)
    clock = Clock()
    await ensure(session_factory, user_id, clock)
    await set_job(session_factory, user_id, J.MONITOR, next_run_at=T0 - timedelta(hours=10))
    await tick(session_factory, clock)
    assert len(recorder.called(J.MONITOR)) == 1
    assert aware((await job(session_factory, user_id, J.MONITOR)).next_run_at) == T0 + timedelta(
        hours=1
    )


async def test_dirty_plan_pulls_plan_generation_forward_once(
    session_factory: Factory, recorder: Recorder
) -> None:
    user_id = await linked_user(session_factory)
    clock = Clock()
    await ensure(session_factory, user_id, clock)
    # Today's 05:00 occurrence is already done.
    await set_job(
        session_factory,
        user_id,
        J.PLAN_GENERATION,
        last_completed_key="2026-12-23",
        last_finished_at=T0 - timedelta(hours=3),
        next_run_at=datetime(2026, 12, 23, 23, 0, tzinfo=UTC),
    )
    async with session_factory() as s:
        s.add(
            Schedule(
                user_id=user_id,
                plan_date=date(2026, 12, 23),
                needs_regeneration=True,
                dirty_since=T0 - timedelta(minutes=2),
            )
        )
        await s.commit()
    await tick(session_factory, clock)
    assert recorder.called(J.PLAN_GENERATION) == []  # dirty for < 5 min
    clock.advance(minutes=4)
    await tick(session_factory, clock)
    calls = recorder.called(J.PLAN_GENERATION)
    assert len(calls) == 1 and calls[0].run_key is None  # an extra run, not the daily one
    row = await job(session_factory, user_id, J.PLAN_GENERATION)
    assert row.last_completed_key == "2026-12-23"
    assert aware(row.next_run_at) == datetime(2026, 12, 23, 23, 0, tzinfo=UTC)
    # The stub left the plan dirty: not pulled forward again every tick.
    clock.advance(minutes=10)
    await tick(session_factory, clock)
    assert len(recorder.called(J.PLAN_GENERATION)) == 1


# --- leases: stalled runs and lease expiry ------------------------------------------------------


async def test_expired_lease_is_taken_over_and_old_run_abandoned(
    session_factory: Factory, recorder: Recorder
) -> None:
    user_id = await linked_user(session_factory)
    clock = Clock()
    await ensure(session_factory, user_id, clock)
    dead_tick = uuid.uuid4()
    reminder = await job(session_factory, user_id, J.REMINDER_DISPATCH)
    async with session_factory() as s:
        run = AutomationRun(
            job_id=reminder.id,
            user_id=user_id,
            job_type=J.REMINDER_DISPATCH,
            trigger=AutomationTrigger.PINGER,
            attempt=1,
            started_at=T0 - timedelta(seconds=100),
            status=AutomationRunStatus.RUNNING,
        )
        s.add(run)
        await s.commit()
        dead_run_id = run.id
    await set_job(
        session_factory,
        user_id,
        J.REMINDER_DISPATCH,
        lease_owner=dead_tick,
        lease_expires_at=T0 + timedelta(seconds=30),
    )
    await tick(session_factory, clock)
    assert recorder.called(J.REMINDER_DISPATCH) == []  # live lease is respected
    clock.advance(seconds=31)
    await tick(session_factory, clock)
    assert len(recorder.called(J.REMINDER_DISPATCH)) == 1
    async with session_factory() as s:
        dead = await s.get(AutomationRun, dead_run_id)
        assert dead is not None and dead.status is AutomationRunStatus.ABANDONED
    # The dead tick cannot overwrite the new holder's state.
    async with session_factory() as s:
        repo = AutomationRepository(s, settings(), now=clock)
        row = await repo.job_for(user_id, J.REMINDER_DISPATCH)
        assert row is not None
        assert (
            await repo.finish(row, dead, JobResult("succeeded"), clock(), owner=dead_tick) is False
        )


async def test_tick_marks_stalled_runs_abandoned(
    session_factory: Factory, recorder: Recorder
) -> None:
    user_id = await linked_user(session_factory)
    clock = Clock()
    await ensure(session_factory, user_id, clock)
    monitor = await job(session_factory, user_id, J.MONITOR)
    async with session_factory() as s:
        s.add(
            AutomationRun(
                job_id=monitor.id,
                user_id=user_id,
                job_type=J.MONITOR,
                trigger=AutomationTrigger.PINGER,
                attempt=1,
                started_at=T0 - timedelta(seconds=400),
                status=AutomationRunStatus.RUNNING,
            )
        )
        await s.commit()
    await set_job(session_factory, user_id, J.MONITOR, next_run_at=T0 + timedelta(hours=1))
    await tick(session_factory, clock)
    statuses = [r.status for r in await runs(session_factory, J.MONITOR)]
    assert statuses == [AutomationRunStatus.ABANDONED]


# --- manual and opportunistic runs ---------------------------------------------------------


async def test_manual_run_forced_and_schedule_unchanged(
    session_factory: Factory, recorder: Recorder
) -> None:
    user_id = await linked_user(session_factory)
    clock = Clock()
    await ensure(session_factory, user_id, clock)
    before = await job(session_factory, user_id, J.MORNING_BRIEFING)
    await set_job(session_factory, user_id, J.MORNING_BRIEFING, last_completed_key="2026-12-23")
    run = await run_job_now(
        session_factory, settings(), FakeBot(), user_id, J.MORNING_BRIEFING, now=clock
    )
    assert run.status is AutomationRunStatus.SUCCEEDED
    assert run.trigger is AutomationTrigger.MANUAL and run.tick_id is None
    ctx = recorder.called(J.MORNING_BRIEFING)[0]
    assert ctx.force is True and ctx.run_key == "2026-12-23"
    after = await job(session_factory, user_id, J.MORNING_BRIEFING)
    assert aware(after.next_run_at) == aware(before.next_run_at)
    assert after.lease_owner is None and aware(after.last_success_at) == T0


async def test_manual_run_conflicts_with_live_lease(
    session_factory: Factory, recorder: Recorder
) -> None:
    user_id = await linked_user(session_factory)
    clock = Clock()
    await ensure(session_factory, user_id, clock)
    await set_job(
        session_factory,
        user_id,
        J.MONITOR,
        lease_owner=uuid.uuid4(),
        lease_expires_at=T0 + timedelta(minutes=2),
    )
    with pytest.raises(JobRunningError):
        await run_job_now(session_factory, settings(), FakeBot(), user_id, J.MONITOR, now=clock)
    assert recorder.calls == []


async def test_manual_failure_does_not_touch_backoff(
    session_factory: Factory, recorder: Recorder
) -> None:
    user_id = await linked_user(session_factory)
    clock = Clock()
    recorder.set(J.MONITOR, ok("failed", error_code="boom"))
    run = await run_job_now(session_factory, settings(), FakeBot(), user_id, J.MONITOR, now=clock)
    assert run.status is AutomationRunStatus.FAILED
    row = await job(session_factory, user_id, J.MONITOR)
    assert row.consecutive_failures == 0 and row.last_error == "boom"


async def test_run_due_job_inline(session_factory: Factory, recorder: Recorder) -> None:
    user_id = await linked_user(session_factory)
    clock = Clock()
    cfg = settings()
    async with session_factory() as s:
        # No job rows yet.
        assert (
            await run_due_job_inline(
                s, cfg, FakeBot(), user_id, J.REMINDER_DISPATCH, budget_seconds=5, now=clock
            )
            is None
        )
    await ensure(session_factory, user_id, clock)
    async with session_factory() as s:
        # Budget below the job's minimum.
        assert (
            await run_due_job_inline(
                s, cfg, FakeBot(), user_id, J.REMINDER_DISPATCH, budget_seconds=1, now=clock
            )
            is None
        )
        result = await run_due_job_inline(
            s, cfg, FakeBot(), user_id, J.REMINDER_DISPATCH, budget_seconds=5, now=clock
        )
        assert result is not None and result.status == "succeeded"
        # Not due any more.
        assert (
            await run_due_job_inline(
                s, cfg, FakeBot(), user_id, J.REMINDER_DISPATCH, budget_seconds=5, now=clock
            )
            is None
        )
    run = (await runs(session_factory, J.REMINDER_DISPATCH))[0]
    assert run.trigger is AutomationTrigger.OPPORTUNISTIC
    assert recorder.called(J.REMINDER_DISPATCH)[0].trigger is AutomationTrigger.OPPORTUNISTIC


async def test_run_due_job_inline_never_raises(
    session_factory: Factory, recorder: Recorder
) -> None:
    user_id = await linked_user(session_factory)
    clock = Clock()
    await ensure(session_factory, user_id, clock)

    async def boom(ctx: JobContext) -> JobResult:
        raise ValueError("x")

    recorder.set(J.REMINDER_DISPATCH, boom)
    async with session_factory() as s:
        result = await run_due_job_inline(
            s, settings(), FakeBot(), user_id, J.REMINDER_DISPATCH, budget_seconds=5, now=clock
        )
    assert result is not None and result.status == "failed" and result.error_code == "exception"


async def test_inline_failure_after_handler_rollback_releases_lease(
    session_factory: Factory, recorder: Recorder
) -> None:
    """The inline handler shares the caller's session; its failure rolls that session back
    (expiring the job and run objects). Bookkeeping must still finish: lease released,
    run recorded failed, never left 'running'."""
    user_id = await linked_user(session_factory)
    clock = Clock()
    await ensure(session_factory, user_id, clock)

    async def write_then_fail(ctx: JobContext) -> JobResult:
        await ctx.session.execute(
            update(AutomationJob)
            .where(AutomationJob.user_id == ctx.user_id)
            .values(last_error="uncommitted")
        )
        raise ValueError("x")

    recorder.set(J.REMINDER_DISPATCH, write_then_fail)
    async with session_factory() as s:
        result = await run_due_job_inline(
            s, settings(), FakeBot(), user_id, J.REMINDER_DISPATCH, budget_seconds=5, now=clock
        )
        assert result is not None and result.status == "failed"
        # The caller's session is still usable afterwards.
        assert await s.scalar(select(AutomationJob.id).limit(1)) is not None
    row = await job(session_factory, user_id, J.REMINDER_DISPATCH)
    assert row.lease_owner is None and row.lease_expires_at is None
    assert row.consecutive_failures == 1 and (row.last_error or "").startswith("exception")
    (run,) = await runs(session_factory, J.REMINDER_DISPATCH)
    assert run.status is AutomationRunStatus.FAILED and run.finished_at is not None


async def test_tick_continues_after_bookkeeping_failure(
    session_factory: Factory, recorder: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed ``finish`` rolls the tick session back (expiring the claimed job); the tick
    must still log it, run the remaining jobs and close its row."""
    user_id = await linked_user(session_factory)
    clock = Clock()
    original = AutomationRepository.finish

    async def flaky_finish(self: AutomationRepository, job: Any, *a: Any, **k: Any) -> bool:
        if job.job_type is J.REMINDER_DISPATCH:
            raise RuntimeError("database trouble")
        return await original(self, job, *a, **k)

    monkeypatch.setattr(AutomationRepository, "finish", flaky_finish)
    report = await tick(session_factory, clock)
    assert report.status == "finished"
    assert report.jobs_failed == 1
    assert [t for t, _ in recorder.calls] == [J.REMINDER_DISPATCH, J.MONITOR]
    assert (await job(session_factory, user_id, J.MONITOR)).lease_owner is None
    async with session_factory() as s:
        (row,) = (await s.scalars(select(AutomationTick))).all()
    assert row.status == "finished" and row.jobs_failed == 1


async def test_tick_row_is_finished_when_the_loop_raises(
    session_factory: Factory, recorder: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    await linked_user(session_factory)

    async def broken_claim(self: AutomationRepository, *a: Any, **k: Any) -> None:
        raise RuntimeError("database down")

    monkeypatch.setattr(AutomationRepository, "claim_next", broken_claim)
    with pytest.raises(RuntimeError):
        await tick(session_factory, Clock())
    async with session_factory() as s:
        (row,) = (await s.scalars(select(AutomationTick))).all()
    assert row.status == "finished" and row.finished_at is not None


async def test_quiet_hours_skip_is_retried_the_same_day(
    session_factory: Factory, recorder: Recorder
) -> None:
    """``skipped/quiet_hours`` with retry_after does not complete the day: the job comes
    back when quiet hours end and the briefing runs for the same key."""
    user_id = await linked_user(session_factory)
    clock = Clock(datetime(2026, 12, 23, 1, 31, tzinfo=UTC))  # 07:31 Dhaka
    await ensure(session_factory, user_id, clock)
    await set_job(
        session_factory,
        user_id,
        J.MORNING_BRIEFING,
        next_run_at=datetime(2026, 12, 23, 1, 30, tzinfo=UTC),
    )
    results = iter(
        [
            JobResult("skipped", error_code="quiet_hours", retry_after_seconds=3600),
            JobResult("succeeded", items=1),
        ]
    )

    async def briefing(ctx: JobContext) -> JobResult:
        return next(results)

    recorder.set(J.MORNING_BRIEFING, briefing)
    await tick(session_factory, clock)
    row = await job(session_factory, user_id, J.MORNING_BRIEFING)
    assert row.last_completed_key != "2026-12-23"
    assert aware(row.next_run_at) == clock() + timedelta(hours=1)
    clock.advance(hours=1)  # 08:31 Dhaka, 61 min late: within the 180 min rule
    await tick(session_factory, clock)
    assert [c.run_key for c in recorder.called(J.MORNING_BRIEFING)] == ["2026-12-23"] * 2
    statuses = [(r.status, r.error_code) for r in await runs(session_factory, J.MORNING_BRIEFING)]
    assert statuses == [
        (AutomationRunStatus.SKIPPED, "quiet_hours"),
        (AutomationRunStatus.SUCCEEDED, None),
    ]
    row = await job(session_factory, user_id, J.MORNING_BRIEFING)
    assert row.last_completed_key == "2026-12-23"
    assert aware(row.next_run_at) == datetime(2026, 12, 24, 1, 30, tzinfo=UTC)


async def test_quiet_hours_retry_past_lateness_is_missed(
    session_factory: Factory, recorder: Recorder
) -> None:
    user_id = await linked_user(session_factory)
    clock = Clock(datetime(2026, 12, 23, 1, 31, tzinfo=UTC))  # 07:31 Dhaka
    await ensure(session_factory, user_id, clock)
    await set_job(
        session_factory,
        user_id,
        J.MORNING_BRIEFING,
        next_run_at=datetime(2026, 12, 23, 1, 30, tzinfo=UTC),
    )
    recorder.set(
        J.MORNING_BRIEFING,
        ok("skipped", error_code="quiet_hours", retry_after_seconds=4 * 3600),
    )
    await tick(session_factory, clock)
    row = await job(session_factory, user_id, J.MORNING_BRIEFING)
    assert aware(row.next_run_at) == clock() + timedelta(hours=4)
    clock.advance(hours=4)  # 241 min late
    await tick(session_factory, clock)
    assert len(recorder.called(J.MORNING_BRIEFING)) == 1
    statuses = [(r.status, r.error_code) for r in await runs(session_factory, J.MORNING_BRIEFING)]
    assert statuses == [
        (AutomationRunStatus.SKIPPED, "quiet_hours"),
        (AutomationRunStatus.SKIPPED, "missed"),
    ]
    row = await job(session_factory, user_id, J.MORNING_BRIEFING)
    assert row.last_completed_key == "2026-12-23"
    assert aware(row.next_run_at) == datetime(2026, 12, 24, 1, 30, tzinfo=UTC)


# --- housekeeping and health -----------------------------------------------------------------


async def test_housekeeping(session_factory: Factory) -> None:
    user_id = await linked_user(session_factory)
    clock = Clock()
    await ensure(session_factory, user_id, clock)
    monitor = await job(session_factory, user_id, J.MONITOR)
    old = T0 - timedelta(days=31)
    async with session_factory() as s:
        s.add_all(
            [
                AutomationRun(
                    job_id=monitor.id,
                    user_id=user_id,
                    job_type=J.MONITOR,
                    trigger=AutomationTrigger.PINGER,
                    attempt=1,
                    started_at=old,
                    finished_at=old,
                    status=AutomationRunStatus.SUCCEEDED,
                ),
                AutomationRun(
                    job_id=monitor.id,
                    user_id=user_id,
                    job_type=J.MONITOR,
                    trigger=AutomationTrigger.PINGER,
                    attempt=1,
                    started_at=T0 - timedelta(minutes=10),
                    status=AutomationRunStatus.RUNNING,
                ),
                AutomationRun(
                    job_id=monitor.id,
                    user_id=user_id,
                    job_type=J.MONITOR,
                    trigger=AutomationTrigger.PINGER,
                    attempt=1,
                    started_at=T0 - timedelta(days=1),
                    finished_at=T0 - timedelta(days=1),
                    status=AutomationRunStatus.SUCCEEDED,
                ),
                AutomationTick(trigger=AutomationTrigger.PINGER, started_at=old, status="finished"),
                AutomationTick(trigger=AutomationTrigger.PINGER, started_at=T0, status="finished"),
            ]
        )
        for status, expires in (
            (DocumentImportStatus.READY, T0 - timedelta(hours=1)),
            (DocumentImportStatus.NEEDS_CLARIFICATION, T0 - timedelta(hours=1)),
            (DocumentImportStatus.IMPORTED, T0 - timedelta(hours=1)),
            (DocumentImportStatus.READY, T0 + timedelta(hours=1)),
        ):
            s.add(
                DocumentImport(
                    user_id=user_id,
                    content_sha256=uuid.uuid4().hex + uuid.uuid4().hex,
                    mime_type="application/pdf",
                    size_bytes=10,
                    status=status,
                    expires_at=expires,
                )
            )
        await s.commit()
    async with session_factory() as s:
        ctx = JobContext(
            session=s,
            settings=settings(),
            user_id=user_id,
            bot=FakeBot(),
            now=clock,
            monotonic=lambda: 0.0,
            deadline=30.0,
            trigger=AutomationTrigger.PINGER,
            run_id=uuid.uuid4(),
            scheduled_for=T0,
            run_key="2026-12-23",
        )
        result = await housekeeping.run(ctx)
        assert result.status == "succeeded"
        assert result.details["runs_pruned"] == 1
        assert result.details["ticks_pruned"] == 1
        assert result.details["runs_abandoned"] == 1
        assert result.details["imports_expired"] == 2
        again = await housekeeping.run(ctx)  # idempotent
        assert again.items == 0
    async with session_factory() as s:
        statuses = sorted(str(r.status) for r in (await s.scalars(select(DocumentImport))).all())
    assert statuses == ["expired", "expired", "imported", "ready"]


async def test_health_p90(session_factory: Factory) -> None:
    clock = Clock()
    async with session_factory() as s:
        repo = AutomationRepository(s, settings(automation_pinger_secret="p" * 40), now=clock)
        empty = await repo.health()
        assert empty.last_tick_at is None and empty.p90_gap_minutes is None
        assert empty.configured and empty.cron_secret_configured and empty.pinger_secret_configured
        for minutes in (0, 5, 10, 40):
            s.add(
                AutomationTick(
                    trigger=AutomationTrigger.PINGER,
                    started_at=T0 - timedelta(minutes=minutes),
                    status="finished",
                )
            )
        s.add(AutomationTick(trigger=AutomationTrigger.PINGER, started_at=T0, status="throttled"))
        await s.commit()
        health = await repo.health()
    assert health.ticks_last_24h == 4
    assert health.p90_gap_minutes == 30
    assert health.last_tick_at == T0


def test_job_catalogue_is_complete() -> None:
    assert set(JOB_SPECS) == set(AutomationJobType)
    for spec in JOB_SPECS.values():
        if spec.cadence == "daily":
            assert spec.daily_time is not None or spec.daily_time_pref is not None
            assert spec.max_lateness_minutes is not None
        else:
            assert spec.interval_minutes is not None
        module, _, attr = spec.handler.partition(":")
        assert module.startswith("app.") and attr

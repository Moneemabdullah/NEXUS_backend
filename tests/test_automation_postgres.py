"""PostgreSQL concurrency of the automation runner (PLAN6 K: 1-3).

Each test uses separate engines (separate connections) so ticks really run concurrently.
Skipped unless $TEST_DATABASE_URL points at a disposable server.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.automation.runner as runner_module
from app.automation.repository import AutomationRepository
from app.automation.runner import run_tick
from app.domain.contracts import JobContext, JobResult
from app.models import AutomationJob, AutomationRun, Notification
from app.models.enums import (
    AutomationJobType,
    AutomationRunStatus,
    AutomationTrigger,
    NotificationType,
)
from app.notifications.service import NotificationDraft, NotificationService
from tests.telegram_fakes import FakeBot
from tests.test_automation_runner import T0, Clock, Recorder, linked_user, settings

pytestmark = pytest.mark.postgres

Factory = async_sessionmaker[AsyncSession]
J = AutomationJobType


@pytest.fixture
async def factories(migrated_postgres_url: URL) -> AsyncIterator[tuple[Factory, Factory]]:
    engines = [create_async_engine(migrated_postgres_url, poolclass=NullPool) for _ in range(2)]
    try:
        yield (
            async_sessionmaker(engines[0], expire_on_commit=False),
            async_sessionmaker(engines[1], expire_on_commit=False),
        )
    finally:
        from app.database.base import Base

        tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
        async with engines[0].begin() as conn:
            await conn.execute(text(f"TRUNCATE {tables} CASCADE"))
        for engine in engines:
            await engine.dispose()


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    rec = Recorder()
    monkeypatch.setattr(runner_module, "load_handler", rec.load)
    return rec


def notifying(kind: str) -> object:
    """A fake handler that sends one Telegram notification per occurrence (dedupe key)."""

    async def handler(ctx: JobContext) -> JobResult:
        await asyncio.sleep(0.2)  # widen the race window
        key = f"{kind}:{ctx.run_key or 'tick'}"
        service = NotificationService(ctx.session, ctx.settings, ctx.bot, ctx.now)
        row = await service.notify(
            NotificationDraft(
                user_id=ctx.user_id,
                notification_type=NotificationType.BRIEFING,
                title=kind,
                message=kind,
                dedupe_key=key,
            )
        )
        return JobResult("succeeded", items=1, details={"status": str(row.status)})

    return handler


async def test_two_concurrent_ticks_never_double_send(
    factories: tuple[Factory, Factory], recorder: Recorder
) -> None:
    fa, fb = factories
    user_id = await linked_user(fa)
    clock = Clock()
    async with fa() as s:
        await AutomationRepository(s, settings(), now=clock).ensure_jobs(user_id)
        # A due morning briefing (07:30 Dhaka today) besides the every-tick reminder job.
        await s.execute(
            update(AutomationJob)
            .where(AutomationJob.job_type == J.MORNING_BRIEFING)
            .values(next_run_at=datetime(2026, 12, 23, 1, 30, tzinfo=UTC))
        )
        await s.commit()
    recorder.set(J.REMINDER_DISPATCH, notifying("reminder"))  # type: ignore[arg-type]
    recorder.set(J.MORNING_BRIEFING, notifying("briefing:morning"))  # type: ignore[arg-type]
    bot = FakeBot()
    cfg = settings()
    reports = await asyncio.gather(
        run_tick(
            fa, cfg, bot, trigger=AutomationTrigger.PINGER, external_execution_id=None, now=clock
        ),
        run_tick(
            fb, cfg, bot, trigger=AutomationTrigger.PINGER, external_execution_id=None, now=clock
        ),
    )
    assert all(r.status == "finished" for r in reports)
    # reminder, briefing, monitor once each, plus two precondition skips (sync, weather).
    assert sum(r.jobs_claimed for r in reports) == 5
    async with fa() as s:
        notifications = list((await s.scalars(select(Notification))).all())
        run_rows = list((await s.scalars(select(AutomationRun))).all())
    assert sorted(n.dedupe_key or "" for n in notifications) == [
        "briefing:morning:2026-12-23",
        "reminder:tick",
    ]
    assert len(bot.sent()) == 2
    per_job: dict[AutomationJobType, list[AutomationRunStatus]] = {}
    for run in run_rows:
        per_job.setdefault(run.job_type, []).append(run.status)
    assert per_job[J.REMINDER_DISPATCH] == [AutomationRunStatus.SUCCEEDED]
    assert per_job[J.MORNING_BRIEFING] == [AutomationRunStatus.SUCCEEDED]
    assert per_job[J.MONITOR] == [AutomationRunStatus.SUCCEEDED]


async def test_skip_locked_returns_another_job_quickly(factories: tuple[Factory, Factory]) -> None:
    fa, fb = factories
    user_id = await linked_user(fa)
    clock = Clock()
    async with fa() as s:
        await AutomationRepository(s, settings(), now=clock).ensure_jobs(user_id)
    async with fa() as holder:
        locked = await holder.scalar(
            select(AutomationJob)
            .where(AutomationJob.job_type == J.REMINDER_DISPATCH)
            .with_for_update()
        )
        assert locked is not None  # session A holds the row lock (no commit)
        async with fb() as other:
            repo = AutomationRepository(other, settings(), now=clock)
            started = time.monotonic()
            claimed = await asyncio.wait_for(repo.claim_next(T0, uuid.uuid4(), 25.0), timeout=1.0)
            elapsed = time.monotonic() - started
        assert claimed is not None and claimed.job_type is J.GOOGLE_SYNC
        assert elapsed < 1.0
        await holder.rollback()


async def test_lease_expiry_recovery(
    factories: tuple[Factory, Factory], recorder: Recorder
) -> None:
    fa, _ = factories
    user_id = await linked_user(fa)
    clock = Clock()
    async with fa() as s:
        jobs = await AutomationRepository(s, settings(), now=clock).ensure_jobs(user_id)
        reminder = next(j for j in jobs if j.job_type is J.REMINDER_DISPATCH)
        dead_run = AutomationRun(
            job_id=reminder.id,
            user_id=user_id,
            job_type=J.REMINDER_DISPATCH,
            trigger=AutomationTrigger.PINGER,
            attempt=1,
            started_at=T0 - timedelta(seconds=200),
            status=AutomationRunStatus.RUNNING,
        )
        s.add(dead_run)
        await s.execute(
            update(AutomationJob)
            .where(AutomationJob.id == reminder.id)
            .values(lease_owner=uuid.uuid4(), lease_expires_at=T0 - timedelta(seconds=1))
        )
        await s.commit()
        dead_id = dead_run.id
    report = await run_tick(
        fa,
        settings(),
        FakeBot(),
        trigger=AutomationTrigger.PINGER,
        external_execution_id=None,
        now=clock,
    )
    assert any(r.job_type is J.REMINDER_DISPATCH for r in report.runs)
    async with fa() as s:
        dead = await s.get(AutomationRun, dead_id)
        assert dead is not None and dead.status is AutomationRunStatus.ABANDONED
        job = await s.get(AutomationJob, reminder.id)
        assert job is not None and job.lease_owner is None


async def test_concurrent_begin_tick_respects_the_throttle(
    factories: tuple[Factory, Factory], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Count and insert run under an advisory lock: two deliveries racing for the last slot
    of the per-minute throttle produce one running tick and one throttled tick."""
    original = AutomationRepository.ticks_started_since

    async def slow_count(self: AutomationRepository, since: datetime) -> int:
        count = await original(self, since)
        await asyncio.sleep(0.3)  # without the lock both would count 0 here
        return count

    monkeypatch.setattr(AutomationRepository, "ticks_started_since", slow_count)
    cfg = settings(automation_max_ticks_per_minute=1)

    async def begin(factory: Factory) -> str:
        async with factory() as s:
            _, status = await AutomationRepository(s, cfg).begin_tick(
                AutomationTrigger.PINGER, None, T0
            )
            return status

    statuses = await asyncio.gather(*(begin(f) for f in factories))
    assert sorted(statuses) == ["running", "throttled"]

"""PostgreSQL: an agent turn that marked plans dirty (transaction still open) and the
``plan_generation`` job must not deadlock on ``schedules`` rows. Both take the per-user
advisory lock first, so they serialize; the job's lock waits are bounded, so it fails
cleanly (and retries on the next tick) instead of hanging behind an idle turn."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.planning.service as service_module
from app.database.base import Base
from app.models import Task
from app.planning.dirty import mark_plans_dirty
from app.planning.service import PlanningService
from tests.conftest import make_settings
from tests.fakes import make_user

pytestmark = pytest.mark.postgres

NOW = datetime(2026, 12, 23, 3, 0, tzinfo=UTC)
CFG = make_settings()


@pytest.fixture
async def factory(migrated_postgres_url: URL) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(migrated_postgres_url, poolclass=NullPool)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
        async with engine.begin() as conn:
            await conn.execute(text(f"TRUNCATE {tables} CASCADE"))
        await engine.dispose()


async def _seed(factory: async_sessionmaker[AsyncSession]) -> tuple[uuid.UUID, date]:
    async with factory() as s:
        user = await make_user(s)
        for i in range(4):
            s.add(
                Task(
                    user_id=user.id,
                    title=f"task {i}",
                    due_at=NOW + timedelta(days=2),
                    estimated_minutes=60,
                )
            )
        await s.commit()
        service = PlanningService(s, CFG, user.id, now=NOW)
        today = await service.today()
        # Tomorrow's plan exists; today's does not (the job's INSERT then locks both).
        await service.generate(today + timedelta(days=1), 1, commit=True)
        return user.id, today


async def test_turn_and_job_serialize_instead_of_deadlocking(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, today = await _seed(factory)
    turn = factory()
    job = factory()
    try:
        # 1) The agent turn marks plans dirty; its transaction stays open.
        await mark_plans_dirty(turn, user_id, from_day=today, now=NOW)
        # 2) A generation in another transaction waits for the turn (no timeout here).
        job_task = asyncio.create_task(
            PlanningService(job, CFG, user_id, now=NOW).generate(
                today,
                2,
                trigger="manual",
                commit=True,
            )
        )
        await asyncio.sleep(0.5)
        assert not job_task.done()
        # 3) The same turn then generates the same days: it already holds the lock.
        await asyncio.wait_for(
            PlanningService(turn, CFG, user_id, now=NOW).generate(today, 2),
            timeout=10,
        )
        await turn.commit()
        outcome = await asyncio.wait_for(job_task, timeout=10)
        assert outcome.plan_ids
    finally:
        for s in (turn, job):
            await s.rollback()
            await s.close()


async def test_job_lock_wait_times_out_cleanly(
    factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_module, "JOB_LOCK_TIMEOUT_SECONDS", 0.5)
    user_id, today = await _seed(factory)
    turn = factory()
    job = factory()
    try:
        await mark_plans_dirty(turn, user_id, from_day=today, now=NOW)
        started = asyncio.get_running_loop().time()
        with pytest.raises(DBAPIError) as caught:
            await asyncio.wait_for(
                PlanningService(job, CFG, user_id, now=NOW).generate(
                    today,
                    2,
                    trigger="dirty",
                    commit=True,
                ),
                timeout=10,
            )
        assert getattr(caught.value.orig, "sqlstate", None) == "55P03"  # lock_not_available
        assert asyncio.get_running_loop().time() - started < 5
        await job.rollback()
        # The turn is unaffected and finishes its own generation.
        await PlanningService(turn, CFG, user_id, now=NOW).generate(today, 2)
        await turn.commit()
    finally:
        for s in (turn, job):
            await s.rollback()
            await s.close()

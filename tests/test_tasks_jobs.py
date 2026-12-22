"""The ``task_maintenance`` job handler (app.tasks.jobs.run) and PostgreSQL concurrency of
TaskService.create (one row per dedupe key)."""

import asyncio
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.domain.contracts import JobContext, TaskCreate
from app.models import (
    AutomationTrigger,
    DataSource,
    ExternalRecord,
    ExternalRecordType,
    Task,
    TaskKind,
    User,
)
from app.tasks.jobs import run
from app.tasks.service import TaskService
from tests.conftest import make_settings
from tests.telegram_fakes import FakeBot

NOW = datetime(2026, 12, 22, 6, 30, tzinfo=UTC)


def _job_ctx(session: AsyncSession, user_id: uuid.UUID, *, remaining: float = 20.0) -> JobContext:
    clock: Callable[[], float] = lambda: 100.0  # noqa: E731
    return JobContext(
        session=session,
        settings=make_settings(),
        user_id=user_id,
        bot=FakeBot(),
        now=lambda: NOW,
        monotonic=clock,
        deadline=100.0 + remaining,
        trigger=AutomationTrigger.MANUAL,
        run_id=uuid.uuid4(),
        scheduled_for=NOW,
        run_key="2026-12-22",
    )


async def _seed(session: AsyncSession) -> User:
    user = User(email="ada@example.com")
    session.add(user)
    await session.flush()
    session.add(
        ExternalRecord(
            user_id=user.id,
            source=DataSource.GOOGLE_CLASSROOM,
            record_type=ExternalRecordType.COURSEWORK,
            external_id="cw-1",
            title="Problem set 5",
            due_at=NOW + timedelta(days=2),
            state="PUBLISHED",
            data={"submission_state": "NEW"},
            first_seen_at=NOW,
            last_seen_at=NOW,
        )
    )
    session.add(
        Task(
            user_id=user.id,
            title="Daily review",
            is_template=True,
            recurrence_rule="FREQ=DAILY",
            due_at=datetime(2026, 12, 22, 15, 0, tzinfo=UTC),
        )
    )
    session.add(Task(user_id=user.id, title="Late", due_at=NOW - timedelta(days=1)))
    await session.commit()
    return user


async def test_job_materializes_tracks_and_counts(db_session: AsyncSession) -> None:
    user = await _seed(db_session)
    result = await run(_job_ctx(db_session, user.id))
    assert result.status == "succeeded"
    # 8 daily instances (2026-12-22 .. 2026-12-29) + 1 assignment task.
    assert result.details == {"materialized": 8, "assignment_tasks_created": 1, "overdue": 1}
    assert result.items == 9
    again = await run(_job_ctx(db_session, user.id))
    assert again.details == {"materialized": 0, "assignment_tasks_created": 0, "overdue": 1}
    assignment = await db_session.scalar(select(Task).where(Task.kind == TaskKind.ASSIGNMENT))
    assert assignment is not None and assignment.title == "Problem set 5"


async def test_job_stops_when_budget_is_gone(db_session: AsyncSession) -> None:
    user = await _seed(db_session)
    result = await run(_job_ctx(db_session, user.id, remaining=0.5))
    assert result.status == "partial"
    assert result.error_code == "budget_exhausted"
    assert result.details == {"materialized": 8}
    # The materialized instances were committed.
    count = await db_session.scalar(
        select(func.count()).select_from(Task).where(Task.recurrence_parent_id.is_not(None))
    )
    assert count == 8


@pytest.mark.postgres
async def test_concurrent_create_same_dedupe_gives_one_row(
    migrated_postgres_url: object,
) -> None:
    engine = create_async_engine(migrated_postgres_url, poolclass=NullPool)  # type: ignore[arg-type]
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as s:
            user = User(email=f"{uuid.uuid4().hex[:8]}@example.com")
            s.add(user)
            await s.commit()
            user_id = user.id

        async def create(title: str) -> tuple[uuid.UUID, bool]:
            async with factory() as s:
                svc = TaskService(s, make_settings(), user_id, now=NOW, timezone="Asia/Dhaka")
                result = await svc.create(
                    TaskCreate(title=title, due_at=NOW + timedelta(days=1)), commit=True
                )
                return result.task.id, result.created

        for _ in range(3):
            outcomes = await asyncio.gather(*(create(f"Buy  milk{'.' * i}") for i in range(4)))
            ids = {task_id for task_id, _ in outcomes}
            assert len(ids) == 1
            assert sum(created for _, created in outcomes) <= 1
        async with factory() as s:
            count = await s.scalar(
                select(func.count()).select_from(Task).where(Task.user_id == user_id)
            )
            assert count == 1
    finally:
        async with engine.begin() as conn:
            await conn.execute(delete(Task))
            await conn.execute(delete(User))
        await engine.dispose()


@pytest.mark.postgres
async def test_create_loser_of_insert_race_returns_winner(migrated_postgres_url: object) -> None:
    """Session A inserts but has not committed; B's insert waits on the unique index, then
    fails once A commits, and B returns A's row instead of a second task."""
    engine = create_async_engine(migrated_postgres_url, poolclass=NullPool)  # type: ignore[arg-type]
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as s:
            user = User(email=f"{uuid.uuid4().hex[:8]}@example.com")
            s.add(user)
            await s.commit()
            user_id = user.id
        spec = TaskCreate(title="Call the bank")
        async with factory() as a, factory() as b:
            svc_a = TaskService(a, make_settings(), user_id, now=NOW, timezone="Asia/Dhaka")
            svc_b = TaskService(b, make_settings(), user_id, now=NOW, timezone="Asia/Dhaka")
            first = await svc_a.create(spec)
            assert first.created
            racing = asyncio.create_task(svc_b.create(spec, commit=True))
            await asyncio.sleep(0.5)
            assert not racing.done()  # blocked on A's uncommitted unique key
            await a.commit()
            second = await asyncio.wait_for(racing, timeout=10)
            assert second.created is False
            assert second.task.id == first.task.id
        async with factory() as s:
            count = await s.scalar(
                select(func.count()).select_from(Task).where(Task.user_id == user_id)
            )
            assert count == 1
    finally:
        async with engine.begin() as conn:
            await conn.execute(delete(Task))
            await conn.execute(delete(User))
        await engine.dispose()

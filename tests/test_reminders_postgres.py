"""PostgreSQL concurrency: concurrent ``dispatch_due`` calls (bypassing the job lease)
produce exactly one notification and one Telegram send per reminder (PLAN6 K.4)."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.domain.contracts import ReminderSpec, TargetRef
from app.models import Notification, Reminder, ReminderKind, ReminderStatus, ReminderTargetType
from app.reminders.service import ReminderService
from tests.fakes import make_user
from tests.test_reminders_service import T0, H, _no_sleep

pytestmark = pytest.mark.postgres


@pytest.fixture
async def engines(migrated_postgres_url: URL) -> AsyncIterator[tuple[AsyncEngine, AsyncEngine]]:
    a = create_async_engine(migrated_postgres_url, poolclass=NullPool)
    b = create_async_engine(migrated_postgres_url, poolclass=NullPool)
    try:
        yield a, b
    finally:
        from app.database.base import Base

        tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
        async with a.begin() as conn:
            await conn.execute(text(f"TRUNCATE {tables} CASCADE"))
        await a.dispose()
        await b.dispose()


async def test_concurrent_dispatch_one_notification_per_reminder(
    engines: tuple[AsyncEngine, AsyncEngine],
) -> None:
    fa = async_sessionmaker(engines[0], expire_on_commit=False)
    fb = async_sessionmaker(engines[1], expire_on_commit=False)
    async with fa() as setup:
        user = await make_user(setup)
        h = H(setup, user.id)
        await h.link()
        ids = []
        for i in range(6):
            task = await h.task(T0 + timedelta(hours=2), title=f"Task {i}")
            outcome = await h.create(
                ReminderSpec(
                    TargetRef(ReminderTargetType.TASK, task.id),
                    ReminderKind.TASK,
                    remind_at=T0 + timedelta(seconds=i),
                )
            )
            ids.append(outcome.reminders[0].id)
        h.clock.advance(minutes=1)

    for _ in range(3):  # repeated rounds must not send anything again
        async with fa() as sa, fb() as sb:

            def svc(session: AsyncSession) -> ReminderService:
                return ReminderService(
                    session,
                    h.settings,
                    user.id,
                    now=h.clock,
                    monotonic=h.clock.monotonic,
                    sleep=_no_sleep,
                )

            await asyncio.gather(
                svc(sa).dispatch_due(h.bot, deadline=h.clock.mono + 30, limit=25),
                svc(sb).dispatch_due(h.bot, deadline=h.clock.mono + 30, limit=25),
            )

    async with fa() as check:
        notes = (
            await check.scalars(select(Notification).where(Notification.user_id == user.id))
        ).all()
        assert len(notes) == 6
        assert len({n.dedupe_key for n in notes}) == 6
        assert len(h.bot.sent()) == 6
        statuses = (await check.scalars(select(Reminder.status).where(Reminder.id.in_(ids)))).all()
        assert set(statuses) == {ReminderStatus.SENT}
        linked = await check.scalar(
            select(func.count())
            .select_from(Reminder)
            .join(Notification, Notification.id == Reminder.notification_id)
            .where(Reminder.id.in_(ids))
        )
        assert linked == 6


async def test_cancel_racing_dispatch_sends_nothing(
    engines: tuple[AsyncEngine, AsyncEngine], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel committed by another connection between dispatch's read of the reminder and
    its claim: the claim loses, no notification row exists and Telegram gets nothing."""
    fa = async_sessionmaker(engines[0], expire_on_commit=False)
    fb = async_sessionmaker(engines[1], expire_on_commit=False)
    async with fa() as setup:
        user = await make_user(setup)
        h = H(setup, user.id)
        await h.link()
        task = await h.task(T0 + timedelta(hours=2), title="Task")
        outcome = await h.create(
            ReminderSpec(
                TargetRef(ReminderTargetType.TASK, task.id), ReminderKind.TASK, remind_at=T0
            )
        )
        reminder_id = outcome.reminders[0].id
        h.clock.advance(minutes=1)

    def svc(session: AsyncSession) -> ReminderService:
        return ReminderService(
            session, h.settings, user.id, now=h.clock, monotonic=h.clock.monotonic, sleep=_no_sleep
        )

    original = ReminderService._transition

    async def cancel_first(
        self: ReminderService, rid: uuid.UUID, status: ReminderStatus, **values: Any
    ) -> bool:
        if status is ReminderStatus.QUEUED:
            async with fb() as other:
                await svc(other).cancel(rid, commit=True)
        return await original(self, rid, status, **values)

    monkeypatch.setattr(ReminderService, "_transition", cancel_first)
    async with fa() as sa:
        result = await svc(sa).dispatch_due(h.bot, deadline=h.clock.mono + 30, limit=25)
    assert result.materialized == 0
    monkeypatch.setattr(ReminderService, "_transition", original)
    async with fa() as sa:  # the next dispatch's deliver_due finds no orphan
        await svc(sa).dispatch_due(h.bot, deadline=h.clock.mono + 30, limit=25)
    assert h.bot.sent() == []
    async with fa() as check:
        count = await check.scalar(
            select(func.count()).select_from(Notification).where(Notification.user_id == user.id)
        )
        assert count == 0
        assert (
            await check.scalar(select(Reminder.status).where(Reminder.id == reminder_id))
            == ReminderStatus.CANCELLED
        )

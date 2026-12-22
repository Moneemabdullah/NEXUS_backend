"""Mark daily plans for regeneration after their inputs changed.

Called by TaskService, ScheduleItemService, routine imports, monitoring (``observe_sync``)
and ``record_checkin``. It only flags rows; the ``plan_generation`` job (or the next explicit
generate) rebuilds them. Runs inside the caller's transaction: it never commits.

Lock order: every writer of a user's plan rows (this module and ``PlanningService``) first
takes the per-user transaction-level advisory lock ``lock_user_plans`` (PostgreSQL only), so
an agent turn that marked plans dirty and the ``plan_generation`` job serialize instead of
deadlocking on ``schedules`` rows locked in opposite orders.
"""

import uuid
from datetime import date, datetime, timedelta

from sqlalchemy import func, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.schedule import Schedule

_PLAN_LOCK = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")


async def lock_user_plans(
    session: AsyncSession, user_id: uuid.UUID, *, lock_timeout_seconds: float | None = None
) -> None:
    """Take the user's plan lock until the end of the current transaction (re-entrant
    within it). ``lock_timeout_seconds`` (jobs) bounds every lock wait of the transaction
    (``SET LOCAL lock_timeout``) so a job never hangs behind an idle-in-transaction turn;
    it then fails with ``LockNotAvailable`` and retries on the next tick. SQLite has a
    single writer and needs neither."""
    if session.get_bind().dialect.name != "postgresql":
        return
    if lock_timeout_seconds is not None:
        millis = max(1, int(lock_timeout_seconds * 1000))
        await session.execute(text(f"SET LOCAL lock_timeout = '{millis}ms'"))
    await session.execute(_PLAN_LOCK, {"key": f"plan:{user_id}"})


async def mark_plans_dirty(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    from_day: date | None,
    now: datetime,
) -> None:
    """Set ``needs_regeneration`` on the user's plans dated ``from_day`` or later.

    ``from_day=None`` means "from today in any timezone": the UTC date of ``now`` minus one
    day (local dates are never more than one day behind UTC). ``dirty_since`` keeps the
    first time a plan became dirty, so continuous changes cannot postpone regeneration
    forever. Plans that do not exist yet are not created.
    """
    first_day = from_day if from_day is not None else (now.date() - timedelta(days=1))
    await lock_user_plans(session, user_id)
    await session.execute(
        update(Schedule)
        .where(Schedule.user_id == user_id, Schedule.plan_date >= first_day)
        .values(
            needs_regeneration=True,
            dirty_since=func.coalesce(Schedule.dirty_since, now),
        )
        .execution_options(synchronize_session=False)
    )

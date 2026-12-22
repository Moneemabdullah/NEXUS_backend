"""Reminder recompute hook, called when a reminder target changes.

Callers: ScheduleItemService (reschedule, cancel, done), TaskService (due change, done,
cancel), monitoring (changed or cancelled calendar events) and update_calendar_event. The
signature is the contract; it is safe to call unconditionally (a target without reminders
costs one query).
"""

import uuid
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.domain.contracts import TargetRef


async def on_target_changed(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    target: TargetRef,
    *,
    now: datetime,
) -> None:
    """Recompute the scheduled reminders of ``target`` after its time changed, or cancel
    them when it was cancelled or done. Sent reminders are never touched and nothing new is
    created (callers use ``ReminderService.apply_defaults`` for that). Runs inside the
    caller's transaction (flushes, never commits)."""
    from app.reminders.service import ReminderService

    await ReminderService(session, settings, user_id, now=now).recompute_for_target(target)

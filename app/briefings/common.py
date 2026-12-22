"""Helpers shared by the briefing, check-in and report modules.

Time handling: every stored timestamp is UTC; a "day" is a local calendar date in the
user's timezone (profile timezone, else ``DEFAULT_TIMEZONE``).

TaskService and PlanningService are imported directly: a missing or renamed service must
fail loudly at import time (``tests/test_phase6_seams.py`` guards their signatures).
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.logging import get_logger
from app.domain.contracts import PlanningPrefs
from app.integrations.context.deadlines import safe_zone, user_timezone
from app.models import Notification, NotificationType
from app.planning.preferences import load_prefs
from app.planning.service import PlanningService
from app.tasks.service import TaskService

logger = get_logger(__name__)

TASK_SERVICE = TaskService
PLANNING_SERVICE = PlanningService

# Proactive types counted against ``max_proactive_per_day`` (PLAN6 G). Reminders are exempt.
PROACTIVE_TYPES = (
    NotificationType.BRIEFING,
    NotificationType.CHECK_IN,
    NotificationType.CALENDAR_CHANGE,
    NotificationType.ASSIGNMENT,
    NotificationType.EMAIL,
    NotificationType.DEADLINE,
    NotificationType.CONFLICT,
    NotificationType.OVERDUE,
    NotificationType.WEATHER,
    NotificationType.DIGEST,
)

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2066-\u2069]")


def clean_text(value: str | None, limit: int) -> str:
    """One line of untrusted text: control/bidi characters removed, whitespace collapsed,
    truncated with an ellipsis. Not escaped (callers escape for HTML)."""
    if not value:
        return ""
    text = " ".join(_CONTROL.sub(" ", value).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def day_bounds(day: date, zone: ZoneInfo) -> tuple[datetime, datetime]:
    """[start, end) of a local day, in UTC."""
    start = datetime.combine(day, time(0), tzinfo=zone).astimezone(UTC)
    end = datetime.combine(day + timedelta(days=1), time(0), tzinfo=zone).astimezone(UTC)
    return start, end


async def user_zone(
    session: AsyncSession, settings: Settings, user_id: uuid.UUID
) -> tuple[str, ZoneInfo]:
    name = await user_timezone(session, settings, user_id)
    return name, safe_zone(name, settings.default_timezone)


async def load_planning_prefs(
    session: AsyncSession, settings: Settings, user_id: uuid.UUID
) -> PlanningPrefs:
    """The user's planning preferences (the stored row, else the defaults seeded by the
    profile's workday): ``app.planning.preferences.load_prefs``."""
    return await load_prefs(session, settings, user_id)


def in_quiet_hours(local: time, start: time, end: time) -> bool:
    """Quiet hours may cross midnight (23:00 -> 07:00). start == end means none."""
    if start == end:
        return False
    if start < end:
        return start <= local < end
    return local >= start or local < end


def seconds_until_quiet_end(local_now: datetime, end: time) -> float:
    """Seconds from ``local_now`` to the next local ``end`` (at least 60).

    Both instants are converted to UTC before subtracting: Python subtracts two datetimes
    sharing one tzinfo as wall-clock times, which is an hour off across a DST change."""
    target = datetime.combine(local_now.date(), end, tzinfo=local_now.tzinfo)
    if target.astimezone(UTC) <= local_now.astimezone(UTC):
        target = datetime.combine(
            local_now.date() + timedelta(days=1), end, tzinfo=local_now.tzinfo
        )
    return max(60.0, (target.astimezone(UTC) - local_now.astimezone(UTC)).total_seconds())


async def proactive_count(
    session: AsyncSession, user_id: uuid.UUID, start: datetime, end: datetime
) -> int:
    """Proactive notifications created in [start, end) (the user's local day)."""
    count = await session.scalar(
        select(func.count())
        .select_from(Notification)
        .where(
            Notification.user_id == user_id,
            Notification.notification_type.in_(PROACTIVE_TYPES),
            Notification.created_at >= start,
            Notification.created_at < end,
        )
    )
    return int(count or 0)


def build_service[S: (TaskService, PlanningService)](
    spec: type[S],
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    now: Callable[[], datetime],
) -> S:
    """Instantiate a Phase 6 service with the shared ``(session, settings, user_id, *,
    now)`` signature. A signature mismatch raises (``TypeError``): never silently None."""
    return spec(session, settings, user_id, now=now)


def date_key(day: date) -> str:
    return day.strftime("%Y%m%d")


def parse_date_key(value: str) -> date | None:
    try:
        return datetime.strptime(value, "%Y%m%d").date()
    except ValueError:
        return None


def safe_today(now: datetime, tz: str | None) -> date:
    """Local date of ``now`` in ``tz`` (UTC when the zone is invalid)."""
    return aware(now).astimezone(safe_zone(tz, "UTC")).date()

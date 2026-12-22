"""Shared builders for the Phase 6 briefing / check-in / report tests, and tests of the
shared time helpers in ``app.briefings.common``.

Times: Asia/Dhaka is UTC+06:00 with no DST. ``DAY`` is Tuesday 2026-12-22.
"""

from __future__ import annotations

import itertools
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.tools.base import ToolContext
from app.briefings.common import (
    date_key,
    in_quiet_hours,
    parse_date_key,
    safe_today,
    seconds_until_quiet_end,
)
from app.core.config import Settings
from app.domain.contracts import JobContext, PlanOutcome, PlanResult, PlanWarning
from app.integrations.types import (
    CalendarEventItem,
    DailyContext,
    DeadlineItem,
    EmailItem,
    SourceStatus,
)
from app.models import (
    AutomationTrigger,
    DeadlineStatus,
    DeadlineVerification,
    Notification,
    NotificationChannel,
    NotificationStatus,
    NotificationType,
    PlanBlock,
    PlanBlockKind,
    PlanBlockStatus,
    Priority,
    Schedule,
    Task,
    TaskStatus,
    TelegramAccount,
    User,
    UserProfile,
)
from tests.conftest import make_settings
from tests.telegram_fakes import OWNER_TG_ID

TZ = "Asia/Dhaka"
ZONE = ZoneInfo(TZ)
DAY = date(2026, 12, 22)


def local(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=ZONE).astimezone(UTC)


MORNING = local(DAY, 7, 35)
EVENING = local(DAY, 21, 5)


def settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {"default_timezone": TZ, "briefing_ai_summary": False}
    values.update(overrides)
    return make_settings(**values)


# Distinct Telegram user ids per owner (telegram_user_id is unique; random ids could collide).
_TG_IDS = itertools.count(1)


async def make_owner(session: AsyncSession, *, linked: bool = True) -> uuid.UUID:
    user = User(email=f"{uuid.uuid4().hex[:10]}@example.com")
    session.add(user)
    await session.flush()
    session.add(UserProfile(user_id=user.id, timezone=TZ))
    if linked:
        session.add(
            TelegramAccount(
                user_id=user.id,
                telegram_user_id=OWNER_TG_ID + next(_TG_IDS),
                telegram_chat_id=OWNER_TG_ID,
                is_active=True,
                linked_at=MORNING - timedelta(days=30),
            )
        )
    await session.commit()
    return user.id


async def make_task(
    session: AsyncSession,
    user_id: uuid.UUID,
    title: str,
    *,
    due_at: datetime | None = None,
    status: TaskStatus = TaskStatus.TODO,
    priority: Priority = Priority.MEDIUM,
    estimated_minutes: int | None = 60,
) -> Task:
    task = Task(
        user_id=user_id,
        title=title,
        due_at=due_at,
        original_due_at=due_at,
        status=status,
        priority=priority,
        estimated_minutes=estimated_minutes,
    )
    session.add(task)
    await session.flush()
    return task


async def make_plan(
    session: AsyncSession,
    user_id: uuid.UUID,
    day: date,
    blocks: list[tuple[Task, int, int, int]],
    *,
    overload: int = 0,
) -> tuple[Schedule, list[PlanBlock]]:
    """``blocks``: (task, start hour, end hour, minutes)."""
    plan = Schedule(user_id=user_id, plan_date=day, timezone=TZ, overload_minutes=overload)
    session.add(plan)
    await session.flush()
    rows = []
    for position, (task, start_h, end_h, minutes) in enumerate(blocks):
        block = PlanBlock(
            user_id=user_id,
            plan_id=plan.id,
            task_id=task.id,
            kind=PlanBlockKind.TASK,
            status=PlanBlockStatus.PROPOSED,
            starts_at=local(day, start_h),
            ends_at=local(day, end_h),
            planned_minutes=minutes,
            position=position,
        )
        session.add(block)
        rows.append(block)
    await session.flush()
    return plan, rows


async def make_sent_notification(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    kind: str,
    dedupe_key: str,
    refs: list[dict[str, Any]],
    day: date = DAY,
    notification_type: NotificationType = NotificationType.CHECK_IN,
    ref_titles: dict[str, str] | None = None,
) -> Notification:
    row = Notification(
        user_id=user_id,
        channel=NotificationChannel.TELEGRAM,
        notification_type=notification_type,
        title="🌙 Evening check-in",
        message="1. <b>Thing</b> &lt;b&gt;",
        payload={
            "proactive": True,
            "kind": kind,
            "date": day.isoformat(),
            "timezone": TZ,
            "refs": refs,
            "ref_titles": ref_titles or {},
        },
        status=NotificationStatus.SENT,
        dedupe_key=dedupe_key,
        attempts=1,
        sent_at=EVENING,
        provider_message_id="555",
    )
    session.add(row)
    await session.commit()
    return row


def tool_ctx(
    session: AsyncSession, user_id: uuid.UUID, now: datetime, cfg: Settings
) -> ToolContext:
    return ToolContext(session=session, user_id=user_id, settings=cfg, timezone=TZ, now=lambda: now)


def job_ctx(
    session: AsyncSession,
    user_id: uuid.UUID,
    bot: Any,
    cfg: Settings,
    *,
    now: datetime,
    scheduled_for: datetime | None = None,
    run_key: str | None = None,
    force: bool = False,
) -> JobContext:
    return JobContext(
        session=session,
        settings=cfg,
        user_id=user_id,
        bot=bot,
        now=lambda: now,
        monotonic=lambda: 0.0,
        deadline=60.0,
        trigger=AutomationTrigger.MANUAL,
        run_id=uuid.uuid4(),
        scheduled_for=scheduled_for or now,
        run_key=run_key or DAY.isoformat(),
        force=force,
    )


def event(title: str, start_h: int, end_h: int, *, day: date = DAY) -> CalendarEventItem:
    return CalendarEventItem(
        id=uuid.uuid4(), title=title, starts_at=local(day, start_h), ends_at=local(day, end_h)
    )


def fake_context(
    *,
    events: list[CalendarEventItem] | None = None,
    stale: bool = False,
    emails: list[EmailItem] | None = None,
    deadlines: list[DeadlineItem] | None = None,
    notes: list[str] | None = None,
) -> DailyContext:
    sources = [
        SourceStatus(source="google_calendar", freshness="stale" if stale else "fresh"),
        SourceStatus(source="gmail", freshness="error", error_code="auth_failed")
        if stale
        else SourceStatus(source="gmail", freshness="fresh"),
    ]
    default_notes = (
        ["Google Calendar data may be out of date", "Gmail sync failed (auth_failed)"]
        if stale
        else []
    )
    return DailyContext(
        date=DAY,
        timezone=TZ,
        generated_at=MORNING,
        events=events or [],
        deadlines=deadlines or [],
        important_emails=emails or [],
        sources=sources,
        notes=(notes or []) + default_notes,
    )


def deadline(title: str, due: datetime, *, verified: bool = True) -> DeadlineItem:
    return DeadlineItem(
        id=uuid.uuid4(),
        source="google_classroom",
        source_external_id=uuid.uuid4().hex,
        extractor="classroom",
        title=title,
        due_at=due,
        confidence=1.0 if verified else 0.7,
        verification=DeadlineVerification.VERIFIED if verified else DeadlineVerification.INFERRED,
        status=DeadlineStatus.OPEN,
        extracted_at=MORNING,
    )


@dataclass
class FakePlanning:
    """Stands in for WS6's PlanningService: records ``generate`` calls."""

    calls: list[dict[str, Any]] = field(default_factory=list)
    warnings: tuple[PlanWarning, ...] = ()
    fail: bool = False

    def factory(self, *_args: Any, **_kwargs: Any) -> FakePlanning:
        return self

    async def generate(self, **kwargs: Any) -> PlanOutcome:
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("planner exploded")
        result = PlanResult(
            days=(DAY,),
            blocks=(),
            loads=(),
            unscheduled=(),
            warnings=self.warnings,
            requires_confirmation=(),
            inputs_hash="x" * 64,
        )
        return PlanOutcome(plan_ids=(), result=result, changed=True, moved_block_ids=())


def use_planning(monkeypatch: Any, fake: FakePlanning | None) -> None:
    """Route ``build_service(PLANNING_SERVICE, ...)`` to ``fake`` (None: unavailable); other
    services keep their real implementation."""
    import app.briefings.checkin as checkin_module
    import app.briefings.common as common
    import app.briefings.morning as morning_module

    real = common.build_service

    def build(spec: type[Any], *args: Any, **kwargs: Any) -> Any:
        if spec == common.PLANNING_SERVICE:
            return fake
        return real(spec, *args, **kwargs)

    monkeypatch.setattr(morning_module, "build_service", build)
    monkeypatch.setattr(checkin_module, "build_service", build)


# --- tests of app.briefings.common time helpers ------------------------------------------------

NEW_YORK = ZoneInfo("America/New_York")


@pytest.mark.parametrize(
    ("local_now", "end", "hours"),
    [
        # Spring forward (2026-03-08 02:00 -> 03:00): 01:00 EST to 07:00 EDT is 5 h, not 6.
        (datetime(2026, 3, 8, 1, 0, tzinfo=NEW_YORK), time(7, 0), 5.0),
        # Target tomorrow, across the change: 23:00 EST to 07:00 EDT is 7 h, not 8.
        (datetime(2026, 3, 7, 23, 0, tzinfo=NEW_YORK), time(7, 0), 7.0),
        # Fall back (2026-11-01 02:00 -> 01:00): 00:30 EDT to 07:00 EST is 7.5 h, not 6.5.
        (datetime(2026, 11, 1, 0, 30, tzinfo=NEW_YORK), time(7, 0), 7.5),
        (datetime(2026, 10, 31, 23, 0, tzinfo=NEW_YORK), time(7, 0), 9.0),
        # No transition.
        (datetime(2026, 6, 1, 23, 0, tzinfo=NEW_YORK), time(7, 0), 8.0),
    ],
)
def test_seconds_until_quiet_end_across_dst(local_now: datetime, end: time, hours: float) -> None:
    assert seconds_until_quiet_end(local_now, end) == pytest.approx(hours * 3600)


def test_seconds_until_quiet_end_minimum_and_same_time() -> None:
    now = datetime(2026, 6, 1, 6, 59, 30, tzinfo=NEW_YORK)
    assert seconds_until_quiet_end(now, time(7, 0)) == 60.0  # at least a minute
    at_end = datetime(2026, 6, 1, 7, 0, tzinfo=NEW_YORK)
    assert seconds_until_quiet_end(at_end, time(7, 0)) == pytest.approx(24 * 3600)


@pytest.mark.parametrize(
    ("local", "start", "end", "expected"),
    [
        (time(23, 30), time(23, 0), time(7, 0), True),
        (time(6, 59), time(23, 0), time(7, 0), True),
        (time(7, 0), time(23, 0), time(7, 0), False),
        (time(13, 0), time(12, 0), time(14, 0), True),
        (time(14, 0), time(12, 0), time(14, 0), False),
        (time(3, 0), time(8, 0), time(8, 0), False),  # start == end: no quiet hours
    ],
)
def test_in_quiet_hours(local: time, start: time, end: time, expected: bool) -> None:
    assert in_quiet_hours(local, start, end) is expected


def test_date_keys_and_safe_today() -> None:
    assert date_key(DAY) == "20261222"
    assert parse_date_key("20261222") == DAY
    assert parse_date_key("2026-12-22") is None
    late_utc = datetime(2026, 12, 22, 20, 0, tzinfo=UTC)
    assert safe_today(late_utc, TZ) == date(2026, 12, 23)
    assert safe_today(late_utc, "Not/AZone") == date(2026, 12, 22)
    assert safe_today(late_utc.replace(tzinfo=None), TZ) == date(2026, 12, 23)

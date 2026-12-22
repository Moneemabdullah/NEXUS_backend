"""MonitoringService and its job handlers (SQLite and, with $TEST_DATABASE_URL, PostgreSQL).

Covers every PLAN6 section G rule: change detection per source, notify-once dedupe through
external_changes, compatibility with SyncCoordinator's dedupe keys (both directions and its
summaries), quiet hours, the per-run limit with a digest, the daily cap, plan dirtiness and
the reminder hook. No network: SyncCoordinator's services are faked, Telegram is FakeBot.
"""

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, cast

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.domain.contracts import ChangeCandidate, JobContext, TargetRef
from app.integrations.context.deadlines import DeadlineService
from app.integrations.sync import SyncCoordinator, calendar_change_key
from app.integrations.types import (
    SyncReport,
    SyncResult,
    WeatherDay,
    WeatherLocation,
    WeatherReport,
)
from app.models import (
    AutomationTrigger,
    ChangeImportance,
    ChangeKind,
    ChangeNotifyStatus,
    ChangeSource,
    ClassRoutine,
    ClassSlot,
    ExternalChange,
    ExternalRecordType,
    Notification,
    NotificationStatus,
    NotificationType,
    PlanBlock,
    PlanBlockKind,
    PlanningPreferences,
    Priority,
    Reminder,
    ReminderKind,
    ReminderTargetType,
    RoutineStatus,
    Schedule,
    ScheduleItem,
    ScheduleItemKind,
    ScheduleItemStatus,
    Task,
    TaskCategory,
    TaskStatus,
    User,
)
from app.monitoring import jobs
from app.monitoring import service as service_module
from app.monitoring.service import MonitoringService
from app.notifications.service import NotificationDraft, NotificationService
from app.telegram.api import BotApi
from tests.fakes import FIXED_NOW, make_user
from tests.google_fakes import connect_google, google_settings
from tests.telegram_fakes import FakeBot
from tests.test_deadlines import add_coursework, add_email, add_event, add_record, local
from tests.test_sync_coordinator import FakeSyncs, link_telegram

DHAKA_TODAY = date(2026, 12, 22)  # FIXED_NOW is 12:30 in Dhaka


@dataclass
class Clock:
    value: datetime = FIXED_NOW

    def __call__(self) -> datetime:
        return self.value


@dataclass
class Mono:
    value: float = 1000.0

    def __call__(self) -> float:
        return self.value


@pytest.fixture
def settings() -> Settings:
    return google_settings()


@pytest.fixture
async def user(db_session: AsyncSession) -> User:
    return await make_user(db_session)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def bot() -> FakeBot:
    return FakeBot()


def monitor(
    session: AsyncSession, settings: Settings, user: User, clock: Clock, **kw: Any
) -> MonitoringService:
    return MonitoringService(session, settings, user.id, now=clock, monotonic=Mono(), **kw)


async def notify(service: MonitoringService, bot: FakeBot) -> int:
    return await service.notify_pending(cast(BotApi, bot), deadline=1_000_000.0)


def result(
    source: str, *, new: Any = (), changed: Any = (), incremental: bool = True
) -> SyncResult:
    return SyncResult.model_validate(
        {
            "source": source,
            "resource": source,
            "outcome": "succeeded",
            "new_item_ids": list(new),
            "changed_item_ids": list(changed),
            "incremental": incremental,
            "finished_at": FIXED_NOW,
        }
    )


def report(*results: SyncResult, deadlines: Any = ()) -> SyncReport:
    return SyncReport(
        started_at=FIXED_NOW,
        finished_at=FIXED_NOW,
        results=list(results),
        new_deadline_ids=list(deadlines),
    )


async def changes(session: AsyncSession, user: User) -> list[ExternalChange]:
    rows = await session.scalars(
        select(ExternalChange)
        .where(ExternalChange.user_id == user.id)
        .order_by(ExternalChange.observed_at, ExternalChange.entity_key)
        .execution_options(populate_existing=True)
    )
    return list(rows.all())


async def notifications(session: AsyncSession, user: User) -> list[Notification]:
    rows = await session.scalars(
        select(Notification)
        .where(Notification.user_id == user.id)
        .order_by(Notification.scheduled_at, Notification.dedupe_key)
        .execution_options(populate_existing=True)
    )
    return list(rows.all())


async def set_prefs(session: AsyncSession, user: User, **values: Any) -> None:
    session.add(PlanningPreferences(user_id=user.id, **values))
    await session.commit()


async def important_emails(session: AsyncSession, user: User, n: int) -> list[uuid.UUID]:
    ids = []
    for i in range(n):
        row = await add_email(session, user, f"imp{i}", f"Important {i}", important=True)
        ids.append(row.id)
    return ids


# --- calendar ----------------------------------------------------------------------------------


async def test_changed_event_is_recorded_and_notified_once(
    db_session: AsyncSession, settings: Settings, user: User, clock: Clock, bot: FakeBot
) -> None:
    await link_telegram(db_session, user)
    event = await add_event(db_session, user, "e1", "Standup <b>x</b>", local(2026, 12, 23, 10, 0))
    rep = report(result("google_calendar", changed=[event.id]))
    service = monitor(db_session, settings, user, clock)

    rows = await service.observe_sync(rep)
    assert [(r.change_kind, r.importance, r.notify_status) for r in rows] == [
        (ChangeKind.UPDATED, ChangeImportance.NORMAL, ChangeNotifyStatus.PENDING)
    ]
    assert await notify(service, bot) == 1
    [sent] = await notifications(db_session, user)
    # The same key SyncCoordinator uses, so a manual /sync never repeats it.
    assert sent.dedupe_key == calendar_change_key(event)
    assert sent.notification_type == NotificationType.CALENDAR_CHANGE
    assert sent.payload["proactive"] is True and sent.payload["kind"] == "monitor"
    assert sent.payload["refs"] == [{"n": 1, "kind": "event", "id": str(event.id)}]
    assert "Standup &lt;b&gt;x&lt;/b&gt;" in bot.texts[0]

    # Re-observing the same result records nothing and sends nothing.
    assert await service.observe_sync(rep) == []
    assert await notify(service, bot) == 0
    assert len(bot.texts) == 1
    [row] = await changes(db_session, user)
    assert row.notify_status == ChangeNotifyStatus.NOTIFIED and row.notification_id == sent.id


async def test_time_change_soon_is_high_and_cancellation_critical(
    db_session: AsyncSession, settings: Settings, user: User, clock: Clock
) -> None:
    event = await add_event(db_session, user, "e1", "Viva", FIXED_NOW + timedelta(hours=20))
    service = monitor(db_session, settings, user, clock)
    await service.observe_sync(report(result("google_calendar", changed=[event.id])))
    event.starts_at = FIXED_NOW + timedelta(hours=30)
    event.ends_at = FIXED_NOW + timedelta(hours=31)
    await db_session.commit()
    [moved] = await service.observe_sync(report(result("google_calendar", changed=[event.id])))
    assert moved.importance == ChangeImportance.HIGH
    assert moved.summary["time_changed"] == 1

    soon = await add_event(db_session, user, "e2", "Lab", FIXED_NOW + timedelta(hours=1))
    soon.status = "cancelled"
    await db_session.commit()
    [gone] = await service.observe_sync(report(result("google_calendar", changed=[soon.id])))
    assert (gone.change_kind, gone.importance) == (ChangeKind.CANCELLED, ChangeImportance.CRITICAL)


async def test_new_events_of_a_first_full_sync_are_only_recorded(
    db_session: AsyncSession, settings: Settings, user: User, clock: Clock
) -> None:
    first = await add_event(db_session, user, "a", "Old", FIXED_NOW + timedelta(hours=5))
    second = await add_event(db_session, user, "b", "Added", FIXED_NOW + timedelta(hours=6))
    service = monitor(db_session, settings, user, clock)
    [baseline] = await service.observe_sync(
        report(result("google_calendar", new=[first.id], incremental=False))
    )
    assert baseline.notify_status == ChangeNotifyStatus.IGNORED
    [added] = await service.observe_sync(report(result("google_calendar", new=[second.id])))
    assert (added.change_kind, added.notify_status) == (ChangeKind.NEW, ChangeNotifyStatus.PENDING)


async def test_calendar_change_marks_plans_dirty_and_recomputes_reminders(
    db_session: AsyncSession,
    settings: Settings,
    user: User,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[TargetRef] = []

    async def hook(session: Any, s: Any, user_id: Any, target: TargetRef, *, now: Any) -> None:
        calls.append(target)

    monkeypatch.setattr(service_module, "on_target_changed", hook)
    plan = Schedule(user_id=user.id, plan_date=DHAKA_TODAY)
    db_session.add(plan)
    event = await add_event(db_session, user, "e1", "Meeting", FIXED_NOW + timedelta(days=1))
    other = await add_event(db_session, user, "e2", "Other", FIXED_NOW + timedelta(days=2))
    db_session.add(
        Reminder(
            user_id=user.id,
            target_type=ReminderTargetType.CALENDAR_EVENT,
            calendar_event_id=event.id,
            kind=ReminderKind.MEETING,
            remind_at=FIXED_NOW + timedelta(hours=20),
            dedupe_key=f"rem:calendar_event:{event.id}:30",
        )
    )
    await db_session.commit()

    service = monitor(db_session, settings, user, clock)
    await service.observe_sync(report(result("google_calendar", changed=[event.id, other.id])))

    await db_session.refresh(plan)
    assert plan.needs_regeneration is True and plan.dirty_since is not None
    assert calls == [TargetRef(ReminderTargetType.CALENDAR_EVENT, event.id)]


async def test_change_beyond_horizon_does_not_dirty_plans(
    db_session: AsyncSession, settings: Settings, user: User, clock: Clock
) -> None:
    plan = Schedule(user_id=user.id, plan_date=DHAKA_TODAY)
    db_session.add(plan)
    far = await add_event(db_session, user, "far", "Far", FIXED_NOW + timedelta(days=20))
    service = monitor(db_session, settings, user, clock)
    [row] = await service.observe_sync(report(result("google_calendar", changed=[far.id])))
    assert row.importance == ChangeImportance.LOW
    assert row.notify_status == ChangeNotifyStatus.IGNORED
    await db_session.refresh(plan)
    assert plan.needs_regeneration is False


async def test_changed_event_conflicting_with_a_commitment(
    db_session: AsyncSession, settings: Settings, user: User, clock: Clock, bot: FakeBot
) -> None:
    await link_telegram(db_session, user)
    exam = ScheduleItem(
        user_id=user.id,
        kind=ScheduleItemKind.EXAM,
        title="CSE 220 final",
        starts_at=local(2026, 12, 23, 10, 30),
        ends_at=local(2026, 12, 23, 12, 0),
        timezone="Asia/Dhaka",
        status=ScheduleItemStatus.CONFIRMED,
        dedupe_key="exam-1",
    )
    db_session.add(exam)
    event = await add_event(db_session, user, "e1", "Dentist", local(2026, 12, 23, 10, 0))
    service = monitor(db_session, settings, user, clock)
    rows = await service.observe_sync(report(result("google_calendar", changed=[event.id])))
    conflict = next(r for r in rows if r.change_kind == ChangeKind.CONFLICT)
    first, second = sorted((str(exam.id), str(event.id)))
    assert conflict.entity_key == f"pair:{first}:{second}"
    assert conflict.importance == ChangeImportance.HIGH
    assert conflict.source == ChangeSource.SCHEDULE

    await notify(service, bot)
    conflict_note = next(
        n
        for n in await notifications(db_session, user)
        if n.notification_type == NotificationType.CONFLICT
    )
    assert {r["kind"] for r in conflict_note.payload["refs"]} == {"event", "schedule_item"}
    # The hourly scan sees the same pair: no second row, no second message.
    assert await service.scan() == []


# --- SyncCoordinator compatibility -----------------------------------------------------------


async def seed_sources(
    session: AsyncSession, user: User, settings: Settings
) -> tuple[SyncReport, list[uuid.UUID]]:
    work = await add_coursework(
        session, user, "cw1", "Lab report", due_at=FIXED_NOW + timedelta(days=5)
    )
    mail = await add_email(session, user, "m1", "Scholarship interview", important=True)
    await add_email(
        session, user, "m2", "Form submission deadline", snippet="due tomorrow 11:59 PM"
    )
    event = await add_event(session, user, "e1", "Standup", local(2026, 12, 23, 10, 0))
    deadlines = await DeadlineService(session, settings, user.id, now=lambda: FIXED_NOW).refresh()
    rep = report(
        result("google_classroom", new=[work.id]),
        result("gmail", new=[mail.id]),
        result("google_calendar", changed=[event.id]),
        deadlines=deadlines,
    )
    return rep, deadlines


async def test_manual_sync_first_then_monitoring_never_repeats(
    db_session: AsyncSession, settings: Settings, user: User, clock: Clock, bot: FakeBot
) -> None:
    await link_telegram(db_session, user)
    rep, deadlines = await seed_sources(db_session, user, settings)
    coordinator = SyncCoordinator(db_session, settings, user.id, now=clock, bot=bot)
    sent_by_sync = await coordinator._notify(rep.results, deadlines)
    assert sent_by_sync == 4 == len(bot.texts)  # assignment, email, calendar, email deadline

    service = monitor(db_session, settings, user, clock)
    rows = await service.observe_sync(rep)
    assert len(rows) == 4
    assert await notify(service, bot) == 0
    assert len(bot.texts) == 4
    by_key = {n.dedupe_key: n.id for n in await notifications(db_session, user)}
    for row in await changes(db_session, user):
        assert row.notify_status == ChangeNotifyStatus.NOTIFIED
        assert row.notification_id == by_key[MonitoringService.notify_key(row)]


async def test_monitoring_first_then_manual_sync_sends_nothing(
    db_session: AsyncSession, settings: Settings, user: User, clock: Clock, bot: FakeBot
) -> None:
    await link_telegram(db_session, user)
    rep, deadlines = await seed_sources(db_session, user, settings)
    service = monitor(db_session, settings, user, clock)
    await service.observe_sync(rep)
    assert await notify(service, bot) == 4
    keys = sorted(str(n.dedupe_key).split(":")[0] for n in await notifications(db_session, user))
    assert keys == ["assignment", "calendar", "deadline", "email"]

    coordinator = SyncCoordinator(db_session, settings, user.id, now=clock, bot=bot)
    assert await coordinator._notify(rep.results, deadlines) == 0
    assert len(bot.texts) == 4


async def test_monitoring_digest_is_honoured_by_the_sync_path(
    db_session: AsyncSession, user: User, clock: Clock, bot: FakeBot
) -> None:
    settings = google_settings(monitor_max_notifications_per_run=1)
    await link_telegram(db_session, user)
    rep, deadlines = await seed_sources(db_session, user, settings)
    service = monitor(db_session, settings, user, clock)
    await service.observe_sync(rep)
    assert await notify(service, bot) == 2  # one message + one digest of the other three
    digest = next(
        n
        for n in await notifications(db_session, user)
        if n.notification_type == NotificationType.DIGEST
    )
    assert str(digest.dedupe_key).startswith("digest:")
    assert len(digest.payload["covered_dedupe_keys"]) == 3

    coordinator = SyncCoordinator(db_session, settings, user.id, now=clock, bot=bot)
    assert await coordinator._notify(rep.results, deadlines) == 0
    assert len(bot.texts) == 2


async def test_items_covered_by_a_sync_summary_are_not_sent(
    db_session: AsyncSession, settings: Settings, user: User, clock: Clock, bot: FakeBot
) -> None:
    await link_telegram(db_session, user)
    [mail] = await important_emails(db_session, user, 1)
    await NotificationService(db_session, settings, cast(BotApi, bot), clock).notify(
        NotificationDraft(
            user_id=user.id,
            notification_type=NotificationType.SYSTEM,
            title="More updates",
            message="1 more update",
            payload={"covered_dedupe_keys": [f"email:{mail}"]},
            dedupe_key="sync_summary:abc",
        )
    )
    service = monitor(db_session, settings, user, clock)
    await service.observe_sync(report(result("gmail", new=[mail])))
    assert await notify(service, bot) == 0
    [row] = await changes(db_session, user)
    assert row.notify_status == ChangeNotifyStatus.DIGESTED


# --- classroom, gmail, deadlines -------------------------------------------------------------


async def test_classroom_new_work_due_changes_and_announcements(
    db_session: AsyncSession, settings: Settings, user: User, clock: Clock, bot: FakeBot
) -> None:
    await link_telegram(db_session, user)
    service = monitor(db_session, settings, user, clock)
    old = await add_coursework(
        db_session, user, "old", "Essay", due_at=FIXED_NOW + timedelta(days=10)
    )
    new = await add_coursework(
        db_session, user, "new", "Quiz prep", due_at=FIXED_NOW + timedelta(hours=40)
    )
    done = await add_coursework(
        db_session, user, "done", "Done", due_at=FIXED_NOW, submission_state="TURNED_IN"
    )
    quiz = await add_record(
        db_session,
        user,
        ExternalRecordType.ANNOUNCEMENT,
        "an1",
        "Quiz moved",
        summary="SECRET-BODY quiz is moved to Sunday",
        parent="course-1",
        data={"course_name": "CSE 101"},
    )
    chatter = await add_record(
        db_session,
        user,
        ExternalRecordType.ANNOUNCEMENT,
        "an2",
        "Welcome",
        summary="hello",
        parent="course-1",
        data={"course_name": "CSE 101"},
    )

    rows = await service.observe_sync(
        report(
            result(
                "google_classroom",
                new=[new.id, done.id, quiz.id, chatter.id],
                changed=[old.id],
            )
        )
    )
    kinds = {(r.entity_type, r.change_kind, r.importance, r.notify_status) for r in rows}
    assert kinds == {
        ("coursework", ChangeKind.NEW, ChangeImportance.HIGH, ChangeNotifyStatus.PENDING),
        ("coursework", ChangeKind.UPDATED, ChangeImportance.LOW, ChangeNotifyStatus.IGNORED),
        ("announcement", ChangeKind.NEW, ChangeImportance.NORMAL, ChangeNotifyStatus.PENDING),
        ("announcement", ChangeKind.NEW, ChangeImportance.LOW, ChangeNotifyStatus.IGNORED),
    }
    assert await notify(service, bot) == 2
    text = "\n".join(bot.texts)
    assert "SECRET-BODY" not in text and "New announcement" in text and "New assignment" in text

    # The due date moves: one "due date changed" message; the same change again is silent.
    old.due_at = FIXED_NOW + timedelta(days=3)
    await db_session.commit()
    rep = report(result("google_classroom", changed=[old.id]))
    [moved] = await service.observe_sync(rep)
    assert (moved.change_kind, moved.importance) == (ChangeKind.DUE_CHANGED, ChangeImportance.HIGH)
    assert await notify(service, bot) == 1
    assert "Due date changed" in bot.texts[-1]
    assert await service.observe_sync(rep) == []
    assert await notify(service, bot) == 0


async def test_classroom_changes_ensure_assignment_tasks(
    db_session: AsyncSession,
    settings: Settings,
    user: User,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[uuid.UUID] = []

    class FakeTaskService:
        def __init__(self, session: Any, s: Any, user_id: uuid.UUID, *, now: Any) -> None:
            self.user_id = user_id

        async def ensure_assignment_tasks(self, *, commit: bool = False) -> list[uuid.UUID]:
            assert commit is True
            calls.append(self.user_id)
            return []

    import app.monitoring.service as monitoring_module

    monkeypatch.setattr(monitoring_module, "TaskService", FakeTaskService)
    work = await add_coursework(db_session, user, "cw", "Report", due_at=FIXED_NOW)
    service = monitor(db_session, settings, user, clock)
    await service.observe_sync(report(result("google_classroom", new=[work.id])))
    assert calls == [user.id]

    await set_prefs(db_session, user, auto_track_classroom_assignments=False)
    other = await add_coursework(db_session, user, "cw2", "Other", due_at=FIXED_NOW)
    await monitor(db_session, settings, user, clock).observe_sync(
        report(result("google_classroom", new=[other.id]))
    )
    assert calls == [user.id]


async def test_gmail_importance_and_needs_reply(
    db_session: AsyncSession, settings: Settings, user: User, clock: Clock, bot: FakeBot
) -> None:
    await link_telegram(db_session, user)
    important = await add_email(db_session, user, "m1", "Offer letter", important=True)
    reply = await add_email(db_session, user, "m2", "Quick question?", needs_response=True)
    boring = await add_email(db_session, user, "m3", "Newsletter")
    service = monitor(db_session, settings, user, clock)
    rows = await service.observe_sync(
        report(result("gmail", new=[important.id, reply.id, boring.id]))
    )
    assert {(r.entity_id, r.importance, r.notify_status) for r in rows} == {
        (important.id, ChangeImportance.NORMAL, ChangeNotifyStatus.PENDING),
        (reply.id, ChangeImportance.LOW, ChangeNotifyStatus.IGNORED),
    }
    assert await notify(service, bot) == 1
    [sent] = await notifications(db_session, user)
    assert sent.dedupe_key == f"email:{important.id}"
    assert "Newsletter" not in bot.texts[0]


async def test_deadline_of_just_announced_coursework_is_not_repeated(
    db_session: AsyncSession, settings: Settings, user: User, clock: Clock
) -> None:
    work = await add_coursework(
        db_session, user, "cw", "Report", due_at=FIXED_NOW + timedelta(days=2)
    )
    deadlines = await DeadlineService(
        db_session, settings, user.id, now=lambda: FIXED_NOW
    ).refresh()
    assert deadlines
    service = monitor(db_session, settings, user, clock)
    rows = await service.observe_sync(
        report(result("google_classroom", new=[work.id]), deadlines=deadlines)
    )
    assert [r.entity_type for r in rows] == ["coursework"]


# --- rate limiting ---------------------------------------------------------------------------


async def test_quiet_hours_hold_everything_below_critical(
    db_session: AsyncSession, settings: Settings, user: User, bot: FakeBot
) -> None:
    clock = Clock(local(2026, 12, 22, 23, 30))
    await link_telegram(db_session, user)
    normal = await add_event(db_session, user, "n", "Standup", local(2026, 12, 23, 10, 0))
    urgent = await add_event(
        db_session, user, "u", "Night shift", local(2026, 12, 23, 0, 30), status="cancelled"
    )
    service = monitor(db_session, settings, user, clock)
    await service.observe_sync(report(result("google_calendar", changed=[normal.id, urgent.id])))

    assert await notify(service, bot) == 1
    assert "Event cancelled" in bot.texts[0]
    statuses = {r.entity_id: r.notify_status for r in await changes(db_session, user)}
    assert statuses == {
        normal.id: ChangeNotifyStatus.PENDING,
        urgent.id: ChangeNotifyStatus.NOTIFIED,
    }

    clock.value = local(2026, 12, 23, 6, 59)
    assert await notify(service, bot) == 0
    clock.value = local(2026, 12, 23, 7, 0)  # the first run after quiet hours delivers it
    assert await notify(service, bot) == 1
    assert "Standup" in bot.texts[-1]


async def test_per_run_limit_sends_a_single_digest(
    db_session: AsyncSession, settings: Settings, user: User, clock: Clock, bot: FakeBot
) -> None:
    await link_telegram(db_session, user)
    ids = await important_emails(db_session, user, 8)
    service = monitor(db_session, settings, user, clock)
    await service.observe_sync(report(result("gmail", new=ids)))

    assert await notify(service, bot) == 6  # 5 individual (MONITOR_MAX_...=5) + 1 digest
    sent = await notifications(db_session, user)
    digest = [n for n in sent if n.notification_type == NotificationType.DIGEST]
    assert len(sent) == 6 and len(digest) == 1
    assert len(digest[0].payload["covered_dedupe_keys"]) == 3
    assert digest[0].payload["kind"] == "digest" and digest[0].payload["proactive"] is True
    rows = await changes(db_session, user)
    digested = [r for r in rows if r.notify_status == ChangeNotifyStatus.DIGESTED]
    assert len(digested) == 3
    assert all(r.notification_id == digest[0].id and r.digest_key for r in digested)
    assert all(r.notify_status != ChangeNotifyStatus.PENDING for r in rows)

    assert await notify(service, bot) == 0
    assert len(bot.texts) == 6


async def test_daily_cap_suppresses_but_not_critical(
    db_session: AsyncSession, settings: Settings, user: User, clock: Clock, bot: FakeBot
) -> None:
    await link_telegram(db_session, user)
    await set_prefs(db_session, user, max_proactive_per_day=3)
    service = monitor(db_session, settings, user, clock)
    ids = await important_emails(db_session, user, 5)
    await service.observe_sync(report(result("gmail", new=ids)))
    assert await notify(service, bot) == 3  # 2 individual + 1 digest of 3 = the cap
    assert await service.sent_today(clock(), await service.zone()) == 3

    late = await add_email(db_session, user, "late", "Late one", important=True)
    urgent = await add_event(
        db_session, user, "u", "Exam hall", FIXED_NOW + timedelta(hours=1), status="cancelled"
    )
    await service.observe_sync(
        report(result("gmail", new=[late.id]), result("google_calendar", changed=[urgent.id]))
    )
    assert await notify(service, bot) == 1
    assert "Event cancelled" in bot.texts[-1]
    statuses = {r.entity_id: r.notify_status for r in await changes(db_session, user)}
    assert statuses[late.id] == ChangeNotifyStatus.SUPPRESSED
    assert statuses[urgent.id] == ChangeNotifyStatus.NOTIFIED
    # Suppressed changes are shown in the next briefing.
    backlog = await service.pending_for_briefing(DHAKA_TODAY + timedelta(days=1))
    assert [r.entity_id for r in backlog] == [late.id]


async def test_importance_threshold_and_disabled_monitoring(
    db_session: AsyncSession, settings: Settings, user: User, clock: Clock, bot: FakeBot
) -> None:
    await link_telegram(db_session, user)
    await set_prefs(db_session, user, monitoring_min_importance=ChangeImportance.HIGH)
    [mail] = await important_emails(db_session, user, 1)
    service = monitor(db_session, settings, user, clock)
    [row] = await service.observe_sync(report(result("gmail", new=[mail])))
    assert row.notify_status == ChangeNotifyStatus.IGNORED

    prefs = await db_session.scalar(
        select(PlanningPreferences).where(PlanningPreferences.user_id == user.id)
    )
    assert prefs is not None
    prefs.monitoring_enabled = False
    prefs.monitoring_min_importance = ChangeImportance.LOW
    await db_session.commit()
    service = monitor(db_session, settings, user, clock)
    soon = await add_event(db_session, user, "u", "Lab", FIXED_NOW + timedelta(hours=1))
    soon.status = "cancelled"
    await db_session.commit()
    [row] = await service.observe_sync(report(result("google_calendar", changed=[soon.id])))
    assert row.notify_status == ChangeNotifyStatus.IGNORED
    assert await notify(service, bot) == 0 and bot.texts == []


async def test_unlinked_owner_keeps_changes_for_the_briefing(
    db_session: AsyncSession, settings: Settings, user: User, clock: Clock, bot: FakeBot
) -> None:
    [mail] = await important_emails(db_session, user, 1)
    service = monitor(db_session, settings, user, clock)
    await service.observe_sync(report(result("gmail", new=[mail])))
    assert await notify(service, bot) == 0 and bot.texts == []

    [row] = await service.pending_for_briefing(DHAKA_TODAY)
    assert row.notify_status == ChangeNotifyStatus.PENDING
    assert await service.mark_digested([row.id]) == 1
    assert await service.pending_for_briefing(DHAKA_TODAY) == []
    [row] = await changes(db_session, user)
    assert row.notify_status == ChangeNotifyStatus.DIGESTED


async def test_stale_pending_changes_are_suppressed_not_sent(
    db_session: AsyncSession, settings: Settings, user: User, clock: Clock, bot: FakeBot
) -> None:
    [mail] = await important_emails(db_session, user, 1)
    service = monitor(db_session, settings, user, clock)
    await service.observe_sync(report(result("gmail", new=[mail])))
    await link_telegram(db_session, user)
    clock.value = FIXED_NOW + timedelta(hours=25)
    assert await notify(service, bot) == 0
    [row] = await changes(db_session, user)
    assert row.notify_status == ChangeNotifyStatus.SUPPRESSED


async def test_record_is_idempotent_and_user_scoped(
    db_session: AsyncSession, settings: Settings, user: User, clock: Clock
) -> None:
    other = await make_user(db_session)
    candidate = ChangeCandidate(
        source=ChangeSource.TASKS,
        entity_type="task",
        entity_key="k1",
        entity_id=None,
        change_kind=ChangeKind.OVERDUE,
        fingerprint="f1",
        importance=ChangeImportance.NORMAL,
        summary={"title": "x"},
        occurs_at=None,
    )
    mine = monitor(db_session, settings, user, clock)
    assert len(await mine.record([candidate, candidate])) == 1
    assert await mine.record([candidate]) == []
    theirs = MonitoringService(db_session, settings, other.id, now=clock)
    assert len(await theirs.record([candidate])) == 1


# --- scan ---------------------------------------------------------------------------------------


def task(user: User, title: str, due: datetime | None, **kw: Any) -> Task:
    return Task(user_id=user.id, title=title, due_at=due, **kw)


async def test_scan_tasks_conflicts_and_pinned_blocks(
    db_session: AsyncSession, settings: Settings, user: User, clock: Clock, bot: FakeBot
) -> None:
    await link_telegram(db_session, user)
    overdue = task(user, "Overdue report", FIXED_NOW - timedelta(hours=2), priority=Priority.HIGH)
    ancient = task(user, "Ancient", FIXED_NOW - timedelta(days=30))
    soon = task(
        user,
        "Urgent slides",
        FIXED_NOW + timedelta(hours=5),
        priority=Priority.URGENT,
        progress_percent=20,
    )
    relaxed = task(user, "Relaxed", FIXED_NOW + timedelta(hours=5), priority=Priority.LOW)
    finished = task(
        user,
        "Done",
        FIXED_NOW - timedelta(hours=1),
        priority=Priority.HIGH,
        status=TaskStatus.DONE,
    )
    pinned_task = task(user, "Pinned study", None)
    db_session.add_all([overdue, ancient, soon, relaxed, finished, pinned_task])
    # Wednesday 23 Dec: event 10:00-11:00 overlaps a confirmed class slot 10:30-11:30.
    event = await add_event(db_session, user, "e1", "Club meeting", local(2026, 12, 23, 10, 0))
    routine = ClassRoutine(
        user_id=user.id, name="Spring", timezone="Asia/Dhaka", status=RoutineStatus.ACTIVE
    )
    db_session.add(routine)
    await db_session.flush()
    slot = ClassSlot(
        routine_id=routine.id,
        user_id=user.id,
        weekday=2,
        start_time=time(10, 30),
        end_time=time(11, 30),
        course_code="CSE 220",
        dedupe_key="slot-1",
    )
    plan = Schedule(user_id=user.id, plan_date=date(2026, 12, 24))
    db_session.add_all([slot, plan])
    await db_session.flush()
    block = PlanBlock(
        user_id=user.id,
        plan_id=plan.id,
        task_id=pinned_task.id,
        kind=PlanBlockKind.TASK,
        starts_at=local(2026, 12, 24, 15, 0),
        ends_at=local(2026, 12, 24, 16, 0),
        planned_minutes=60,
        position=0,
        pinned=True,
    )
    meeting = await add_event(db_session, user, "e2", "Advisor", local(2026, 12, 24, 15, 30))
    db_session.add(block)
    await db_session.commit()

    service = monitor(db_session, settings, user, clock)
    rows = await service.scan()
    found = {(r.change_kind, r.entity_key) for r in rows}
    assert (ChangeKind.OVERDUE, str(overdue.id)) in found
    assert (ChangeKind.DUE_SOON, str(soon.id)) in found
    pair = "pair:" + ":".join(sorted((str(event.id), str(slot.id))))
    pinned_pair = "pair:" + ":".join(sorted((str(block.id), str(meeting.id))))
    assert (ChangeKind.CONFLICT, pair) in found
    assert (ChangeKind.CONFLICT, pinned_pair) in found
    assert len(rows) == 4  # ancient, relaxed, finished and the template-free rest: nothing
    importance = {r.entity_key: r.importance for r in rows}
    assert importance[str(overdue.id)] == ChangeImportance.HIGH
    assert importance[pair] == ChangeImportance.HIGH
    pinned_row = next(r for r in rows if r.entity_key == pinned_pair)
    assert pinned_row.source == ChangeSource.PLAN

    assert await notify(service, bot) == 4
    types_sent = sorted(n.notification_type.value for n in await notifications(db_session, user))
    assert types_sent == ["conflict", "conflict", "deadline", "overdue"]

    # The hourly scan again: nothing new, nothing re-sent.
    assert await service.scan() == []
    assert await notify(service, bot) == 0
    # A new due date is a new overdue occurrence.
    overdue.due_at = FIXED_NOW - timedelta(hours=1)
    await db_session.commit()
    [again] = await service.scan()
    assert again.entity_key == str(overdue.id)


# --- weather -----------------------------------------------------------------------------------


@dataclass
class FakeWeather:
    probabilities: dict[date, int | None] = field(default_factory=dict)
    calls: int = 0

    async def forecast(self, *, location: str | None = None, days: int = 7) -> WeatherReport:
        self.calls += 1
        return WeatherReport(
            location=WeatherLocation(
                name="Dhaka", latitude=23.8, longitude=90.4, timezone="Asia/Dhaka"
            ),
            daily=[
                WeatherDay(date=d, precipitation_probability_max=p)
                for d, p in sorted(self.probabilities.items())
            ],
            fetched_at=FIXED_NOW,
        )


async def test_weather_change_for_outdoor_plans(
    db_session: AsyncSession, settings: Settings, user: User, clock: Clock, bot: FakeBot
) -> None:
    await link_telegram(db_session, user)
    tomorrow = DHAKA_TODAY + timedelta(days=1)
    db_session.add(
        task(
            user,
            "Football practice",
            local(2026, 12, 23, 17, 0),
            category=TaskCategory.OUTDOOR,
        )
    )
    await db_session.commit()
    weather = FakeWeather({DHAKA_TODAY: 90, tomorrow: 65})
    service = monitor(db_session, settings, user, clock, weather=cast(Any, weather))

    [row] = await service.observe_weather()  # today has no outdoor plan: no change
    assert row.entity_key == f"weather:{tomorrow.isoformat()}"
    assert (row.change_kind, row.importance) == (ChangeKind.WEATHER_CHANGE, ChangeImportance.NORMAL)
    assert await notify(service, bot) == 1
    assert "65% chance of rain" in bot.texts[0] and "Football practice" in bot.texts[0]

    assert await service.observe_weather() == []  # same bucket
    weather.probabilities[tomorrow] = 70
    assert await service.observe_weather() == []  # same bucket (60-79)
    weather.probabilities[tomorrow] = 85
    [higher] = await service.observe_weather()
    assert higher.importance == ChangeImportance.HIGH
    weather.probabilities[tomorrow] = 62
    assert await service.observe_weather() == []  # a drop is not news
    weather.probabilities[tomorrow] = 20
    assert await service.observe_weather() == []


async def test_weather_needs_a_location_and_outdoor_keywords(
    db_session: AsyncSession, user: User, clock: Clock
) -> None:
    no_location = google_settings(weather_default_location=None)
    weather = FakeWeather({DHAKA_TODAY: 95})
    service = monitor(db_session, no_location, user, clock, weather=cast(Any, weather))
    assert await service.observe_weather() == [] and weather.calls == 0

    settings = google_settings()
    await add_event(db_session, user, "lec", "Lecture", local(2026, 12, 22, 15, 0))
    service = monitor(db_session, settings, user, clock, weather=cast(Any, weather))
    assert await service.observe_weather() == []
    await add_event(db_session, user, "hike", "Hike", local(2026, 12, 22, 16, 0))
    [row] = await service.observe_weather()
    assert row.summary["item_1"] == "Hike"


# --- jobs ---------------------------------------------------------------------------------------


def job_context(
    session: AsyncSession, settings: Settings, user: User, bot: FakeBot, clock: Clock
) -> JobContext:
    mono = Mono()
    return JobContext(
        session=session,
        settings=settings,
        user_id=user.id,
        bot=cast(BotApi, bot),
        now=clock,
        monotonic=mono,
        deadline=mono.value + 25,
        trigger=AutomationTrigger.MANUAL,
        run_id=uuid.uuid4(),
        scheduled_for=FIXED_NOW,
        run_key=None,
    )


async def test_run_google_sync_observes_and_notifies_once(
    db_session: AsyncSession,
    settings: Settings,
    user: User,
    clock: Clock,
    bot: FakeBot,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fakes = FakeSyncs(db_session)
    fakes.install(monkeypatch)
    await connect_google(db_session, user, settings)
    await link_telegram(db_session, user)
    event = await add_event(db_session, user, "e1", "Standup", local(2026, 12, 23, 10, 0))
    fakes.changed_ids = {"calendar": [event.id]}
    ctx = job_context(db_session, settings, user, bot, clock)

    outcome = await jobs.run_google_sync(ctx)
    assert outcome.status == "succeeded" and outcome.items == 1
    assert outcome.details["notifications_sent"] == 1
    assert fakes.calls == ["calendar", "classroom", "gmail"]
    assert fakes.deadlines[0] <= ctx.deadline - jobs.SYNC_RESERVE_SECONDS
    [sent] = await notifications(db_session, user)
    assert sent.dedupe_key == calendar_change_key(event)

    again = await jobs.run_google_sync(ctx)
    assert again.status == "succeeded" and again.items == 0
    assert len(bot.texts) == 1


async def test_run_google_sync_skips_without_google(
    db_session: AsyncSession, settings: Settings, user: User, clock: Clock, bot: FakeBot
) -> None:
    outcome = await jobs.run_google_sync(job_context(db_session, settings, user, bot, clock))
    assert (outcome.status, outcome.error_code) == ("skipped", "not_connected")


async def test_run_google_sync_skips_without_budget(
    db_session: AsyncSession, settings: Settings, user: User, clock: Clock, bot: FakeBot
) -> None:
    await connect_google(db_session, user, settings)
    ctx = job_context(db_session, settings, user, bot, clock)
    short = JobContext(**{**{f: getattr(ctx, f) for f in ctx.__slots__}, "deadline": 1005.0})
    outcome = await jobs.run_google_sync(short)
    assert (outcome.status, outcome.error_code) == ("skipped", "budget_exhausted")


async def test_run_scan_and_run_weather(
    db_session: AsyncSession, user: User, clock: Clock, bot: FakeBot
) -> None:
    await link_telegram(db_session, user)
    db_session.add(task(user, "Late", FIXED_NOW - timedelta(hours=3), priority=Priority.URGENT))
    await db_session.commit()
    settings = google_settings(weather_default_location=None)
    ctx = job_context(db_session, settings, user, bot, clock)
    scan = await jobs.run_scan(ctx)
    assert (scan.status, scan.items, scan.details["notifications_sent"]) == ("succeeded", 1, 1)
    weather = await jobs.run_weather(ctx)
    assert (weather.status, weather.error_code) == ("skipped", "no_location")


# --- PostgreSQL concurrency (PLAN6 K.7) --------------------------------------------------------


async def test_concurrent_inserts_give_one_row_and_one_notification(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings, clock: Clock
) -> None:
    async with session_factory() as setup:
        if setup.get_bind().dialect.name != "postgresql":
            pytest.skip("needs PostgreSQL (separate connections)")
        user = await make_user(setup)
        await link_telegram(setup, user)
    candidate = ChangeCandidate(
        source=ChangeSource.TASKS,
        entity_type="task",
        entity_key=str(uuid.uuid4()),
        entity_id=None,
        change_kind=ChangeKind.OVERDUE,
        fingerprint="due-1",
        importance=ChangeImportance.HIGH,
        summary={"title": "Report", "due": "Tue 22 Dec 10:00"},
        occurs_at=None,
    )
    bot = FakeBot()
    async with session_factory() as a, session_factory() as b:
        first = MonitoringService(a, settings, user.id, now=clock)
        second = MonitoringService(b, settings, user.id, now=clock)
        inserted_a = await first.record([candidate], commit=False)
        # B's insert waits on A's uncommitted row, then does nothing.
        pending_b = asyncio.create_task(second.record([candidate]))
        await asyncio.sleep(0.3)
        assert not pending_b.done()
        await a.commit()
        inserted_b = await pending_b
        assert len(inserted_a) == 1 and inserted_b == []

        both = await asyncio.gather(
            first.notify_pending(cast(BotApi, bot), deadline=float("inf")),
            second.notify_pending(cast(BotApi, bot), deadline=float("inf")),
        )
        assert sum(both) == 1

    async with session_factory() as check:
        rows = await changes(check, user)
        assert len(rows) == 1 and rows[0].notify_status == ChangeNotifyStatus.NOTIFIED
        count = await check.scalar(
            select(func.count()).select_from(Notification).where(Notification.user_id == user.id)
        )
        assert count == 1
        [note] = await notifications(check, user)
        assert note.status == NotificationStatus.SENT and rows[0].notification_id == note.id
    assert len(bot.texts) == 1


async def test_concurrent_digests_never_cover_a_change_twice(
    session_factory: async_sessionmaker[AsyncSession], clock: Clock
) -> None:
    settings = google_settings(monitor_max_notifications_per_run=1)
    async with session_factory() as setup:
        if setup.get_bind().dialect.name != "postgresql":
            pytest.skip("needs PostgreSQL (separate connections)")
        user = await make_user(setup)
        await link_telegram(setup, user)
        ids = await important_emails(setup, user, 4)
        await MonitoringService(setup, settings, user.id, now=clock).observe_sync(
            report(result("gmail", new=ids))
        )
    bot = FakeBot()
    async with session_factory() as a, session_factory() as b:
        await asyncio.gather(
            MonitoringService(a, settings, user.id, now=clock).notify_pending(
                cast(BotApi, bot), deadline=float("inf")
            ),
            MonitoringService(b, settings, user.id, now=clock).notify_pending(
                cast(BotApi, bot), deadline=float("inf")
            ),
        )
    async with session_factory() as check:
        notes = await notifications(check, user)
        covered = [
            k
            for n in notes
            if n.notification_type == NotificationType.DIGEST
            for k in n.payload["covered_dedupe_keys"]
        ]
        individual = [n.dedupe_key for n in notes if n.notification_type != NotificationType.DIGEST]
        assert len(covered) == len(set(covered))
        assert not set(covered) & set(individual)
        assert len(set(covered) | set(individual)) == 4
        assert all(
            r.notify_status != ChangeNotifyStatus.PENDING for r in await changes(check, user)
        )

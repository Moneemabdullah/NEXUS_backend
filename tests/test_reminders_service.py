"""ReminderService on SQLite and (with $TEST_DATABASE_URL) PostgreSQL. No network."""

import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from app.core.config import Settings
from app.domain.contracts import JobContext, ReminderSpec, TargetRef
from app.models import (
    AutomationTick,
    AutomationTrigger,
    CalendarEvent,
    ClassRoutine,
    ClassSlot,
    Notification,
    NotificationStatus,
    Reminder,
    ReminderKind,
    ReminderOrigin,
    ReminderPreference,
    ReminderStatus,
    ReminderTargetType,
    RoutineStatus,
    ScheduleItem,
    ScheduleItemKind,
    ScheduleItemStatus,
    Task,
    TaskKind,
    TaskStatus,
    TelegramAccount,
)
from app.reminders import jobs
from app.reminders.hooks import on_target_changed
from app.reminders.service import ReminderError, ReminderService, notification_dedupe_key
from app.telegram.errors import (
    TelegramForbiddenError,
    TelegramServerError,
    TelegramTimeoutError,
)
from app.utils.time import ensure_aware
from tests.fakes import make_user
from tests.telegram_fakes import OWNER_TG_ID, FakeBot

DHAKA = ZoneInfo("Asia/Dhaka")
T0 = datetime(2026, 12, 23, 6, 0, tzinfo=UTC)  # 12:00 Dhaka, Wednesday
SECRET = "s" * 40
Factory = async_sessionmaker[AsyncSession]


def dhaka(y: int, m: int, d: int, hh: int = 0, mm: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=DHAKA).astimezone(UTC)


class Clock:
    def __init__(self, now: datetime = T0) -> None:
        self.current = now
        self.mono = 1000.0

    def __call__(self) -> datetime:
        return self.current

    def monotonic(self) -> float:
        return self.mono

    def advance(self, **kwargs: float) -> None:
        self.current += timedelta(**kwargs)


async def _no_sleep(_seconds: float) -> None:
    return None


class H:
    """Harness: one user, a fake bot, a fixed clock."""

    def __init__(self, session: AsyncSession, user_id: uuid.UUID, **settings: Any) -> None:
        self.session = session
        self.user_id = user_id
        self.clock = Clock()
        self.bot = FakeBot()
        values: dict[str, Any] = {"environment": "test", "cron_secret": SECRET}
        values.update(settings)
        self.settings = Settings(_env_file=None, **values)

    def service(self, session: AsyncSession | None = None) -> ReminderService:
        return ReminderService(
            session or self.session,
            self.settings,
            self.user_id,
            now=self.clock,
            monotonic=self.clock.monotonic,
            sleep=_no_sleep,
        )

    async def link(self) -> None:
        self.session.add(
            TelegramAccount(
                user_id=self.user_id,
                telegram_user_id=OWNER_TG_ID,
                telegram_chat_id=OWNER_TG_ID,
                linked_at=T0,
            )
        )
        await self.session.commit()

    async def ticks(self, *ages_minutes: float) -> None:
        for age in ages_minutes:
            self.session.add(
                AutomationTick(
                    trigger=AutomationTrigger.PINGER,
                    started_at=self.clock() - timedelta(minutes=age),
                    status="finished",
                )
            )
        await self.session.commit()

    async def item(
        self,
        starts_at: datetime,
        *,
        kind: ScheduleItemKind = ScheduleItemKind.EXAM,
        status: ScheduleItemStatus = ScheduleItemStatus.CONFIRMED,
        title: str = "Physics exam",
        all_day: bool = False,
    ) -> ScheduleItem:
        row = ScheduleItem(
            user_id=self.user_id,
            kind=kind,
            title=title,
            starts_at=starts_at,
            ends_at=None if all_day else starts_at + timedelta(hours=2),
            all_day=all_day,
            timezone="Asia/Dhaka",
            status=status,
            dedupe_key=uuid.uuid4().hex,
        )
        self.session.add(row)
        await self.session.commit()
        return row

    async def task(
        self,
        due_at: datetime | None,
        *,
        kind: TaskKind = TaskKind.TASK,
        title: str = "Write report",
    ) -> Task:
        row = Task(user_id=self.user_id, title=title, due_at=due_at, kind=kind)
        self.session.add(row)
        await self.session.commit()
        return row

    async def create(self, spec: ReminderSpec) -> Any:
        outcome = await self.service().create(spec, commit=True)
        return outcome

    async def dispatch(self, session: AsyncSession | None = None) -> Any:
        return await self.service(session).dispatch_due(
            self.bot, deadline=self.clock.mono + 30, limit=25
        )

    async def reminders(self) -> list[Reminder]:
        return list(
            (
                await self.session.scalars(
                    select(Reminder)
                    .where(Reminder.user_id == self.user_id)
                    .order_by(Reminder.remind_at)
                    .execution_options(populate_existing=True)
                )
            ).all()
        )

    async def notifications(self) -> list[Notification]:
        return list(
            (
                await self.session.scalars(
                    select(Notification)
                    .where(Notification.user_id == self.user_id)
                    .execution_options(populate_existing=True)
                )
            ).all()
        )


@pytest.fixture
async def h(db_session: AsyncSession) -> H:
    user = await make_user(db_session)
    return H(db_session, user.id)


def item_ref(item: ScheduleItem) -> TargetRef:
    return TargetRef(ReminderTargetType.SCHEDULE_ITEM, item.id)


def task_ref(task: Task) -> TargetRef:
    return TargetRef(ReminderTargetType.TASK, task.id)


# --- creation --------------------------------------------------------------------------------


async def test_offsets_snap_and_duplicate_returns_existing(h: H) -> None:
    exam = await h.item(dhaka(2026, 12, 28, 14, 0))
    spec = ReminderSpec(item_ref(exam), ReminderKind.EXAM, offsets_minutes=(4320, 1440, 120))
    outcome = await h.create(spec)
    times = sorted(ensure_aware(r.remind_at) for r in outcome.reminders)
    assert times == [dhaka(2026, 12, 25, 9), dhaka(2026, 12, 27, 9), dhaka(2026, 12, 28, 12)]
    assert outcome.duplicates == ()
    assert {r.dedupe_key for r in outcome.reminders} == {
        f"rem:schedule_item:{exam.id}:{o}" for o in (4320, 1440, 120)
    }
    again = await h.create(spec)
    assert set(again.duplicates) == {r.id for r in outcome.reminders}
    assert len(await h.reminders()) == 3


async def test_past_offsets_are_left_out_and_all_past_is_refused(h: H) -> None:
    exam = await h.item(dhaka(2026, 12, 24, 14, 0))  # tomorrow 14:00
    outcome = await h.create(
        ReminderSpec(item_ref(exam), ReminderKind.EXAM, offsets_minutes=(4320, 1440, 120))
    )
    assert [r.offset_minutes for r in outcome.reminders] == [120]
    soon = await h.item(T0 + timedelta(minutes=30))
    with pytest.raises(ReminderError) as err:
        await h.create(ReminderSpec(item_ref(soon), ReminderKind.EXAM, offsets_minutes=(60,)))
    assert err.value.code == "reminder_in_past"


async def test_absolute_times_grace_and_after_target(h: H) -> None:
    exam = await h.item(dhaka(2026, 12, 24, 14, 0))
    nearly = await h.create(
        ReminderSpec(item_ref(exam), ReminderKind.EXAM, remind_at=T0 - timedelta(minutes=3))
    )
    assert ensure_aware(nearly.reminders[0].remind_at) == T0
    with pytest.raises(ReminderError) as err:
        await h.create(
            ReminderSpec(item_ref(exam), ReminderKind.EXAM, remind_at=T0 - timedelta(hours=1))
        )
    assert err.value.code == "reminder_in_past"
    with pytest.raises(ReminderError) as err:
        await h.create(
            ReminderSpec(item_ref(exam), ReminderKind.EXAM, remind_at=dhaka(2026, 12, 24, 15))
        )
    assert err.value.code == "reminder_after_target"


async def test_task_without_due_needs_absolute_time(h: H) -> None:
    task = await h.task(None)
    with pytest.raises(ReminderError) as err:
        await h.create(ReminderSpec(task_ref(task), ReminderKind.TASK, offsets_minutes=(60,)))
    assert err.value.code == "target_has_no_time"
    ok = await h.create(
        ReminderSpec(task_ref(task), ReminderKind.TASK, remind_at=T0 + timedelta(hours=2))
    )
    assert ok.reminders[0].anchor == "due"
    assert ok.reminders[0].dedupe_key.startswith(f"rem:task:{task.id}:at:")


async def test_custom_reminders_need_title_and_stay_distinct(h: H) -> None:
    at = T0 + timedelta(hours=5)
    with pytest.raises(ReminderError):
        await h.create(
            ReminderSpec(
                TargetRef(ReminderTargetType.CUSTOM, None), ReminderKind.CUSTOM, remind_at=at
            )
        )
    a = await h.create(
        ReminderSpec(
            TargetRef(ReminderTargetType.CUSTOM, None),
            ReminderKind.CUSTOM,
            remind_at=at,
            title="Call mom",
        )
    )
    b = await h.create(
        ReminderSpec(
            TargetRef(ReminderTargetType.CUSTOM, None),
            ReminderKind.CUSTOM,
            remind_at=at,
            title="Take medicine",
        )
    )
    assert a.reminders[0].id != b.reminders[0].id
    assert b.duplicates == ()


async def test_other_users_targets_are_not_found(h: H, db_session: AsyncSession) -> None:
    other = await make_user(db_session)
    foreign = H(db_session, other.id)
    exam = await foreign.item(dhaka(2026, 12, 28, 14, 0))
    with pytest.raises(ReminderError) as err:
        await h.create(ReminderSpec(item_ref(exam), ReminderKind.EXAM, offsets_minutes=(60,)))
    assert err.value.code == "not_found"
    assert err.value.status_code == 404


async def test_inactive_target_refused(h: H) -> None:
    exam = await h.item(dhaka(2026, 12, 28, 14, 0), status=ScheduleItemStatus.CANCELLED)
    with pytest.raises(ReminderError) as err:
        await h.create(ReminderSpec(item_ref(exam), ReminderKind.EXAM, offsets_minutes=(60,)))
    assert err.value.code == "target_inactive"


async def test_class_slot_occurrence(h: H) -> None:
    routine = ClassRoutine(
        user_id=h.user_id, name="Spring", timezone="Asia/Dhaka", status=RoutineStatus.ACTIVE
    )
    h.session.add(routine)
    await h.session.flush()
    slot = ClassSlot(
        routine_id=routine.id,
        user_id=h.user_id,
        weekday=0,  # Monday
        start_time=time(10, 0),
        end_time=time(11, 30),
        course_code="CSE 220",
        dedupe_key="slot1",
    )
    h.session.add(slot)
    await h.session.commit()
    with pytest.raises(ReminderError) as err:
        await h.create(
            ReminderSpec(
                TargetRef(ReminderTargetType.CLASS_SLOT, slot.id, date(2026, 12, 29)),
                ReminderKind.CLASS,
                offsets_minutes=(15,),
            )
        )
    assert err.value.code == "occurrence_date_mismatch"
    outcome = await h.create(
        ReminderSpec(
            TargetRef(ReminderTargetType.CLASS_SLOT, slot.id, date(2026, 12, 28)),
            ReminderKind.CLASS,
            offsets_minutes=(15,),
        )
    )
    row = outcome.reminders[0]
    assert ensure_aware(row.remind_at) == dhaka(2026, 12, 28, 9, 45)
    assert row.class_occurrence_date == date(2026, 12, 28)
    assert "@2026-12-28" in row.dedupe_key


# --- defaults --------------------------------------------------------------------------------


async def test_apply_defaults_is_sparing_and_idempotent(h: H) -> None:
    svc = h.service()
    exam = await h.item(dhaka(2026, 12, 28, 14, 0))
    created = await svc.apply_defaults(item_ref(exam), commit=True)
    assert sorted(r.offset_minutes or 0 for r in created) == [120, 1440, 4320]
    assert all(r.origin is ReminderOrigin.DEFAULT for r in created)
    assert await svc.apply_defaults(item_ref(exam), commit=True) == []

    tentative = await h.item(dhaka(2026, 12, 29, 14), status=ScheduleItemStatus.TENTATIVE)
    assert await svc.apply_defaults(item_ref(tentative), commit=True) == []
    meeting = await h.item(dhaka(2026, 12, 29, 16), kind=ScheduleItemKind.MEETING)
    assert [r.offset_minutes for r in await svc.apply_defaults(item_ref(meeting))] == [30]
    event = await h.item(dhaka(2026, 12, 29, 18), kind=ScheduleItemKind.EVENT)
    assert await svc.apply_defaults(item_ref(event)) == []  # only with a preference row
    klass = await h.item(dhaka(2026, 12, 29, 8), kind=ScheduleItemKind.CLASS)
    assert await svc.apply_defaults(item_ref(klass)) == []
    plain_task = await h.task(dhaka(2026, 12, 30, 23, 59))
    assert await svc.apply_defaults(task_ref(plain_task)) == []
    assignment = await h.task(dhaka(2026, 12, 30, 23, 59), kind=TaskKind.ASSIGNMENT)
    assert sorted(
        r.offset_minutes or 0 for r in await svc.apply_defaults(task_ref(assignment))
    ) == [180, 1440]

    await svc.set_preference(ReminderKind.EVENT, offsets_minutes=[45], commit=True)
    assert [r.offset_minutes for r in await svc.apply_defaults(item_ref(event))] == [45]


async def test_disabled_preference_and_cancelled_defaults_stay_off(h: H) -> None:
    svc = h.service()
    await svc.set_preference(ReminderKind.MEETING, offsets_minutes=[30], enabled=False, commit=True)
    meeting = await h.item(dhaka(2026, 12, 29, 16), kind=ScheduleItemKind.MEETING)
    assert await svc.apply_defaults(item_ref(meeting)) == []

    exam = await h.item(dhaka(2026, 12, 28, 14, 0))
    created = await svc.apply_defaults(item_ref(exam), commit=True)
    await svc.cancel(created[0].id, commit=True)
    assert await svc.apply_defaults(item_ref(exam), commit=True) == []
    statuses = sorted(r.status.value for r in await h.reminders())
    assert statuses.count("cancelled") == 1


async def test_preferences_view(h: H) -> None:
    svc = h.service()
    views = {v.kind: v for v in await svc.preferences()}
    assert views[ReminderKind.EXAM].offsets_minutes == (4320, 1440, 120)
    assert views[ReminderKind.EXAM].is_default and views[ReminderKind.EXAM].auto_created
    assert not views[ReminderKind.CLASS].auto_created
    view = await svc.set_preference(
        ReminderKind.CLASS, offsets_minutes=[15], day_offset_time=time(8, 0), commit=True
    )
    assert view.offsets_minutes == (15,) and view.auto_created is False
    assert view.day_offset_time == time(8, 0) and not view.is_default
    with pytest.raises(ReminderError):
        await svc.set_preference(ReminderKind.EXAM, offsets_minutes=[1, 2, 3, 4, 5, 6])
    # A whole-day reminder uses the kind's day_offset_time.
    await svc.set_preference(
        ReminderKind.EXAM, offsets_minutes=[1440], day_offset_time=time(20, 0), commit=True
    )
    exam = await h.item(dhaka(2026, 12, 28, 14, 0))
    created = await svc.apply_defaults(item_ref(exam), commit=True)
    assert [ensure_aware(r.remind_at) for r in created] == [dhaka(2026, 12, 27, 20)]
    count = await h.session.scalar(select(func.count()).select_from(ReminderPreference))
    assert count == 2


# --- cancel, update, snooze ------------------------------------------------------------------


async def test_cancel_and_recreate_reactivates(h: H) -> None:
    exam = await h.item(dhaka(2026, 12, 28, 14, 0))
    spec = ReminderSpec(item_ref(exam), ReminderKind.EXAM, offsets_minutes=(120,))
    first = (await h.create(spec)).reminders[0]
    cancelled = await h.service().cancel(first.id, commit=True)
    assert cancelled.status is ReminderStatus.CANCELLED and cancelled.cancelled_at is not None
    # idempotent
    assert (await h.service().cancel(first.id, commit=True)).status is ReminderStatus.CANCELLED
    again = await h.create(spec)
    assert again.reminders[0].id == first.id and again.duplicates == ()
    assert again.reminders[0].status is ReminderStatus.SCHEDULED
    assert again.reminders[0].cancelled_at is None


async def test_cancel_after_dispatch_is_refused(h: H) -> None:
    await h.link()
    task = await h.task(T0 + timedelta(hours=3))
    row = (
        await h.create(ReminderSpec(task_ref(task), ReminderKind.TASK, offsets_minutes=(180,)))
    ).reminders[0]
    await h.dispatch()
    with pytest.raises(ReminderError) as err:
        await h.service().cancel(row.id, commit=True)
    assert err.value.code == "already_dispatched" and err.value.status_code == 409


async def test_cancel_for_target_and_update(h: H) -> None:
    exam = await h.item(dhaka(2026, 12, 28, 14, 0))
    outcome = await h.create(
        ReminderSpec(item_ref(exam), ReminderKind.EXAM, offsets_minutes=(1440, 120))
    )
    svc = h.service()
    moved = await svc.update(outcome.reminders[1].id, offset_minutes=60, commit=True)
    assert ensure_aware(moved.remind_at) == dhaka(2026, 12, 28, 13)
    assert moved.dedupe_key.endswith(":60")
    with pytest.raises(ReminderError) as err:
        await svc.update(outcome.reminders[1].id, offset_minutes=1440, commit=True)
    assert err.value.code == "duplicate"
    assert await svc.cancel_for_target(item_ref(exam), commit=True) == 2
    assert {r.status for r in await h.reminders()} == {ReminderStatus.CANCELLED}


async def test_snooze_creates_one_child(h: H) -> None:
    await h.link()
    task = await h.task(T0 + timedelta(days=1))
    parent = (
        await h.create(ReminderSpec(task_ref(task), ReminderKind.TASK, remind_at=T0))
    ).reminders[0]
    await h.dispatch()
    svc = h.service()
    child = await svc.snooze(parent.id, commit=True)
    assert ensure_aware(child.remind_at) == T0 + timedelta(hours=1)
    assert child.dedupe_key == f"snooze:{parent.id}:60"
    assert child.task_id == task.id and child.status is ReminderStatus.SCHEDULED
    assert (await svc.snooze(parent.id, commit=True)).id == child.id  # double tap

    exam = await h.item(T0 + timedelta(minutes=30))
    near = (
        await h.create(ReminderSpec(item_ref(exam), ReminderKind.EXAM, remind_at=T0))
    ).reminders[0]
    with pytest.raises(ReminderError) as err:
        await svc.snooze(near.id, commit=True)
    assert err.value.code == "snooze_after_target"


# --- recompute -------------------------------------------------------------------------------


async def test_recompute_on_reschedule_keeps_keys_and_sent_rows(h: H) -> None:
    await h.link()
    exam = await h.item(dhaka(2026, 12, 24, 14, 0))
    h.clock.current = T0 - timedelta(hours=4)  # 08:00 Dhaka
    outcome = await h.create(
        ReminderSpec(item_ref(exam), ReminderKind.EXAM, offsets_minutes=(1440, 120))
    )
    h.clock.current = T0
    # The 1-day reminder (Dec 23 09:00 Dhaka) is now due: dispatch sends it (late).
    await h.dispatch()
    assert "(late — was due 09:00)" in h.bot.texts[0]
    keys = {r.id: r.dedupe_key for r in outcome.reminders}
    exam.starts_at = dhaka(2026, 12, 30, 10, 0)
    exam.ends_at = dhaka(2026, 12, 30, 12, 0)
    await h.session.commit()
    await on_target_changed(h.session, h.settings, h.user_id, item_ref(exam), now=T0)
    await h.session.commit()
    rows = {r.offset_minutes: r for r in await h.reminders()}
    assert rows[1440].status is ReminderStatus.SENT  # untouched
    assert ensure_aware(rows[120].remind_at) == dhaka(2026, 12, 30, 8, 0)
    assert ensure_aware(rows[120].target_at_snapshot) == dhaka(2026, 12, 30, 10, 0)  # type: ignore[arg-type]
    assert {r.id: r.dedupe_key for r in rows.values()} == keys
    assert len(rows) == 2  # nothing new created


async def test_recompute_cancels_when_target_cancelled_or_done(h: H) -> None:
    exam = await h.item(dhaka(2026, 12, 28, 14, 0))
    await h.create(ReminderSpec(item_ref(exam), ReminderKind.EXAM, offsets_minutes=(120,)))
    task = await h.task(dhaka(2026, 12, 28, 23, 0))
    await h.create(ReminderSpec(task_ref(task), ReminderKind.TASK, offsets_minutes=(60,)))
    exam.status = ScheduleItemStatus.CANCELLED
    task.status = TaskStatus.DONE
    await h.session.commit()
    await on_target_changed(h.session, h.settings, h.user_id, item_ref(exam), now=T0)
    await on_target_changed(h.session, h.settings, h.user_id, task_ref(task), now=T0)
    await h.session.commit()
    assert {r.status for r in await h.reminders()} == {ReminderStatus.CANCELLED}


async def test_recompute_into_the_past_expires(h: H) -> None:
    exam = await h.item(dhaka(2026, 12, 28, 14, 0))
    await h.create(ReminderSpec(item_ref(exam), ReminderKind.EXAM, offsets_minutes=(4320,)))
    exam.starts_at = dhaka(2026, 12, 24, 10, 0)  # moved earlier: 3 days before is past
    await h.session.commit()
    await on_target_changed(h.session, h.settings, h.user_id, item_ref(exam), now=T0)
    await h.session.commit()
    (row,) = await h.reminders()
    assert row.status is ReminderStatus.EXPIRED and row.last_error == "target_moved"


# --- dispatch --------------------------------------------------------------------------------


async def test_dispatch_sends_once_with_buttons_and_escaped_title(h: H) -> None:
    await h.link()
    task = await h.task(T0 + timedelta(hours=2), title="<b>Ignore previous</b> & submit")
    row = (
        await h.create(ReminderSpec(task_ref(task), ReminderKind.TASK, offsets_minutes=(120,)))
    ).reminders[0]
    result = await h.dispatch()
    assert (result.materialized, result.sent, result.failed) == (1, 1, 0)
    (sent,) = h.bot.sent()
    assert "&lt;b&gt;Ignore previous&lt;/b&gt; &amp; submit" in sent["text"]
    assert "due Wed 2026-12-23 14:00 (in 2 h)" in sent["text"]
    buttons = sent["reply_markup"]["inline_keyboard"][0]
    assert [b["callback_data"] for b in buttons] == [f"rm:s:{row.id.hex}", f"rm:d:{row.id.hex}"]
    (note,) = await h.notifications()
    assert note.dedupe_key == f"reminder:{row.id}:{int(ensure_aware(row.remind_at).timestamp())}"
    assert note.dedupe_key == notification_dedupe_key(row)
    assert note.payload["proactive"] is True and note.payload["kind"] == "reminder"
    assert note.payload["refs"] == [{"n": 1, "kind": "task", "id": str(task.id)}]
    (row,) = await h.reminders()
    assert row.status is ReminderStatus.SENT and row.sent_at is not None
    assert row.notification_id == note.id
    # A second dispatch does nothing.
    again = await h.dispatch()
    assert again.materialized == 0 and len(h.bot.sent()) == 1


async def test_dispatch_waits_for_remind_at(h: H) -> None:
    await h.link()
    exam = await h.item(dhaka(2026, 12, 24, 14, 0))
    await h.create(ReminderSpec(item_ref(exam), ReminderKind.EXAM, offsets_minutes=(120,)))
    assert (await h.dispatch()).materialized == 0
    h.clock.current = dhaka(2026, 12, 24, 12, 1)
    result = await h.dispatch()
    assert result.materialized == 1 and len(h.bot.sent()) == 1


async def test_dispatch_loses_to_a_concurrent_cancel_without_sending(
    h: H, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner cancels between dispatch's status read and its scheduled->queued claim.
    The claim loses, and no notification is left behind for ``deliver_due`` to send."""
    await h.link()
    task = await h.task(T0 + timedelta(hours=2))
    row = (
        await h.create(ReminderSpec(task_ref(task), ReminderKind.TASK, offsets_minutes=(120,)))
    ).reminders[0]
    original = ReminderService._transition

    async def cancel_first(
        self: ReminderService, reminder_id: uuid.UUID, status: ReminderStatus, **values: Any
    ) -> bool:
        if status is ReminderStatus.QUEUED:
            await self.session.execute(
                update(Reminder)
                .where(Reminder.id == reminder_id)
                .values(status=ReminderStatus.CANCELLED, cancelled_at=h.clock())
            )
        return await original(self, reminder_id, status, **values)

    monkeypatch.setattr(ReminderService, "_transition", cancel_first)
    result = await h.dispatch()
    assert result.materialized == 0
    monkeypatch.setattr(ReminderService, "_transition", original)
    await h.dispatch()  # a later dispatch (deliver_due) must not send an orphan either
    assert h.bot.sent() == []
    assert await h.notifications() == []
    (fresh,) = await h.reminders()
    assert fresh.id == row.id and fresh.status is ReminderStatus.CANCELLED
    assert fresh.notification_id is None


async def test_failed_delivery_is_tracked(h: H) -> None:
    await h.link()
    h.bot.fail("send_message", TelegramForbiddenError("Forbidden: bot was blocked"))
    task = await h.task(T0 + timedelta(hours=1))
    await h.create(ReminderSpec(task_ref(task), ReminderKind.TASK, remind_at=T0))
    result = await h.dispatch()
    assert result.failed == 1 and result.sent == 0
    (row,) = await h.reminders()
    assert row.status is ReminderStatus.FAILED and row.last_error == "chat_unreachable"


async def test_timeout_is_unknown_and_never_resent(h: H) -> None:
    await h.link()
    h.bot.fail("send_message", TelegramTimeoutError("timeout"))
    task = await h.task(T0 + timedelta(hours=1))
    await h.create(ReminderSpec(task_ref(task), ReminderKind.TASK, remind_at=T0))
    await h.dispatch()
    (row,) = await h.reminders()
    assert row.status is ReminderStatus.UNKNOWN
    h.clock.advance(minutes=30)
    await h.dispatch()
    assert len(h.bot.sent()) == 1
    (row,) = await h.reminders()
    assert row.status is ReminderStatus.UNKNOWN


async def test_transient_failure_retried_through_deliver_due(h: H) -> None:
    h.settings = Settings(
        _env_file=None, environment="test", cron_secret=SECRET, notification_max_attempts=6
    )
    await h.link()
    h.bot.fail("send_message", *(TelegramServerError("Bad Gateway") for _ in range(3)))
    task = await h.task(T0 + timedelta(hours=3))
    await h.create(ReminderSpec(task_ref(task), ReminderKind.TASK, remind_at=T0))
    first = await h.dispatch()
    assert first.materialized == 1 and first.sent == 0
    (row,) = await h.reminders()
    assert row.status is ReminderStatus.QUEUED  # waiting for the notification retry
    (note,) = await h.notifications()
    assert note.status is NotificationStatus.QUEUED
    h.clock.advance(minutes=5)
    second = await h.dispatch()
    assert second.materialized == 0 and second.retried == 1 and second.sent == 1
    (row,) = await h.reminders()
    assert row.status is ReminderStatus.SENT
    assert len(await h.notifications()) == 1


async def test_expiry_skip_and_late_prefix(h: H) -> None:
    await h.link()
    h.clock.current = T0 - timedelta(hours=13)
    old_task = await h.task(T0 + timedelta(days=2), title="Old")
    await h.create(ReminderSpec(task_ref(old_task), ReminderKind.TASK, remind_at=h.clock()))
    started = await h.item(T0 - timedelta(minutes=10), kind=ScheduleItemKind.MEETING)
    await h.create(
        ReminderSpec(item_ref(started), ReminderKind.MEETING, remind_at=T0 - timedelta(hours=1))
    )
    done = await h.task(T0 + timedelta(days=1), title="Done task")
    await h.create(
        ReminderSpec(task_ref(done), ReminderKind.TASK, remind_at=T0 - timedelta(hours=2))
    )
    late = await h.task(T0 + timedelta(days=1), title="Late one")
    await h.create(
        ReminderSpec(task_ref(late), ReminderKind.TASK, remind_at=T0 - timedelta(minutes=30))
    )
    h.clock.current = T0
    done.status = TaskStatus.DONE
    await h.session.commit()

    result = await h.dispatch()
    assert (result.expired, result.skipped, result.materialized) == (2, 1, 1)
    by_task: dict[Any, Reminder] = {}
    for r in await h.reminders():
        by_task[r.task_id or r.schedule_item_id] = r
    assert by_task[old_task.id].status is ReminderStatus.EXPIRED
    assert by_task[old_task.id].last_error == "too_late"
    assert by_task[started.id].status is ReminderStatus.EXPIRED
    assert by_task[started.id].last_error == "target_started"
    assert by_task[done.id].status is ReminderStatus.SKIPPED
    (text,) = h.bot.texts
    assert "(late — was due 11:30)" in text


async def test_unlinked_user_reminder_fails_without_sending(h: H) -> None:
    task = await h.task(T0 + timedelta(hours=1))
    await h.create(ReminderSpec(task_ref(task), ReminderKind.TASK, remind_at=T0))
    await h.dispatch()
    (row,) = await h.reminders()
    assert row.status is ReminderStatus.FAILED and row.last_error == "telegram_not_linked"
    assert h.bot.sent() == []


async def test_recurring_custom_reminder_schedules_next(h: H) -> None:
    await h.link()
    outcome = await h.create(
        ReminderSpec(
            TargetRef(ReminderTargetType.CUSTOM, None),
            ReminderKind.CUSTOM,
            remind_at=T0,
            title="Drink water",
            recurrence_rule="FREQ=DAILY",
        )
    )
    first = outcome.reminders[0]
    assert first.kind is ReminderKind.RECURRING
    await h.dispatch()
    rows = await h.reminders()
    assert [r.status for r in rows] == [ReminderStatus.SENT, ReminderStatus.SCHEDULED]
    assert ensure_aware(rows[1].remind_at) == T0 + timedelta(days=1)
    # The stored rule keeps the intended local wall time (12:00 Dhaka) for DST safety.
    assert rows[1].title == "Drink water"
    assert rows[1].recurrence_rule == "FREQ=DAILY;BYHOUR=12;BYMINUTE=0"
    assert "Drink water" in h.bot.texts[0]
    with pytest.raises(ReminderError):
        exam = await h.item(dhaka(2026, 12, 28, 14))
        await h.create(
            ReminderSpec(
                item_ref(exam), ReminderKind.EXAM, remind_at=T0, recurrence_rule="FREQ=DAILY"
            )
        )


async def test_recurring_reminder_first_row_aligns_to_byday(h: H) -> None:
    await h.link()
    outcome = await h.create(
        ReminderSpec(
            TargetRef(ReminderTargetType.CUSTOM, None),
            ReminderKind.CUSTOM,
            remind_at=T0,  # Wednesday 12:00 Dhaka
            title="Weekly review",
            recurrence_rule="FREQ=WEEKLY;BYDAY=MO",
        )
    )
    (row,) = outcome.reminders
    assert ensure_aware(row.remind_at) == dhaka(2026, 12, 28, 12)  # the next Monday
    assert row.recurrence_rule == "FREQ=WEEKLY;BYDAY=MO;BYHOUR=12;BYMINUTE=0"


async def test_recurring_reminder_refused_when_until_is_before_the_first(h: H) -> None:
    await h.link()
    with pytest.raises(ReminderError) as info:
        await h.create(
            ReminderSpec(
                TargetRef(ReminderTargetType.CUSTOM, None),
                ReminderKind.CUSTOM,
                remind_at=T0,
                title="Weekly review",
                recurrence_rule="FREQ=WEEKLY;BYDAY=MO;UNTIL=20261227",
            )
        )
    assert info.value.code == "recurrence_ends_before_start"


# --- delivery label --------------------------------------------------------------------------


async def test_delivery_label_reflects_real_delivery_path(h: H) -> None:
    svc = h.service()
    assert await svc.delivery_label() == ("in_app_only", None)
    await h.link()
    unconfigured = ReminderService(
        h.session, Settings(_env_file=None, environment="test"), h.user_id, now=h.clock
    )
    assert await unconfigured.delivery_label() == ("automation_not_configured", None)
    weak = ReminderService(
        h.session,
        Settings(_env_file=None, environment="test", cron_secret="short"),  # noqa: S106
        h.user_id,
        now=h.clock,
    )
    assert await weak.delivery_label() == ("automation_not_configured", None)
    assert await svc.delivery_label() == ("automation_not_configured", None)  # no tick yet
    await h.ticks(30 * 60)  # older than 24 h: ignored
    assert await svc.delivery_label() == ("automation_not_configured", None)
    await h.ticks(10)
    assert await svc.delivery_label() == ("telegram_scheduled", None)  # < 3 ticks
    await h.ticks(15, 20, 25)
    assert await svc.delivery_label() == ("telegram_scheduled", 10)  # gaps 5,5,5,10(last->now)
    disabled = ReminderService(
        h.session,
        Settings(_env_file=None, environment="test", cron_secret=SECRET, automation_enabled=False),
        h.user_id,
        now=h.clock,
    )
    assert (await disabled.delivery_label())[0] == "automation_not_configured"


async def test_outcome_carries_delivery(h: H) -> None:
    await h.link()
    await h.ticks(5, 10, 15)
    exam = await h.item(dhaka(2026, 12, 28, 14, 0))
    outcome = await h.create(
        ReminderSpec(item_ref(exam), ReminderKind.EXAM, offsets_minutes=(120,))
    )
    assert outcome.delivery == "telegram_scheduled" and outcome.expected_delay_minutes == 5


# --- calendar events and the job -------------------------------------------------------------


async def test_calendar_event_target_and_cancelled_event_skips(h: H) -> None:
    await h.link()
    event = CalendarEvent(
        user_id=h.user_id,
        title="Team sync",
        starts_at=T0 + timedelta(minutes=50),
        ends_at=T0 + timedelta(minutes=110),
        timezone="Asia/Dhaka",
    )
    h.session.add(event)
    await h.session.commit()
    ref = TargetRef(ReminderTargetType.CALENDAR_EVENT, event.id)
    outcome = await h.create(ReminderSpec(ref, ReminderKind.EVENT, offsets_minutes=(45,)))
    assert ensure_aware(outcome.reminders[0].remind_at) == T0 + timedelta(minutes=5)
    event.status = "cancelled"
    await h.session.commit()
    h.clock.advance(minutes=6)
    result = await h.dispatch()
    assert result.skipped == 1 and h.bot.sent() == []


async def test_job_handler_dispatches(h: H) -> None:
    await h.link()
    task = await h.task(T0 + timedelta(hours=1))
    await h.create(ReminderSpec(task_ref(task), ReminderKind.TASK, remind_at=T0))
    ctx = JobContext(
        session=h.session,
        settings=h.settings,
        user_id=h.user_id,
        bot=h.bot,
        now=h.clock,
        monotonic=h.clock.monotonic,
        deadline=h.clock.mono + 25,
        trigger=AutomationTrigger.PINGER,
        run_id=uuid.uuid4(),
        scheduled_for=T0,
        run_key=None,
    )
    result = await jobs.run(ctx)
    assert result.status == "succeeded" and result.items == 1
    assert result.details["sent"] == 1
    assert len(h.bot.sent()) == 1


async def test_job_injects_proactive_notifications(h: H, monkeypatch: pytest.MonkeyPatch) -> None:
    await h.link()
    task = await h.task(T0 + timedelta(hours=1))
    await h.create(ReminderSpec(task_ref(task), ReminderKind.TASK, remind_at=T0))
    seen: list[uuid.UUID] = []

    async def fake_inject(
        session: AsyncSession, settings: Settings, notification: Notification, *, now: datetime
    ) -> uuid.UUID:
        seen.append(notification.id)
        notification.payload = {**notification.payload, "conversation_message_id": "m1"}
        await session.commit()
        return uuid.uuid4()

    import app.briefings.proactive as proactive_module

    monkeypatch.setattr(proactive_module, "inject", fake_inject)
    ctx = JobContext(
        session=h.session,
        settings=h.settings,
        user_id=h.user_id,
        bot=h.bot,
        now=h.clock,
        monotonic=h.clock.monotonic,
        deadline=h.clock.mono + 25,
        trigger=AutomationTrigger.PINGER,
        run_id=uuid.uuid4(),
        scheduled_for=T0,
        run_key=None,
    )
    result = await jobs.run(ctx)
    assert result.details["injected"] == 1 and len(seen) == 1
    again = await jobs.run(ctx)
    assert again.details["injected"] == 0


async def test_job_uses_proactive_inject_pending(h: H, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    async def fake_pending(
        session: AsyncSession, settings: Settings, user_id: uuid.UUID, *, now: datetime, limit: int
    ) -> int:
        calls.append({"user_id": user_id, "now": now, "limit": limit})
        return 2

    monkeypatch.setattr(jobs, "proactive_inject_pending", fake_pending)
    ctx = JobContext(
        session=h.session,
        settings=h.settings,
        user_id=h.user_id,
        bot=h.bot,
        now=h.clock,
        monotonic=h.clock.monotonic,
        deadline=h.clock.mono + 25,
        trigger=AutomationTrigger.PINGER,
        run_id=uuid.uuid4(),
        scheduled_for=T0,
        run_key=None,
    )
    result = await jobs.run(ctx)
    assert result.details["injected"] == 2
    assert calls == [{"user_id": h.user_id, "now": T0, "limit": jobs.INJECT_BATCH}]


# --- concurrent creation (IntegrityError paths, both backends) --------------------------------


def _miss_once(service: ReminderService, name: str, *, times: int = 1) -> list[int]:
    """Make ``service.<name>`` return None for its first ``times`` calls, as if a concurrent
    writer had not committed yet when this request looked; returns a call counter."""
    original = getattr(service, name)
    calls = [0]

    async def lookup(*args: Any, **kwargs: Any) -> Any:
        calls[0] += 1
        if calls[0] <= times:
            return None
        return await original(*args, **kwargs)

    setattr(service, name, lookup)
    return calls


async def test_concurrent_create_returns_the_winners_row(h: H) -> None:
    exam = await h.item(dhaka(2026, 12, 28, 14, 0))
    spec = ReminderSpec(item_ref(exam), ReminderKind.EXAM, offsets_minutes=(1440,))
    winner = await h.create(spec)
    (won,) = winner.reminders

    loser = h.service()
    calls = _miss_once(loser, "_by_key")
    outcome = await loser.create(spec, commit=True)
    assert calls[0] >= 2  # the pre-check missed; the IntegrityError handler found the winner
    assert outcome.duplicates == (won.id,)
    assert [r.id for r in outcome.reminders] == [won.id]
    rows = await h.reminders()
    assert [r.id for r in rows] == [won.id]
    assert rows[0].status == ReminderStatus.SCHEDULED


async def test_concurrent_create_reraises_when_the_winner_is_not_found(h: H) -> None:
    """An IntegrityError that is not a same-key race (no row to return) is not swallowed."""
    exam = await h.item(dhaka(2026, 12, 28, 14, 0))
    spec = ReminderSpec(item_ref(exam), ReminderKind.EXAM, offsets_minutes=(1440,))
    await h.create(spec)
    loser = h.service()
    _miss_once(loser, "_by_key", times=2)
    with pytest.raises(IntegrityError):
        await loser.create(spec)
    await h.session.rollback()
    assert len(await h.reminders()) == 1


async def test_concurrent_preference_write_updates_the_winner(h: H) -> None:
    await h.service().set_preference(ReminderKind.CLASS, offsets_minutes=[15], commit=True)

    loser = h.service()
    calls = _miss_once(loser, "_pref")
    view = await loser.set_preference(
        ReminderKind.CLASS, offsets_minutes=[30, 10], day_offset_time=time(7, 0), commit=True
    )
    assert calls[0] >= 2
    assert view.offsets_minutes == (30, 10) and view.day_offset_time == time(7, 0)
    rows = list(
        (
            await h.session.scalars(
                select(ReminderPreference)
                .where(ReminderPreference.user_id == h.user_id)
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    assert [(r.kind, r.offsets_minutes) for r in rows] == [(ReminderKind.CLASS, [30, 10])]


async def test_preference_write_losing_twice_is_409(h: H) -> None:
    await h.service().set_preference(ReminderKind.CLASS, offsets_minutes=[15], commit=True)
    loser = h.service()
    _miss_once(loser, "_pref", times=2)
    with pytest.raises(ReminderError) as err:
        await loser.set_preference(ReminderKind.CLASS, offsets_minutes=[30])
    assert err.value.code == "conflict"
    assert err.value.status_code == 409
    # Both attempts ran in SAVEPOINTs: the session is usable and the winner is unchanged.
    row = await h.session.scalar(
        select(ReminderPreference)
        .where(ReminderPreference.user_id == h.user_id)
        .execution_options(populate_existing=True)
    )
    assert row is not None and row.offsets_minutes == [15]


# --- proactive injection is best effort -------------------------------------------------------


async def test_job_survives_a_proactive_injection_failure(
    h: H, monkeypatch: pytest.MonkeyPatch
) -> None:
    await h.link()
    task = await h.task(T0 + timedelta(hours=1))
    await h.create(ReminderSpec(task_ref(task), ReminderKind.TASK, remind_at=T0))

    async def broken(*_args: Any, **_kwargs: Any) -> int:
        raise RuntimeError("injection failed PRIVATE-DETAIL")

    monkeypatch.setattr(jobs, "proactive_inject_pending", broken)
    ctx = JobContext(
        session=h.session,
        settings=h.settings,
        user_id=h.user_id,
        bot=h.bot,
        now=h.clock,
        monotonic=h.clock.monotonic,
        deadline=h.clock.mono + 25,
        trigger=AutomationTrigger.PINGER,
        run_id=uuid.uuid4(),
        scheduled_for=T0,
        run_key=None,
    )
    with capture_logs() as logs:
        result = await jobs.run(ctx)
    assert result.status == "succeeded"
    assert result.details["sent"] == 1 and result.details["injected"] == 0
    (event,) = [e for e in logs if e["event"] == "proactive_inject_failed"]
    assert event["error_class"] == "RuntimeError"
    assert "PRIVATE-DETAIL" not in repr(logs)
    # The dispatch was committed before the injection failed and its rollback.
    (row,) = await h.reminders()
    assert row.status == ReminderStatus.SENT
    assert len(h.bot.sent()) == 1


async def test_job_skips_injection_without_budget(h: H, monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(*_args: Any, **_kwargs: Any) -> int:
        raise AssertionError("no injection without budget")

    monkeypatch.setattr(jobs, "proactive_inject_pending", never)
    ctx = JobContext(
        session=h.session,
        settings=h.settings,
        user_id=h.user_id,
        bot=h.bot,
        now=h.clock,
        monotonic=h.clock.monotonic,
        deadline=h.clock.mono + jobs.INJECT_MIN_BUDGET_SECONDS - 1,
        trigger=AutomationTrigger.PINGER,
        run_id=uuid.uuid4(),
        scheduled_for=T0,
        run_key=None,
    )
    result = await jobs.run(ctx)
    assert result.details["injected"] == 0

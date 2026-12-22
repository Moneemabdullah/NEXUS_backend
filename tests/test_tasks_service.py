"""TaskService on SQLite and (with $TEST_DATABASE_URL) PostgreSQL: dedupe, progress,
dependencies, breakdown, recurrence, Classroom tracking, overdue, rescheduling, completion."""

import itertools
import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

import app.reminders.hooks as reminder_hooks
from app.domain.contracts import PlanningPrefs, StepSpec, TargetRef, TaskCreate
from app.models import (
    DataSource,
    ExternalRecord,
    ExternalRecordType,
    PlanBlock,
    PlanBlockKind,
    PlanBlockStatus,
    PlanningPreferences,
    Priority,
    ReminderTargetType,
    Schedule,
    ScheduleItem,
    ScheduleItemKind,
    Task,
    TaskCategory,
    TaskDependency,
    TaskKind,
    TaskStatus,
    User,
)
from app.tasks import service as task_service_module
from app.tasks.service import (
    ClassroomDueDateError,
    DependencyCycleError,
    InvalidRecurrenceError,
    Recurrence,
    TaskNotFoundError,
    TaskService,
    TaskServiceError,
    normalize_title,
    parse_recurrence,
    recurrence_dates,
)
from app.utils.time import ensure_aware
from tests.conftest import make_settings

# 2026-12-22 06:30 UTC == 12:30 Tuesday in Asia/Dhaka.
NOW = datetime(2026, 12, 22, 6, 30, tzinfo=UTC)
DHAKA_TODAY = date(2026, 12, 22)


async def _user(session: AsyncSession, email: str = "ada@example.com") -> User:
    user = User(email=email)
    session.add(user)
    await session.flush()
    return user


def _svc(session: AsyncSession, user: User, now: datetime = NOW) -> TaskService:
    return TaskService(session, make_settings(), user.id, now=now, timezone="Asia/Dhaka")


async def _count(session: AsyncSession, model: Any = Task) -> int:
    return int(await session.scalar(select(func.count()).select_from(model)) or 0)


@pytest.fixture
def hook_calls(monkeypatch: pytest.MonkeyPatch) -> list[TargetRef]:
    calls: list[TargetRef] = []

    async def fake_hook(
        session: AsyncSession, settings: Any, user_id: uuid.UUID, target: TargetRef, *, now: Any
    ) -> None:
        calls.append(target)

    monkeypatch.setattr(reminder_hooks, "on_target_changed", fake_hook)
    return calls


# --- pure helpers ----------------------------------------------------------------------------


def test_normalize_title() -> None:
    assert normalize_title("  Buy   MILK!! ") == "buy milk"
    assert normalize_title("Straße.") == "strasse"


def test_dedupe_key_stable_and_sensitive() -> None:
    key = TaskService.dedupe_key("Buy milk", TaskKind.TASK, None, None)
    assert key == TaskService.dedupe_key("  buy  MILK. ", TaskKind.TASK, None, None)
    assert len(key) == 64
    link = uuid.uuid4()
    assert key != TaskService.dedupe_key("Buy milk", TaskKind.PERSONAL, None, None)
    assert key != TaskService.dedupe_key("Buy milk", TaskKind.TASK, DHAKA_TODAY, None)
    assert key != TaskService.dedupe_key("Buy milk", TaskKind.TASK, None, link)


@pytest.mark.parametrize(
    ("rule", "expected"),
    [
        ("FREQ=DAILY", Recurrence("DAILY")),
        ("RRULE:freq=weekly;interval=2;byday=MO,WE", Recurrence("WEEKLY", 2, (0, 2))),
        ("FREQ=WEEKLY;UNTIL=20270131", Recurrence("WEEKLY", until=date(2027, 1, 31))),
        (
            "FREQ=WEEKLY;UNTIL=20270131T000000Z",
            Recurrence("WEEKLY", until_at=datetime(2027, 1, 31, tzinfo=UTC)),
        ),
        ("FREQ=DAILY;COUNT=3", Recurrence("DAILY", count=3)),
    ],
)
def test_parse_recurrence(rule: str, expected: Recurrence) -> None:
    assert parse_recurrence(rule) == expected


@pytest.mark.parametrize(
    "rule",
    [
        "",
        "FREQ=MONTHLY",
        "FREQ=DAILY;BYDAY=MO",
        "FREQ=WEEKLY;BYDAY=XX",
        "FREQ=DAILY;INTERVAL=0",
        "FREQ=DAILY;COUNT=2;UNTIL=20270101",
        "FREQ=DAILY;BYHOUR=5",
        "FREQ=DAILY;FREQ=WEEKLY",
        "FREQ=DAILY;UNTIL=tomorrow",
    ],
)
def test_parse_recurrence_rejects(rule: str) -> None:
    with pytest.raises(InvalidRecurrenceError):
        parse_recurrence(rule)


def test_recurrence_dates() -> None:
    start = date(2026, 12, 21)  # Monday
    weekly = parse_recurrence("FREQ=WEEKLY;BYDAY=MO,TH")
    assert recurrence_dates(weekly, start, window_start=start, window_end=date(2027, 1, 1)) == [
        date(2026, 12, 21),
        date(2026, 12, 24),
        date(2026, 12, 28),
        date(2026, 12, 31),
    ]
    biweekly = parse_recurrence("FREQ=WEEKLY;INTERVAL=2")
    assert recurrence_dates(biweekly, start, window_start=start, window_end=date(2027, 1, 20)) == [
        date(2026, 12, 21),
        date(2027, 1, 4),
        date(2027, 1, 18),
    ]
    counted = parse_recurrence("FREQ=DAILY;COUNT=3")
    # COUNT is counted from DTSTART even when the window starts later.
    assert recurrence_dates(
        counted, start, window_start=date(2026, 12, 22), window_end=date(2027, 1, 1)
    ) == [date(2026, 12, 22), date(2026, 12, 23)]
    until = parse_recurrence("FREQ=DAILY;UNTIL=20261223")
    assert recurrence_dates(until, start, window_start=start, window_end=date(2027, 1, 1)) == [
        date(2026, 12, 21),
        date(2026, 12, 22),
        date(2026, 12, 23),
    ]


def test_recurrence_until_semantics() -> None:
    start = date(2026, 12, 23)
    window = {"window_start": start, "window_end": date(2027, 1, 31)}
    # Date-only UNTIL: the end of that local day, inclusive, whatever the due time.
    local = parse_recurrence("FREQ=DAILY;UNTIL=20261227")
    assert recurrence_dates(local, start, tz="America/New_York", at=time(20), **window)[-1] == (
        date(2026, 12, 27)
    )
    # UTC UNTIL: an instant compared with the local due time (Dec 26 19:00 in New York).
    instant = parse_recurrence("FREQ=DAILY;UNTIL=20261227T000000Z")
    assert recurrence_dates(instant, start, tz="America/New_York", at=time(20), **window) == [
        date(2026, 12, 23),
        date(2026, 12, 24),
        date(2026, 12, 25),
    ]
    assert recurrence_dates(instant, start, tz="America/New_York", at=time(18), **window)[-1] == (
        date(2026, 12, 26)
    )


def test_recurrence_error_messages_match_the_shared_parser() -> None:
    with pytest.raises(
        InvalidRecurrenceError, match="INTERVAL must be a whole number from 1 to 52"
    ):
        parse_recurrence("FREQ=WEEKLY;INTERVAL=53")
    with pytest.raises(InvalidRecurrenceError, match="Use either UNTIL or COUNT"):
        parse_recurrence("FREQ=DAILY;COUNT=2;UNTIL=20270101")
    with pytest.raises(InvalidRecurrenceError, match="BYHOUR"):
        parse_recurrence("FREQ=DAILY;BYHOUR=5")


# --- create and dedupe ----------------------------------------------------------------------


async def test_create_sets_fields_and_original_due(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    due = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    result = await _svc(db_session, user).create(
        TaskCreate(
            title="  Write report ",
            kind=TaskKind.WORK,
            category=TaskCategory.WORK,
            priority=Priority.HIGH,
            due_at=due,
            estimated_minutes=120,
        )
    )
    assert result.created is True
    task = result.task
    assert task.title == "Write report"
    assert (task.kind, task.category, task.priority) == (
        TaskKind.WORK,
        TaskCategory.WORK,
        Priority.HIGH,
    )
    assert task.estimated_minutes == 120
    assert ensure_aware(task.due_at) == due  # type: ignore[arg-type]
    assert ensure_aware(task.original_due_at) == due  # type: ignore[arg-type]
    assert task.dedupe_key is not None


async def test_repeated_create_returns_existing(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    svc = _svc(db_session, user)
    due = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    first = await svc.create(TaskCreate(title="Buy milk", due_at=due))
    # Same request in different words casing / spacing and a different time that same day.
    again = await svc.create(TaskCreate(title="buy  milk.", due_at=due + timedelta(hours=2)))
    assert again.created is False
    assert again.task.id == first.task.id
    assert await _count(db_session) == 1
    # A different local day is a different task.
    other = await svc.create(TaskCreate(title="Buy milk", due_at=due + timedelta(days=1)))
    assert other.created is True
    assert await _count(db_session) == 2


async def test_finished_task_releases_its_dedupe_key(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    svc = _svc(db_session, user)
    first = await svc.create(TaskCreate(title="Water plants"))
    await svc.set_status(first.task.id, TaskStatus.DONE)
    again = await svc.create(TaskCreate(title="Water plants"))
    assert again.created is True
    assert again.task.id != first.task.id
    await db_session.refresh(first.task)
    assert first.task.dedupe_key is None


async def test_create_validates_owned_links(db_session: AsyncSession) -> None:
    ada = await _user(db_session)
    bob = await _user(db_session, "bob@example.com")
    bob_task = (await _svc(db_session, bob).create(TaskCreate(title="bob"))).task
    svc = _svc(db_session, ada)
    with pytest.raises(TaskNotFoundError, match="Parent task not found"):
        await svc.create(TaskCreate(title="x", parent_task_id=bob_task.id))
    with pytest.raises(TaskNotFoundError, match="Schedule item not found"):
        await svc.create(TaskCreate(title="x", schedule_item_id=uuid.uuid4()))
    with pytest.raises(TaskNotFoundError, match="Classroom assignment not found"):
        await svc.create(TaskCreate(title="x", external_record_id=uuid.uuid4()))
    with pytest.raises(TaskNotFoundError, match="Project not found"):
        await svc.create(TaskCreate(title="x", project_id=uuid.uuid4()))
    with pytest.raises(TaskNotFoundError, match="Prerequisite task not found"):
        await svc.create(TaskCreate(title="x", depends_on=(bob_task.id,)))
    with pytest.raises(InvalidRecurrenceError):
        await svc.create(TaskCreate(title="x", recurrence_rule="FREQ=YEARLY"))
    with pytest.raises(TaskServiceError, match="at most 5"):
        await svc.create(TaskCreate(title="x", depends_on=tuple(uuid.uuid4() for _ in range(6))))


async def test_exam_prep_links_schedule_item(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    exam = ScheduleItem(
        user_id=user.id,
        kind=ScheduleItemKind.EXAM,
        title="CSE 220 midterm",
        starts_at=datetime(2026, 12, 28, 4, 0, tzinfo=UTC),
        ends_at=datetime(2026, 12, 28, 6, 0, tzinfo=UTC),
        timezone="Asia/Dhaka",
        dedupe_key="exam-1",
    )
    db_session.add(exam)
    await db_session.flush()
    svc = _svc(db_session, user)
    first = await svc.create(
        TaskCreate(title="Study for midterm", kind=TaskKind.EXAM_PREP, schedule_item_id=exam.id)
    )
    assert first.task.schedule_item_id == exam.id
    again = await svc.create(
        TaskCreate(title="study for midterm", kind=TaskKind.EXAM_PREP, schedule_item_id=exam.id)
    )
    assert again.task.id == first.task.id


async def test_create_with_dependencies(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    svc = _svc(db_session, user)
    a = (await svc.create(TaskCreate(title="Collect data"))).task
    b = (await svc.create(TaskCreate(title="Analyze", depends_on=(a.id, a.id)))).task
    deps = await svc.dependencies(b.id)
    assert [d.depends_on_task_id for d in deps] == [a.id]


# --- progress and remaining time ------------------------------------------------------------


def _bare(**kw: Any) -> Task:
    values: dict[str, Any] = {
        "title": "t",
        "status": TaskStatus.TODO,
        "kind": TaskKind.TASK,
        "progress_percent": 0,
        "spent_minutes": 0,
        "estimated_minutes": None,
    }
    values.update(kw)
    return Task(**values)


@pytest.mark.parametrize(
    ("kw", "expected"),
    [
        ({"estimated_minutes": 120}, (120, False)),
        ({"estimated_minutes": 120, "spent_minutes": 30}, (90, False)),
        ({"estimated_minutes": 120, "progress_percent": 75}, (30, False)),
        ({"estimated_minutes": 120, "spent_minutes": 30, "progress_percent": 50}, (60, False)),
        ({"estimated_minutes": 60, "spent_minutes": 90}, (0, False)),
        ({}, (60, True)),
        ({"progress_percent": 50}, (30, True)),
        ({"kind": TaskKind.EXAM_PREP}, (360, True)),
        ({"status": TaskStatus.DONE, "estimated_minutes": 60}, (0, False)),
        ({"status": TaskStatus.CANCELLED}, (0, False)),
    ],
)
def test_remaining_minutes(kw: dict[str, Any], expected: tuple[int, bool]) -> None:
    assert TaskService.remaining_minutes(_bare(**kw), PlanningPrefs()) == expected


async def test_record_progress_partial_then_complete(
    db_session: AsyncSession, hook_calls: list[TargetRef]
) -> None:
    user = await _user(db_session)
    svc = _svc(db_session, user)
    task = (await svc.create(TaskCreate(title="Essay", estimated_minutes=120))).task
    task = await svc.record_progress(task.id, progress_percent=40, spent_minutes_delta=45)
    assert task.status == TaskStatus.IN_PROGRESS
    assert (task.progress_percent, task.spent_minutes) == (40, 45)
    assert TaskService.remaining_minutes(task, await svc.prefs()) == (72, False)
    task = await svc.record_progress(task.id, spent_minutes_delta=15)
    assert task.spent_minutes == 60
    task = await svc.record_progress(task.id, spent_minutes=10)
    assert task.spent_minutes == 10
    hook_calls.clear()
    task = await svc.record_progress(task.id, progress_percent=100)
    assert task.status == TaskStatus.DONE
    assert task.completed_at is not None
    assert hook_calls == [TargetRef(ReminderTargetType.TASK, task.id)]
    with pytest.raises(TaskServiceError, match="already done"):
        await svc.record_progress(task.id, progress_percent=50)


async def test_record_progress_validation(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    svc = _svc(db_session, user)
    task = (await svc.create(TaskCreate(title="x"))).task
    with pytest.raises(TaskServiceError):
        await svc.record_progress(task.id)
    with pytest.raises(TaskServiceError):
        await svc.record_progress(task.id, progress_percent=101)
    with pytest.raises(TaskServiceError):
        await svc.record_progress(task.id, spent_minutes=-1)


# --- status, completion, reminders, plan blocks ---------------------------------------------


async def test_completion_marks_todays_blocks_and_calls_reminder_hook(
    db_session: AsyncSession, hook_calls: list[TargetRef]
) -> None:
    user = await _user(db_session)
    svc = _svc(db_session, user)
    task = (await svc.create(TaskCreate(title="Revise"))).task
    hook_calls.clear()
    plan = Schedule(user_id=user.id, plan_date=DHAKA_TODAY)
    tomorrow_plan = Schedule(user_id=user.id, plan_date=DHAKA_TODAY + timedelta(days=1))
    db_session.add_all([plan, tomorrow_plan])
    await db_session.flush()

    def block(p: Schedule, start: datetime, status: PlanBlockStatus) -> PlanBlock:
        return PlanBlock(
            user_id=user.id,
            plan_id=p.id,
            task_id=task.id,
            kind=PlanBlockKind.TASK,
            status=status,
            starts_at=start,
            ends_at=start + timedelta(hours=1),
            planned_minutes=60,
            position=0,
        )

    today_open = block(plan, NOW + timedelta(hours=2), PlanBlockStatus.PROPOSED)
    today_skipped = block(plan, NOW + timedelta(hours=4), PlanBlockStatus.SKIPPED)
    tomorrow = block(tomorrow_plan, NOW + timedelta(days=1), PlanBlockStatus.PROPOSED)
    db_session.add_all([today_open, today_skipped, tomorrow])
    await db_session.flush()

    done = await svc.set_status(task.id, TaskStatus.DONE)
    assert done.progress_percent == 100
    assert ensure_aware(done.completed_at) == NOW  # type: ignore[arg-type]
    assert hook_calls == [TargetRef(ReminderTargetType.TASK, task.id)]
    for row in (today_open, today_skipped, tomorrow):
        await db_session.refresh(row)
    assert today_open.status == PlanBlockStatus.DONE
    assert today_skipped.status == PlanBlockStatus.SKIPPED
    assert tomorrow.status == PlanBlockStatus.PROPOSED

    # Completing again keeps the first completion time and does not re-notify the hook.
    later = _svc(db_session, user, NOW + timedelta(hours=1))
    again = await later.set_status(task.id, TaskStatus.DONE)
    assert ensure_aware(again.completed_at) == NOW  # type: ignore[arg-type]
    assert len(hook_calls) == 1

    reopened = await svc.set_status(task.id, TaskStatus.TODO)
    assert reopened.completed_at is None
    assert reopened.progress_percent == 0


async def test_cancel_calls_hook(db_session: AsyncSession, hook_calls: list[TargetRef]) -> None:
    user = await _user(db_session)
    svc = _svc(db_session, user)
    task = (await svc.create(TaskCreate(title="x"))).task
    await svc.set_status(task.id, TaskStatus.CANCELLED)
    assert hook_calls[-1] == TargetRef(ReminderTargetType.TASK, task.id)


async def test_changes_mark_plans_dirty(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    past = Schedule(user_id=user.id, plan_date=DHAKA_TODAY - timedelta(days=1))
    today = Schedule(user_id=user.id, plan_date=DHAKA_TODAY)
    db_session.add_all([past, today])
    await db_session.flush()
    await _svc(db_session, user).create(TaskCreate(title="x"))
    await db_session.refresh(past)
    await db_session.refresh(today)
    assert today.needs_regeneration is True
    assert ensure_aware(today.dirty_since) == NOW  # type: ignore[arg-type]
    assert past.needs_regeneration is False


# --- update / reschedule --------------------------------------------------------------------


async def test_reschedule_preserves_original_due(
    db_session: AsyncSession, hook_calls: list[TargetRef]
) -> None:
    user = await _user(db_session)
    svc = _svc(db_session, user)
    first_due = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    task = (await svc.create(TaskCreate(title="Report", due_at=first_due))).task
    hook_calls.clear()
    moved = await svc.reschedule(task.id, first_due + timedelta(days=2))
    assert ensure_aware(moved.due_at) == first_due + timedelta(days=2)  # type: ignore[arg-type]
    assert ensure_aware(moved.original_due_at) == first_due  # type: ignore[arg-type]
    assert hook_calls == [TargetRef(ReminderTargetType.TASK, task.id)]
    cleared = await svc.reschedule(task.id, None)
    assert cleared.due_at is None
    assert ensure_aware(cleared.original_due_at) == first_due  # type: ignore[arg-type]
    # Same due again: no change, no hook call.
    hook_calls.clear()
    await svc.reschedule(task.id, None)
    assert hook_calls == []


async def test_first_due_set_later_becomes_original(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    svc = _svc(db_session, user)
    task = (await svc.create(TaskCreate(title="Someday"))).task
    assert task.original_due_at is None
    due = datetime(2026, 12, 30, tzinfo=UTC)
    task = await svc.update(task.id, due_at=due)
    assert ensure_aware(task.original_due_at) == due  # type: ignore[arg-type]
    task = await svc.update(task.id, due_at=due + timedelta(days=1))
    assert ensure_aware(task.original_due_at) == due  # type: ignore[arg-type]


async def test_update_fields_priority_category_estimate(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    svc = _svc(db_session, user)
    task = (await svc.create(TaskCreate(title="x"))).task
    task = await svc.update(
        task.id,
        title=" New title ",
        priority=Priority.URGENT,
        category=TaskCategory.HEALTH,
        estimated_minutes=45,
        kind=TaskKind.PERSONAL,
    )
    assert task.title == "New title"
    assert (task.priority, task.category, task.estimated_minutes, task.kind) == (
        Priority.URGENT,
        TaskCategory.HEALTH,
        45,
        TaskKind.PERSONAL,
    )
    with pytest.raises(TaskServiceError, match="Unknown task fields: user_id"):
        await svc.update(task.id, user_id=uuid.uuid4())
    with pytest.raises(TaskServiceError, match="needs a title"):
        await svc.update(task.id, title="  ")


async def test_classroom_due_cannot_change(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    record = await _coursework(db_session, user, "cw1", due=NOW + timedelta(days=3))
    svc = _svc(db_session, user)
    task = (
        await svc.create(
            TaskCreate(title="Lab 3", kind=TaskKind.ASSIGNMENT, external_record_id=record.id)
        )
    ).task
    assert ensure_aware(task.due_at) == NOW + timedelta(days=3)  # type: ignore[arg-type]
    with pytest.raises(ClassroomDueDateError):
        await svc.reschedule(task.id, NOW + timedelta(days=5))
    # Other fields remain editable.
    assert (await svc.update(task.id, priority=Priority.HIGH)).priority == Priority.HIGH


async def test_other_users_task_is_not_found(db_session: AsyncSession) -> None:
    ada = await _user(db_session)
    bob = await _user(db_session, "bob@example.com")
    task = (await _svc(db_session, bob).create(TaskCreate(title="bob's"))).task
    svc = _svc(db_session, ada)
    with pytest.raises(TaskNotFoundError, match=r"^Task not found\.$"):
        await svc.get(task.id)
    with pytest.raises(TaskNotFoundError):
        await svc.set_status(task.id, TaskStatus.DONE)
    with pytest.raises(TaskNotFoundError):
        await svc.update(task.id, title="mine")
    assert await svc.search("bob") == []


# --- overdue, upcoming, search ----------------------------------------------------------------


async def test_overdue_upcoming_and_search(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    svc = _svc(db_session, user)
    late = (await svc.create(TaskCreate(title="Late essay", due_at=NOW - timedelta(days=1)))).task
    soon = (await svc.create(TaskCreate(title="Soon quiz", due_at=NOW + timedelta(days=2)))).task
    far = (await svc.create(TaskCreate(title="Far thesis", due_at=NOW + timedelta(days=20)))).task
    done_late = (
        await svc.create(TaskCreate(title="Done old", due_at=NOW - timedelta(days=2)))
    ).task
    await svc.set_status(done_late.id, TaskStatus.DONE)

    assert [t.id for t in await svc.overdue()] == [late.id]
    assert await svc.count_overdue() == 1
    assert svc.is_overdue(late) and not svc.is_overdue(soon)
    assert [t.id for t in await svc.upcoming(7)] == [soon.id]
    assert {t.id for t in await svc.upcoming(30)} == {soon.id, far.id}
    assert [t.id for t in await svc.search("QUIZ")] == [soon.id]
    assert [t.id for t in await svc.search(overdue=True)] == [late.id]
    assert [t.id for t in await svc.search(due_before=NOW)] == [late.id, done_late.id]
    assert await svc.search("100%_") == []
    page, total = await svc.list_page(overdue=True)
    assert (total, [t.id for t in page]) == (1, [late.id])
    page, total = await svc.list_page(pending=True, limit=2)
    assert total == 3 and [t.id for t in page] == [late.id, soon.id]


# --- dependencies ----------------------------------------------------------------------------


async def test_dependencies_and_cycles(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    svc = _svc(db_session, user)
    a, b, c = [(await svc.create(TaskCreate(title=n))).task for n in ("A", "B", "C")]
    _, created = await svc.add_dependency(b.id, a.id)  # B waits for A
    assert created
    _, created = await svc.add_dependency(b.id, a.id)
    assert not created
    await svc.add_dependency(c.id, b.id)  # C waits for B
    with pytest.raises(DependencyCycleError):
        await svc.add_dependency(a.id, c.id)  # A waits for C -> cycle
    with pytest.raises(DependencyCycleError):
        await svc.add_dependency(a.id, b.id)
    with pytest.raises(TaskServiceError, match="itself"):
        await svc.add_dependency(a.id, a.id)
    assert await _count(db_session, TaskDependency) == 2
    assert await svc.remove_dependency(c.id, b.id) is True
    assert await svc.remove_dependency(c.id, b.id) is False
    await svc.add_dependency(a.id, c.id)  # no longer a cycle
    assert [d.depends_on_task_id for d in await svc.dependencies(a.id)] == [c.id]


async def test_dependency_graph_limit(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await _user(db_session)
    svc = _svc(db_session, user)
    tasks = [(await svc.create(TaskCreate(title=f"t{i}"))).task for i in range(6)]
    for before, after in itertools.pairwise(tasks):
        await svc.add_dependency(after.id, before.id)
    monkeypatch.setattr(task_service_module, "MAX_DEPENDENCY_GRAPH", 3)
    with pytest.raises(TaskServiceError, match="too large"):
        await svc.add_dependency(tasks[0].id, tasks[-1].id)


# --- breakdown -------------------------------------------------------------------------------


async def test_break_down_sequential_and_idempotent(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    svc = _svc(db_session, user)
    due = NOW + timedelta(days=5)
    parent = (
        await svc.create(
            TaskCreate(
                title="Thesis chapter",
                kind=TaskKind.ASSIGNMENT,
                priority=Priority.HIGH,
                category=TaskCategory.STUDY,
                due_at=due,
            )
        )
    ).task
    steps = [StepSpec("Outline", 30), StepSpec("Draft", 120), StepSpec("Edit", 45)]
    subtasks = await svc.break_down(parent.id, steps)
    assert [s.title for s in subtasks] == ["Outline", "Draft", "Edit"]
    assert all(s.parent_task_id == parent.id for s in subtasks)
    assert all(s.kind == TaskKind.TASK for s in subtasks)  # assignment -> plain steps
    assert all(s.priority == Priority.HIGH for s in subtasks)
    assert [s.estimated_minutes for s in subtasks] == [30, 120, 45]
    assert [d.depends_on_task_id for d in await svc.dependencies(subtasks[1].id)] == [
        subtasks[0].id
    ]
    assert [d.depends_on_task_id for d in await svc.dependencies(subtasks[2].id)] == [
        subtasks[1].id
    ]
    again = await svc.break_down(parent.id, steps)
    assert [s.id for s in again] == [s.id for s in subtasks]
    assert await _count(db_session) == 4
    assert await _count(db_session, TaskDependency) == 2
    # Parent progress follows the subtasks.
    await svc.set_status(subtasks[0].id, TaskStatus.DONE)
    await db_session.refresh(parent)
    assert parent.progress_percent == 33
    assert [s.id for s in await svc.subtasks(parent.id)] == [s.id for s in subtasks]


async def test_break_down_parallel_and_limits(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    svc = _svc(db_session, user)
    parent = (await svc.create(TaskCreate(title="Move house"))).task
    subtasks = await svc.break_down(
        parent.id, [StepSpec("Pack"), StepSpec("Clean")], sequential=False
    )
    assert len(subtasks) == 2
    assert await _count(db_session, TaskDependency) == 0
    with pytest.raises(TaskServiceError):
        await svc.break_down(parent.id, [])
    with pytest.raises(TaskServiceError):
        await svc.break_down(parent.id, [StepSpec(f"s{i}") for i in range(13)])
    await svc.set_status(parent.id, TaskStatus.DONE)
    with pytest.raises(TaskServiceError, match="already done"):
        await svc.break_down(parent.id, [StepSpec("late")])


# --- recurrence ------------------------------------------------------------------------------


async def test_recurring_template_materializes_idempotently(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    svc = _svc(db_session, user)
    # Mondays and Thursdays at 20:00 Dhaka, first on Thursday 2026-12-24.
    first_due = datetime(2026, 12, 24, 14, 0, tzinfo=UTC)
    template = (
        await svc.create(
            TaskCreate(
                title="Gym",
                category=TaskCategory.HEALTH,
                due_at=first_due,
                estimated_minutes=60,
                recurrence_rule="FREQ=WEEKLY;BYDAY=MO,TH",
            )
        )
    ).task
    assert template.is_template is True
    instances = (
        await db_session.scalars(
            select(Task)
            .where(Task.recurrence_parent_id == template.id)
            .order_by(Task.occurrence_date)
        )
    ).all()
    # Horizon: 7 days from 2026-12-22 -> through 2026-12-29.
    assert [t.occurrence_date for t in instances] == [date(2026, 12, 24), date(2026, 12, 28)]
    assert all(ensure_aware(t.due_at).time() == time(14, 0) for t in instances)  # type: ignore[arg-type]
    assert all(t.category == TaskCategory.HEALTH and t.estimated_minutes == 60 for t in instances)
    assert all(not t.is_template for t in instances)

    assert await svc.materialize_recurrences(date(2026, 12, 29)) == 0
    created = await svc.materialize_recurrences(date(2027, 1, 4))
    assert created == 2  # 2026-12-31 and 2027-01-04
    assert await svc.materialize_recurrences(date(2027, 1, 4)) == 0
    total = await db_session.scalar(
        select(func.count()).select_from(Task).where(Task.recurrence_parent_id == template.id)
    )
    assert total == 4

    # Templates are excluded from listings and the overdue scan.
    listed, _ = await svc.list_page()
    assert template.id not in {t.id for t in listed}

    # A cancelled series stops materializing.
    await svc.set_status(template.id, TaskStatus.CANCELLED)
    assert await svc.materialize_recurrences(date(2027, 1, 20)) == 0


async def test_recurring_without_due_uses_end_of_day(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    svc = _svc(db_session, user)
    template = (
        await svc.create(TaskCreate(title="Journal", recurrence_rule="FREQ=DAILY;COUNT=2"))
    ).task
    rows = (
        await db_session.scalars(
            select(Task)
            .where(Task.recurrence_parent_id == template.id)
            .order_by(Task.occurrence_date)
        )
    ).all()
    assert len(rows) <= 2
    for row in rows:
        assert row.due_at is not None
        local = ensure_aware(row.due_at).astimezone(ZoneInfo("Asia/Dhaka"))
        assert local.time() == time(23, 59)
        assert local.date() == row.occurrence_date


async def test_progress_on_template_refused(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    svc = _svc(db_session, user)
    template = (await svc.create(TaskCreate(title="Run", recurrence_rule="FREQ=DAILY"))).task
    with pytest.raises(TaskServiceError):
        await svc.record_progress(template.id, progress_percent=10)
    other = (await svc.create(TaskCreate(title="Other"))).task
    with pytest.raises(TaskServiceError, match="Repeating"):
        await svc.add_dependency(other.id, template.id)


# --- Classroom ---------------------------------------------------------------------------------


async def _coursework(
    session: AsyncSession,
    user: User,
    external_id: str,
    *,
    due: datetime | None,
    submission_state: str | None = "CREATED",
    state: str | None = "PUBLISHED",
    title: str = "Lab report",
) -> ExternalRecord:
    record = ExternalRecord(
        user_id=user.id,
        source=DataSource.GOOGLE_CLASSROOM,
        record_type=ExternalRecordType.COURSEWORK,
        external_id=external_id,
        parent_external_id="course-1",
        title=title,
        due_at=due,
        due_has_time=True,
        state=state,
        data={"course_name": "CSE 220", "submission_state": submission_state},
        first_seen_at=NOW,
        last_seen_at=NOW,
    )
    session.add(record)
    await session.flush()
    return record


async def test_assignment_tracking_idempotent(
    db_session: AsyncSession, hook_calls: list[TargetRef]
) -> None:
    user = await _user(db_session)
    open_cw = await _coursework(db_session, user, "cw-open", due=NOW + timedelta(days=3))
    await _coursework(
        db_session, user, "cw-done", due=NOW + timedelta(days=3), submission_state="TURNED_IN"
    )
    await _coursework(db_session, user, "cw-old", due=NOW - timedelta(days=30))
    await _coursework(db_session, user, "cw-draft", due=NOW + timedelta(days=3), state="DRAFT")
    nodue = await _coursework(db_session, user, "cw-nodue", due=None)
    other = await _user(db_session, "bob@example.com")
    await _coursework(db_session, other, "cw-bob", due=NOW + timedelta(days=3))

    svc = _svc(db_session, user)
    created = await svc.ensure_assignment_tasks()
    assert len(created) == 2
    tasks = (
        await db_session.scalars(select(Task).where(Task.user_id == user.id).order_by(Task.title))
    ).all()
    assert {t.external_record_id for t in tasks} == {open_cw.id, nodue.id}
    assert all(t.kind == TaskKind.ASSIGNMENT for t in tasks)
    assert all(t.source == DataSource.GOOGLE_CLASSROOM for t in tasks)
    assert all(t.category == TaskCategory.STUDY for t in tasks)
    assert await svc.ensure_assignment_tasks() == []
    assert await _count(db_session) == 2

    # Classroom moves the due date: the task follows, original_due_at stays.
    first_due = NOW + timedelta(days=3)
    open_cw.due_at = NOW + timedelta(days=4)
    await db_session.flush()
    hook_calls.clear()
    assert await svc.ensure_assignment_tasks() == []
    task = next(t for t in tasks if t.external_record_id == open_cw.id)
    await db_session.refresh(task)
    assert ensure_aware(task.due_at) == NOW + timedelta(days=4)  # type: ignore[arg-type]
    assert ensure_aware(task.original_due_at) == first_due  # type: ignore[arg-type]
    assert hook_calls == [TargetRef(ReminderTargetType.TASK, task.id)]

    # Turned in on Classroom: the task is completed.
    open_cw.data = {"course_name": "CSE 220", "submission_state": "TURNED_IN"}
    await db_session.flush()
    await svc.ensure_assignment_tasks()
    await db_session.refresh(task)
    assert task.status == TaskStatus.DONE


async def _assignment_task(session: AsyncSession, record: ExternalRecord) -> Task:
    task = await session.scalar(
        select(Task)
        .where(Task.external_record_id == record.id)
        .execution_options(populate_existing=True)
    )
    assert task is not None
    return task


async def _set_submission(session: AsyncSession, record: ExternalRecord, state: str) -> None:
    record.data = {"course_name": "CSE 220", "submission_state": state}
    await session.flush()


async def test_returned_without_turn_in_does_not_complete(db_session: AsyncSession) -> None:
    """A teacher can return work that was never submitted: only TURNED_IN means done."""
    user = await _user(db_session)
    record = await _coursework(db_session, user, "cw1", due=NOW + timedelta(days=2))
    svc = _svc(db_session, user)
    await svc.ensure_assignment_tasks()
    await _set_submission(db_session, record, "RETURNED")
    await svc.ensure_assignment_tasks()
    assert (await _assignment_task(db_session, record)).status == TaskStatus.TODO
    # A RETURNED coursework with no task yet still gets one (it was not handed in).
    returned = await _coursework(
        db_session, user, "cw2", due=NOW + timedelta(days=2), submission_state="RETURNED"
    )
    assert len(await svc.ensure_assignment_tasks()) == 1
    assert (await _assignment_task(db_session, returned)).status == TaskStatus.TODO


async def test_reclaimed_reopens_auto_completed_task(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    record = await _coursework(db_session, user, "cw1", due=NOW + timedelta(days=2))
    svc = _svc(db_session, user)
    await svc.ensure_assignment_tasks()
    await _set_submission(db_session, record, "TURNED_IN")
    await svc.ensure_assignment_tasks()
    task = await _assignment_task(db_session, record)
    assert task.status == TaskStatus.DONE and task.progress_percent == 100

    await _set_submission(db_session, record, "RECLAIMED_BY_STUDENT")
    await svc.ensure_assignment_tasks()
    task = await _assignment_task(db_session, record)
    assert task.status == TaskStatus.TODO
    assert task.completed_at is None and task.progress_percent == 0
    assert task.dedupe_key is None

    # Handed in again: completed again.
    await _set_submission(db_session, record, "TURNED_IN")
    await svc.ensure_assignment_tasks()
    assert (await _assignment_task(db_session, record)).status == TaskStatus.DONE


async def test_reclaimed_keeps_a_task_the_user_completed(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    record = await _coursework(db_session, user, "cw1", due=NOW + timedelta(days=2))
    svc = _svc(db_session, user)
    await svc.ensure_assignment_tasks()
    task = await _assignment_task(db_session, record)
    await svc.set_status(task.id, TaskStatus.DONE)  # the user, not the sync
    await _set_submission(db_session, record, "RECLAIMED_BY_STUDENT")
    await svc.ensure_assignment_tasks()
    assert (await _assignment_task(db_session, record)).status == TaskStatus.DONE


async def test_user_reopen_after_auto_complete_is_respected(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    record = await _coursework(db_session, user, "cw1", due=NOW + timedelta(days=2))
    svc = _svc(db_session, user)
    await svc.ensure_assignment_tasks()
    await _set_submission(db_session, record, "TURNED_IN")
    await svc.ensure_assignment_tasks()
    task = await _assignment_task(db_session, record)
    assert task.status == TaskStatus.DONE

    # The user reopens it (e.g. wants to revise): later syncs do not force it back to done.
    await svc.set_status(task.id, TaskStatus.TODO)
    for _ in range(2):
        await svc.ensure_assignment_tasks()
        assert (await _assignment_task(db_session, record)).status == TaskStatus.TODO

    # The user completes it, then reclaims on Classroom: their own completion stands.
    later = _svc(db_session, user, now=NOW + timedelta(hours=1))
    await later.set_status(task.id, TaskStatus.DONE)
    await _set_submission(db_session, record, "RECLAIMED_BY_STUDENT")
    await later.ensure_assignment_tasks()
    assert (await _assignment_task(db_session, record)).status == TaskStatus.DONE


async def test_assignment_tracking_links_agent_created_task(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    record = await _coursework(db_session, user, "cw1", due=NOW + timedelta(days=2))
    svc = _svc(db_session, user)
    await svc.create(
        TaskCreate(title="Lab", kind=TaskKind.ASSIGNMENT, external_record_id=record.id)
    )
    assert await svc.ensure_assignment_tasks() == []
    assert await _count(db_session) == 1


async def test_assignment_tracking_respects_preference(db_session: AsyncSession) -> None:
    user = await _user(db_session)
    await _coursework(db_session, user, "cw1", due=NOW + timedelta(days=2))
    db_session.add(PlanningPreferences(user_id=user.id, auto_track_classroom_assignments=False))
    await db_session.flush()
    assert await _svc(db_session, user).ensure_assignment_tasks() == []
    assert await _count(db_session) == 0


async def test_assignment_reminders_applied_through_the_reminder_service(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    applied: list[tuple[TargetRef, Any]] = []

    class FakeReminderService:
        def __init__(self, session: Any, settings: Any, user_id: Any, *, now: Any) -> None:
            pass

        async def apply_defaults(self, target: TargetRef, kind: Any) -> list[Any]:
            applied.append((target, kind))
            return []

    import app.tasks.service as task_service_module

    monkeypatch.setattr(task_service_module, "ReminderService", FakeReminderService)
    user = await _user(db_session)
    await _coursework(db_session, user, "cw1", due=NOW + timedelta(days=2))
    svc = _svc(db_session, user)
    (task_id,) = await svc.ensure_assignment_tasks()
    plain = await svc.create(TaskCreate(title="Plain"))
    assert len(applied) == 1
    assert applied[0][0] == TargetRef(ReminderTargetType.TASK, task_id)
    assert plain.created

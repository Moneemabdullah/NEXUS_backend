"""PlanningService, preferences, tools and the plan_generation job against SQLite and (with
$TEST_DATABASE_URL) PostgreSQL, plus the PostgreSQL concurrency test (PLAN6 K.6)."""

import asyncio
import itertools
import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.tools.base import ToolContext, ToolError
from app.agent.tools.planning import (
    TOOLS,
    BlockArgs,
    CarryOverArgs,
    DateArgs,
    GeneratePlanArgs,
    GetPlanArgs,
    MovePlanBlockArgs,
    NoArgs,
    PinPlanBlockArgs,
    SetDayCapacityArgs,
    WorkloadArgs,
    carry_over_unfinished,
    confirm_plan,
    explain_plan_block,
    generate_plan,
    get_plan,
    get_planning_preferences,
    get_workload,
    move_plan_block,
    pin_plan_block,
    set_day_capacity,
    update_planning_preferences,
)
from app.domain.contracts import JobContext, PriorityHint
from app.models import (
    AutomationTrigger,
    CalendarEvent,
    ClassRoutine,
    ClassSlot,
    PlanBlockKind,
    PlanBlockStatus,
    Priority,
    RoutineStatus,
    Schedule,
    ScheduleItem,
    ScheduleItemKind,
    ScheduleItemStatus,
    Task,
    TaskDependency,
    TaskKind,
    TaskStatus,
    User,
    UserProfile,
)
from app.models.planning import PlanBlock, PlanningPreferences
from app.planning import jobs
from app.planning.dirty import mark_plans_dirty
from app.planning.inputs import collect_inputs, remaining_minutes
from app.planning.preferences import (
    PreferencesError,
    RevisionConflictError,
    load_prefs,
    update_prefs,
)
from app.planning.service import (
    BlockConflictError,
    BlockNotFoundError,
    InvalidBlockOperationError,
    PlanningService,
)
from app.schemas.planning import PlanningPreferencesPatch
from tests.conftest import make_settings

Factory = async_sessionmaker[AsyncSession]
TZ = ZoneInfo("Asia/Dhaka")
NOW = datetime(2026, 12, 22, 3, 0, tzinfo=UTC)  # 09:00 Dhaka, Tuesday
TODAY = date(2026, 12, 22)


def at(day: date, hh: int, mm: int = 0) -> datetime:
    return datetime.combine(day, time(hh, mm), tzinfo=TZ).astimezone(UTC)


def d(offset: int) -> date:
    return TODAY + timedelta(days=offset)


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


async def make_user(s: AsyncSession, email: str = "ada@example.com") -> User:
    user = User(email=email)
    s.add(user)
    await s.flush()
    s.add(
        UserProfile(
            user_id=user.id,
            timezone="Asia/Dhaka",
            workday_start=time(9, 0),
            workday_end=time(21, 0),
        )
    )
    await s.flush()
    return user


async def add_task(s: AsyncSession, user: User, title: str = "t", **kw: Any) -> Task:
    kw.setdefault("estimated_minutes", 60)
    row = Task(user_id=user.id, title=title, **kw)
    s.add(row)
    await s.flush()
    return row


async def add_event(s: AsyncSession, user: User, start: datetime, end: datetime) -> CalendarEvent:
    row = CalendarEvent(user_id=user.id, title="Standup", starts_at=start, ends_at=end)
    s.add(row)
    await s.flush()
    return row


def service(s: AsyncSession, user: User, now: datetime = NOW) -> PlanningService:
    return PlanningService(s, make_settings(), user.id, now=lambda: now)


def ctx(s: AsyncSession, user: User, now: datetime = NOW) -> ToolContext:
    return ToolContext(
        session=s,
        user_id=user.id,
        settings=make_settings(),
        timezone="Asia/Dhaka",
        now=lambda: now,
    )


async def active_blocks(s: AsyncSession, user: User) -> list[PlanBlock]:
    rows = await s.scalars(
        select(PlanBlock)
        .where(
            PlanBlock.user_id == user.id,
            PlanBlock.status.not_in((PlanBlockStatus.MOVED, PlanBlockStatus.CANCELLED)),
        )
        .order_by(PlanBlock.starts_at)
    )
    return list(rows)


async def plan_row(s: AsyncSession, user: User, day: date) -> Schedule:
    row = await s.scalar(
        select(Schedule)
        .where(Schedule.user_id == user.id, Schedule.plan_date == day)
        .execution_options(populate_existing=True)
    )
    assert row is not None
    return row


# --- inputs ------------------------------------------------------------------------------------


async def test_collect_inputs_reads_busy_tasks_dependencies_and_exams(
    db_session: AsyncSession,
) -> None:
    s = db_session
    user = await make_user(s)
    other = await make_user(s, "bob@example.com")
    await add_event(s, user, at(TODAY, 11), at(TODAY, 12))
    await add_event(s, other, at(TODAY, 15), at(TODAY, 16))
    exam = ScheduleItem(
        user_id=user.id,
        kind=ScheduleItemKind.EXAM,
        title="Math final",
        starts_at=at(d(4), 10),
        ends_at=at(d(4), 13),
        timezone="Asia/Dhaka",
        status=ScheduleItemStatus.CONFIRMED,
        dedupe_key="exam-1",
    )
    s.add(exam)
    routine = ClassRoutine(
        user_id=user.id, name="Spring", timezone="Asia/Dhaka", status=RoutineStatus.ACTIVE
    )
    s.add(routine)
    await s.flush()
    s.add(
        ClassSlot(
            routine_id=routine.id,
            user_id=user.id,
            weekday=TODAY.weekday(),
            start_time=time(14, 0),
            end_time=time(15, 0),
            dedupe_key="slot-1",
        )
    )
    first = await add_task(s, user, "first", estimated_minutes=120, spent_minutes=30)
    prep = await add_task(
        s, user, "prep", kind=TaskKind.EXAM_PREP, estimated_minutes=None, schedule_item_id=exam.id
    )
    after = await add_task(s, user, "after", due_at=at(d(1), 23, 59))
    await add_task(s, user, "done", status=TaskStatus.DONE)
    await add_task(s, user, "template", is_template=True, recurrence_rule="FREQ=DAILY")
    await add_task(s, other, "bob's")
    s.add(TaskDependency(user_id=user.id, task_id=after.id, depends_on_task_id=first.id))
    await s.flush()

    inputs = await collect_inputs(s, make_settings(), user.id, TODAY, 5, NOW)
    assert {iv.kind for iv in inputs.busy} == {"calendar_event", "class_slot", "schedule_item"}
    assert at(TODAY, 15) not in {iv.start for iv in inputs.busy}  # bob's event
    by_id = {t.id: t for t in inputs.tasks}
    assert set(by_id) == {first.id, prep.id, after.id}
    assert by_id[first.id].remaining_minutes == 90
    assert by_id[prep.id].remaining_minutes == 360 and by_id[prep.id].estimate_assumed
    assert by_id[prep.id].exam_at == at(d(4), 10)
    assert by_id[after.id].depends_on == (first.id,)
    assert by_id[after.id].due_has_time is False
    assert inputs.timezone == "Asia/Dhaka"
    assert inputs.prefs.focus_end == time(21, 0)


async def test_parent_with_pending_subtasks_is_a_container(db_session: AsyncSession) -> None:
    s = db_session
    user = await make_user(s)
    parent = await add_task(s, user, "project", estimated_minutes=600)
    child = await add_task(s, user, "step", parent_task_id=parent.id, estimated_minutes=30)
    waiting = await add_task(s, user, "after project")
    s.add(TaskDependency(user_id=user.id, task_id=waiting.id, depends_on_task_id=parent.id))
    await s.flush()
    inputs = await collect_inputs(s, make_settings(), user.id, TODAY, 1, NOW)
    by_id = {t.id: t for t in inputs.tasks}
    assert parent.id not in by_id
    assert by_id[waiting.id].depends_on == (child.id,)


def test_remaining_minutes_rules() -> None:
    from app.domain.contracts import PlanningPrefs

    prefs = PlanningPrefs()
    assert remaining_minutes(
        Task(
            title="a",
            estimated_minutes=100,
            spent_minutes=40,
            progress_percent=0,
            status=TaskStatus.TODO,
            kind=TaskKind.TASK,
        ),
        prefs,
    ) == (60, False)
    assert remaining_minutes(
        Task(
            title="a",
            estimated_minutes=100,
            spent_minutes=0,
            progress_percent=75,
            status=TaskStatus.TODO,
            kind=TaskKind.TASK,
        ),
        prefs,
    ) == (25, False)
    assert remaining_minutes(
        Task(
            title="a",
            estimated_minutes=None,
            spent_minutes=0,
            progress_percent=50,
            status=TaskStatus.TODO,
            kind=TaskKind.TASK,
        ),
        prefs,
    ) == (30, True)
    assert remaining_minutes(
        Task(
            title="a",
            estimated_minutes=60,
            spent_minutes=90,
            progress_percent=50,
            status=TaskStatus.TODO,
            kind=TaskKind.TASK,
        ),
        prefs,
    ) == (30, False)


# --- generate ------------------------------------------------------------------------------------


async def test_generate_writes_blocks_header_and_snapshot(db_session: AsyncSession) -> None:
    s = db_session
    user = await make_user(s)
    task = await add_task(s, user, "Essay", estimated_minutes=120, due_at=at(d(1), 17))
    event = await add_event(s, user, at(TODAY, 10), at(TODAY, 11))
    event_before = (event.title, utc(event.starts_at), utc(event.ends_at), event.status)
    outcome = await service(s, user).generate(TODAY, 2, trigger="api")
    assert outcome.changed
    blocks = await active_blocks(s, user)
    assert [b.planned_minutes for b in blocks if b.kind == PlanBlockKind.TASK]
    assert sum(b.planned_minutes for b in blocks if b.task_id == task.id) == 120
    for b in blocks:
        assert b.explanation
        assert not (utc(b.starts_at) < at(TODAY, 11, 10) and utc(b.ends_at) > at(TODAY, 9, 50))
    plan = await plan_row(s, user, TODAY)
    assert plan.revision == 1
    assert plan.inputs_hash == outcome.result.inputs_hash
    assert plan.timezone == "Asia/Dhaka"
    assert plan.blocks and plan.blocks[0]["title"] == "Essay"
    assert plan.blocks[0]["start"] == "09:10"
    assert plan.capacity_minutes is not None and plan.planned_minutes == 120
    await s.refresh(task)
    assert task.last_planned_at is not None
    # Guarantee 6: the commitment is untouched.
    await s.refresh(event)
    assert (event.title, utc(event.starts_at), utc(event.ends_at), event.status) == event_before


async def test_unchanged_inputs_write_nothing(db_session: AsyncSession) -> None:
    s = db_session
    user = await make_user(s)
    await add_task(s, user, "A", estimated_minutes=200)
    await add_task(s, user, "B", estimated_minutes=90, due_at=at(d(2), 12))
    svc = service(s, user)
    first = await svc.generate(TODAY, 3)
    assert first.changed
    snapshot = [
        (b.id, b.status, utc(b.starts_at), b.updated_at) for b in await active_blocks(s, user)
    ]
    revision = (await plan_row(s, user, TODAY)).revision
    # Later the same day: the same inputs (proposed blocks are the engine's own output).
    again = await service(s, user, NOW + timedelta(minutes=7)).generate(TODAY, 3)
    assert not again.changed
    assert [
        (b.id, b.status, utc(b.starts_at), b.updated_at) for b in await active_blocks(s, user)
    ] == snapshot
    assert (await plan_row(s, user, TODAY)).revision == revision
    assert not s.dirty and not s.new


async def test_new_event_moves_only_the_conflicting_block(db_session: AsyncSession) -> None:
    s = db_session
    user = await make_user(s)
    for title in ("A", "B", "C"):
        await add_task(s, user, title, estimated_minutes=60)
    svc = service(s, user)
    await svc.generate(TODAY, 2)
    before = {
        b.id: utc(b.starts_at) for b in await active_blocks(s, user) if b.kind == PlanBlockKind.TASK
    }
    first = min(before, key=lambda k: before[k])
    start = before[first]
    await add_event(s, user, start, start + timedelta(minutes=30))
    outcome = await svc.generate(TODAY, 2)
    assert outcome.changed
    assert outcome.moved_block_ids == (first,)
    moved = await s.get(PlanBlock, first)
    assert moved is not None and moved.status == PlanBlockStatus.MOVED
    after = {
        b.id: utc(b.starts_at) for b in await active_blocks(s, user) if b.kind == PlanBlockKind.TASK
    }
    for block_id, starts in before.items():
        if block_id != first:
            assert after[block_id] == starts
    replacement = [
        b
        for b in await active_blocks(s, user)
        if b.id not in before and b.kind == PlanBlockKind.TASK
    ]
    assert len(replacement) == 1
    assert replacement[0].move_count == 1
    assert utc(replacement[0].moved_from_starts_at) == start  # type: ignore[arg-type]
    assert "moved_due_to_conflict" in replacement[0].reason_codes
    assert (await plan_row(s, user, TODAY)).revision == 2


async def test_done_task_cancels_its_future_blocks(db_session: AsyncSession) -> None:
    s = db_session
    user = await make_user(s)
    task = await add_task(s, user, "A")
    svc = service(s, user)
    await svc.generate(TODAY, 1)
    block_id = (await active_blocks(s, user))[0].id
    task.status = TaskStatus.DONE
    await s.flush()
    await svc.generate(TODAY, 1)
    row = await s.get(PlanBlock, block_id)
    assert row is not None and row.status == PlanBlockStatus.CANCELLED
    assert (await plan_row(s, user, TODAY)).blocks == []


async def test_force_reshuffle_rewrites_and_reuses_rows(db_session: AsyncSession) -> None:
    s = db_session
    user = await make_user(s)
    await add_task(s, user, "A", estimated_minutes=120)
    svc = service(s, user)
    await svc.generate(TODAY, 1)
    outcome = await svc.generate(TODAY, 1, force_reshuffle=True)
    assert outcome.changed
    rows = list(await s.scalars(select(PlanBlock).where(PlanBlock.user_id == user.id)))
    keys = [(r.plan_id, r.kind, r.task_id, utc(r.starts_at)) for r in rows]
    assert len(keys) == len(set(keys))
    assert (await plan_row(s, user, TODAY)).revision == 2


async def test_past_days_are_never_regenerated(db_session: AsyncSession) -> None:
    s = db_session
    user = await make_user(s)
    await add_task(s, user, "A")
    outcome = await service(s, user).generate(d(-2), 1)
    assert outcome.result.days == (TODAY,)
    assert (
        await s.scalar(select(func.count()).select_from(Schedule).where(Schedule.plan_date < TODAY))
        == 0
    )


async def test_hints_are_validated_stored_and_reused(db_session: AsyncSession) -> None:
    s = db_session
    user = await make_user(s)
    other = await make_user(s, "bob@example.com")
    due = at(d(2), 12)
    a = await add_task(s, user, "A", due_at=due, created_at=NOW - timedelta(hours=2))
    b = await add_task(s, user, "B", due_at=due, created_at=NOW - timedelta(hours=1))
    foreign = await add_task(s, other, "X")
    svc = service(s, user)
    await svc.generate(
        TODAY,
        1,
        hints=[PriorityHint(b.id, 1, "user said so"), PriorityHint(foreign.id, 1, "x")],
    )
    plan = await plan_row(s, user, TODAY)
    assert plan.meta["hints"] == [{"task_id": str(b.id), "boost": 1, "reason": "user said so"}]
    first = (await active_blocks(s, user))[0]
    assert first.task_id == b.id
    # A later regeneration without hints keeps them; [] clears them.
    await svc.generate(TODAY, 1, force_reshuffle=True)
    assert (await active_blocks(s, user))[0].task_id == b.id
    await svc.generate(TODAY, 1, force_reshuffle=True, hints=[])
    assert (await plan_row(s, user, TODAY)).meta["hints"] == []
    assert (await active_blocks(s, user))[0].task_id == a.id


async def test_overload_and_warnings_are_stored(db_session: AsyncSession) -> None:
    s = db_session
    user = await make_user(s)
    await add_task(s, user, "Huge", estimated_minutes=900, due_at=at(TODAY, 20))
    outcome = await service(s, user).generate(TODAY, 1)
    codes = {w.code for w in outcome.result.warnings}
    assert {"overloaded", "deadline_risk"} <= codes
    overloaded = next(w for w in outcome.result.warnings if w.code == "overloaded")
    deficit = overloaded.detail["deficit_minutes"]
    assert isinstance(deficit, int) and deficit > 0
    plan = await plan_row(s, user, TODAY)
    assert plan.overload_minutes == deficit
    assert {w["code"] for w in plan.meta["warnings"]} >= {"overloaded", "deadline_risk"}
    assert plan.meta["unscheduled"][0]["reason"] == "no_capacity_before_due"
    assert plan.meta["requires_confirmation"]


# --- block operations ---------------------------------------------------------------------------


async def test_move_block_exact_pins_and_refuses_conflicts(db_session: AsyncSession) -> None:
    s = db_session
    user = await make_user(s)
    await add_task(s, user, "A")
    svc = service(s, user)
    await svc.generate(TODAY, 2)
    block = (await active_blocks(s, user))[0]
    await add_event(s, user, at(d(1), 10), at(d(1), 11))
    with pytest.raises(BlockConflictError) as info:
        await svc.move_block(block.id, to="exact", starts_at=at(d(1), 10, 30))
    assert info.value.details[0]["kind"] == "calendar_event"
    with pytest.raises(Exception, match="past"):
        await svc.move_block(block.id, to="exact", starts_at=NOW - timedelta(hours=1))
    moved = await svc.move_block(block.id, to="exact", starts_at=at(d(1), 15))
    assert moved.pinned and utc(moved.starts_at) == at(d(1), 15)
    assert moved.move_count == 1
    assert (await plan_row(s, user, d(1))).id == moved.plan_id
    assert (await plan_row(s, user, d(1))).blocks[0]["start"] == "15:00"
    # Pinned: regeneration never moves it.
    await svc.generate(TODAY, 2)
    row = await s.get(PlanBlock, block.id)
    assert row is not None and utc(row.starts_at) == at(d(1), 15)


async def test_move_block_next_free_and_tomorrow(db_session: AsyncSession) -> None:
    s = db_session
    user = await make_user(s)
    await add_task(s, user, "A")
    await add_task(s, user, "B")
    svc = service(s, user)
    await svc.generate(TODAY, 2)
    first, second = [b for b in await active_blocks(s, user) if b.kind == PlanBlockKind.TASK][:2]
    nxt = await svc.move_block(first.id, to="next_free")
    assert utc(nxt.starts_at) > utc(second.starts_at)
    assert not nxt.pinned
    tomorrow = await svc.move_block(second.id, to="tomorrow")
    assert utc(tomorrow.starts_at) == at(d(1), 9)
    with pytest.raises(BlockNotFoundError):
        await svc.move_block(uuid.uuid4(), to="tomorrow")


async def test_block_status_pin_confirm_and_explain(db_session: AsyncSession) -> None:
    s = db_session
    user = await make_user(s)
    await add_task(s, user, "A", due_at=at(d(1), 12), priority=Priority.HIGH)
    svc = service(s, user)
    await svc.generate(TODAY, 1)
    block = (await active_blocks(s, user))[0]
    reasons = dict(await svc.explain_block(block.id))
    assert "due_soon" in reasons and "Wed 23 Dec 12:00" in reasons["due_soon"]
    assert "priority" in reasons
    assert await svc.confirm_day(TODAY) == 1
    assert (await plan_row(s, user, TODAY)).status.value == "active"
    pinned = await svc.pin_block(block.id, True)
    assert pinned.pinned
    assert "user_pinned" in dict(await svc.explain_block(block.id))
    done = await svc.set_block_status(block.id, PlanBlockStatus.DONE)
    assert done.completed_at is not None and done.actual_minutes == 60
    assert (await plan_row(s, user, TODAY)).needs_regeneration
    with pytest.raises(InvalidBlockOperationError):
        await svc.move_block(block.id, to="next_free")
    with pytest.raises(Exception, match="directly"):
        await svc.set_block_status(block.id, PlanBlockStatus.MOVED)


async def test_set_capacity_marks_dirty_and_limits_the_day(db_session: AsyncSession) -> None:
    s = db_session
    user = await make_user(s)
    await add_task(s, user, "A", estimated_minutes=180)
    svc = service(s, user)
    await svc.generate(TODAY, 2)
    plan = await svc.set_capacity(TODAY, 60)
    assert plan.needs_regeneration and plan.capacity_override_minutes == 60
    await svc.generate(TODAY, 2)
    today_minutes = sum(
        b.planned_minutes
        for b in await active_blocks(s, user)
        if b.kind == PlanBlockKind.TASK and utc(b.starts_at) < at(d(1), 0)
    )
    assert today_minutes == 60
    with pytest.raises(Exception, match="Past"):
        await svc.set_capacity(d(-1), 60)


async def test_carry_over_moves_unfinished_blocks_to_tomorrow(db_session: AsyncSession) -> None:
    s = db_session
    user = await make_user(s)
    task = await add_task(s, user, "A", estimated_minutes=60, due_at=at(d(3), 12))
    svc = service(s, user)
    await svc.generate(TODAY, 3)
    block = (await active_blocks(s, user))[0]
    evening = service(s, user, at(TODAY, 21, 30))
    result = await evening.carry_over_unfinished(None, "tomorrow")
    assert result.carried_block_ids == (block.id,)
    assert result.task_ids == (task.id,)
    assert result.plan is not None and result.plan.changed
    row = await s.get(PlanBlock, block.id)
    assert row is not None and row.status == PlanBlockStatus.MOVED
    await s.refresh(task)
    assert task.reschedule_count == 1
    assert task.due_at is not None and utc(task.due_at) == at(d(3), 12)  # never changed
    new = [b for b in await active_blocks(s, user) if b.task_id == task.id]
    assert new and all(utc(b.starts_at) >= at(d(1), 0) for b in new)
    assert "carried_over" in new[0].reason_codes
    empty = await evening.carry_over_unfinished(d(2), "next_free")
    assert empty.carried_block_ids == () and empty.plan is None


async def test_regenerate_dirty_debounces_and_clears_past(db_session: AsyncSession) -> None:
    s = db_session
    user = await make_user(s)
    await add_task(s, user, "A")
    svc = service(s, user)
    await svc.generate(TODAY, 2)
    s.add(Schedule(user_id=user.id, plan_date=d(-3), needs_regeneration=True, dirty_since=NOW))
    await mark_plans_dirty(s, user.id, from_day=TODAY, now=NOW)
    await s.flush()
    assert await svc.regenerate_dirty(deadline=float("inf")) == 0  # dirty < 5 minutes
    past = await plan_row(s, user, d(-3))
    assert not past.needs_regeneration
    later = service(s, user, NOW + timedelta(minutes=6))
    assert await later.regenerate_dirty(deadline=float("inf")) == 2
    assert not (await plan_row(s, user, TODAY)).needs_regeneration
    assert await later.regenerate_dirty(deadline=0.0) == 0


# --- preferences ---------------------------------------------------------------------------------


async def test_preferences_defaults_update_and_revision_conflict(db_session: AsyncSession) -> None:
    s = db_session
    user = await make_user(s)
    prefs = await load_prefs(s, make_settings(), user.id)
    assert prefs.focus_start == time(9, 0) and prefs.focus_end == time(21, 0)
    await service(s, user).generate(TODAY, 1)
    row = await update_prefs(
        s,
        user.id,
        {"buffer_minutes": 20, "weekday_overrides": {"5": None}, "breaks": []},
        0,
        now=NOW,
    )
    assert row.revision == 1 and row.buffer_minutes == 20
    assert row.weekday_overrides == {"5": None} and row.breaks == []
    loaded = await load_prefs(s, make_settings(), user.id)
    assert loaded.weekday_overrides == {5: None} and loaded.breaks == ()
    assert (await plan_row(s, user, TODAY)).needs_regeneration
    with pytest.raises(RevisionConflictError):
        await update_prefs(s, user.id, {"buffer_minutes": 5}, 0)
    with pytest.raises(PreferencesError):
        await update_prefs(s, user.id, {"focus_start": "22:00"}, None)
    with pytest.raises(PreferencesError):
        await update_prefs(s, user.id, {"min_block_minutes": 100, "max_block_minutes": 60}, None)
    with pytest.raises(PreferencesError):
        await update_prefs(s, user.id, {"buffer_minutes": 500}, None)
    with pytest.raises(PreferencesError):
        await update_prefs(s, user.id, {"weekday_overrides": {"9": None}}, None)
    assert await s.scalar(select(func.count()).select_from(PlanningPreferences)) == 1


# --- tools ---------------------------------------------------------------------------------------


async def test_planning_tools_end_to_end(db_session: AsyncSession) -> None:
    s = db_session
    user = await make_user(s)
    task = await add_task(s, user, "Report", estimated_minutes=90, due_at=at(d(1), 17))
    c = ctx(s, user)
    empty = await get_plan(c, GetPlanArgs())
    assert "generate_plan" in empty["note"]
    generated = await generate_plan(c, GeneratePlanArgs(days=2))
    assert generated["changed"] is True
    block = generated["days"][0]["blocks"][0]
    assert block["title"] == "Report" and block["start_local"] == "09:10"
    read = await get_plan(c, GetPlanArgs(days=2))
    assert read["days"][0]["generated"] and len(read["days"]) == 2
    block_id = uuid.UUID(block["id"])
    explained = await explain_plan_block(c, BlockArgs(block_id=block_id))
    assert {r["code"] for r in explained["reasons"]} >= {"due_soon", "earliest_free_slot"}
    moved = await move_plan_block(
        c, MovePlanBlockArgs(block_id=block_id, to="exact", starts_at_local=f"{d(1)}T10:00")
    )
    assert moved["block"]["start_local"] == "10:00" and moved["pinned"]
    with pytest.raises(ToolError, match="required"):
        await move_plan_block(c, MovePlanBlockArgs(block_id=block_id, to="exact"))
    await add_event(s, user, at(d(1), 14), at(d(1), 15))
    with pytest.raises(ToolError, match="calendar_event"):
        await move_plan_block(
            c, MovePlanBlockArgs(block_id=block_id, to="exact", starts_at_local=f"{d(1)}T14:30")
        )
    pinned = await pin_plan_block(c, PinPlanBlockArgs(block_id=block_id, pinned=False))
    assert pinned["block"]["pinned"] is False
    confirmed = await confirm_plan(c, DateArgs(date=d(1)))
    assert confirmed["confirmed_blocks"] == 1
    load = await get_workload(c, WorkloadArgs(days=3))
    assert len(load["days"]) == 3
    capped = await set_day_capacity(c, SetDayCapacityArgs(date=d(2), minutes=30))
    assert capped["capacity_override_minutes"] == 30
    prefs = await get_planning_preferences(c, NoArgs())
    assert prefs["preferences"]["focus_start"] == "09:00"
    updated = await update_planning_preferences(c, PlanningPreferencesPatch(buffer_minutes=15))
    assert updated["preferences"]["buffer_minutes"] == 15
    with pytest.raises(ToolError):
        await update_planning_preferences(c, PlanningPreferencesPatch())
    carried = await carry_over_unfinished(c, CarryOverArgs(from_date=d(1)))
    assert carried["carried_blocks"] == 1 and carried["tasks"][0]["task_id"] == str(task.id)
    with pytest.raises(ToolError, match="not found"):
        await explain_plan_block(c, BlockArgs(block_id=uuid.uuid4()))


async def test_tools_are_scoped_to_the_user(db_session: AsyncSession) -> None:
    s = db_session
    alice = await make_user(s)
    bob = await make_user(s, "bob@example.com")
    await add_task(s, alice, "Alice's")
    await generate_plan(ctx(s, alice), GeneratePlanArgs())
    block = (await active_blocks(s, alice))[0]
    bob_ctx = ctx(s, bob)
    for call in (
        explain_plan_block(bob_ctx, BlockArgs(block_id=block.id)),
        pin_plan_block(bob_ctx, PinPlanBlockArgs(block_id=block.id, pinned=True)),
        move_plan_block(bob_ctx, MovePlanBlockArgs(block_id=block.id, to="tomorrow")),
    ):
        with pytest.raises(ToolError, match="not found"):
            await call
    assert (await get_plan(bob_ctx, GetPlanArgs()))["days"][0]["blocks"] == []
    generated = await generate_plan(bob_ctx, GeneratePlanArgs())
    assert generated["days"][0]["blocks"] == []


def test_tool_specs_are_well_formed() -> None:
    names = {t.name for t in TOOLS}
    assert names == {
        "get_plan",
        "generate_plan",
        "move_plan_block",
        "pin_plan_block",
        "confirm_plan",
        "explain_plan_block",
        "get_workload",
        "set_day_capacity",
        "carry_over_unfinished",
        "get_planning_preferences",
        "update_planning_preferences",
    }
    for spec in TOOLS:
        assert spec.action_label
        assert not spec.requires_approval
        assert spec.args_model.model_json_schema().get("additionalProperties") is False
        if spec.name.startswith(("get_", "explain_")):
            assert spec.access == "read"
        else:
            assert spec.access == "write"


# --- job -----------------------------------------------------------------------------------------


def job_ctx(s: AsyncSession, user: User, *, run_key: str | None, now: datetime = NOW) -> JobContext:
    clock = iter(range(1000))
    return JobContext(
        session=s,
        settings=make_settings(),
        user_id=user.id,
        bot=None,  # type: ignore[arg-type]
        now=lambda: now,
        monotonic=lambda: float(next(clock)),
        deadline=500.0,
        trigger=AutomationTrigger.MANUAL,
        run_id=uuid.uuid4(),
        scheduled_for=now,
        run_key=run_key,
    )


async def test_plan_generation_job_daily_and_dirty(session_factory: Factory) -> None:
    async with session_factory() as s:
        user = await make_user(s)
        await add_task(s, user, "A")
        await s.commit()
    async with session_factory() as s:
        result = await jobs.run(job_ctx(s, user, run_key=TODAY.isoformat()))
        assert result.status == "succeeded"
        assert result.details["daily_changed"] is True
        assert result.items == 7
    async with session_factory() as s:
        # Same inputs: nothing written.
        again = await jobs.run(job_ctx(s, user, run_key=TODAY.isoformat()))
        assert again.details["daily_changed"] is False and again.items == 0
        await add_task(s, user, "B")
        await mark_plans_dirty(s, user.id, from_day=TODAY, now=NOW)
        await s.commit()
    async with session_factory() as s:
        later = NOW + timedelta(minutes=10)
        dirty = await jobs.run(job_ctx(s, user, run_key=None, now=later))
        assert "daily_changed" not in dirty.details
        assert dirty.details["dirty_regenerated"] == 7
    async with session_factory() as s:
        count = await s.scalar(
            select(func.count()).select_from(Schedule).where(Schedule.needs_regeneration.is_(True))
        )
        assert count == 0
        blocks = await active_blocks(s, user)
        assert {b.task_id for b in blocks if b.task_id} and len(blocks) >= 2


# --- PostgreSQL concurrency (PLAN6 K.6) -------------------------------------------------------


@pytest.mark.postgres
async def test_concurrent_generate_is_serialized_on_postgres(
    request: pytest.FixtureRequest,
) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    url = request.getfixturevalue("migrated_postgres_url")
    engine_a = create_async_engine(url, poolclass=NullPool)
    engine_b = create_async_engine(url, poolclass=NullPool)
    factory_a = async_sessionmaker(engine_a, expire_on_commit=False)
    factory_b = async_sessionmaker(engine_b, expire_on_commit=False)
    try:
        async with factory_a() as s:
            user = await make_user(s, f"{uuid.uuid4().hex[:8]}@example.com")
            for title in ("A", "B", "C"):
                await add_task(s, user, title, estimated_minutes=90)
            await s.commit()

        async def run(factory: Factory) -> None:
            async with factory() as s:
                svc = service(s, user)
                await svc.generate(TODAY, 2, force_reshuffle=True, commit=True)

        await asyncio.gather(run(factory_a), run(factory_b))
        async with factory_a() as s:
            plans = list(
                await s.scalars(
                    select(Schedule).where(Schedule.user_id == user.id).order_by(Schedule.plan_date)
                )
            )
            assert [p.plan_date for p in plans] == [TODAY, d(1)]
            assert plans[0].revision == 2
            rows = list(await s.scalars(select(PlanBlock).where(PlanBlock.user_id == user.id)))
            active = [
                r
                for r in rows
                if r.status not in (PlanBlockStatus.MOVED, PlanBlockStatus.CANCELLED)
            ]
            assert sum(r.planned_minutes for r in active if r.kind == PlanBlockKind.TASK) == 270
            spans = sorted((r.starts_at, r.ends_at) for r in active)
            for (_, end), (start, _) in itertools.pairwise(spans):
                assert end <= start
    finally:
        async with engine_a.begin() as conn:
            from sqlalchemy import text

            from app.database.base import Base

            tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
            await conn.execute(text(f"TRUNCATE {tables} CASCADE"))
        await engine_a.dispose()
        await engine_b.dispose()

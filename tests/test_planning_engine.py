"""The pure planning engine (PLAN6 C.2/C.3): every guarantee, the stability rules and the
listed edge cases, in Asia/Dhaka and in a DST zone. No database.

``assert_invariants`` is shared with the randomized tests (test_planning_invariants.py).
"""

import itertools
import uuid
from collections import defaultdict
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from app.domain.contracts import (
    DayOverrideJSON,
    ExistingBlock,
    Interval,
    PlanningInputs,
    PlanningPrefs,
    PlanResult,
    PriorityHint,
    TaskCandidate,
    TimeWindowJSON,
)
from app.models.enums import PlanBlockKind, PlanBlockStatus, Priority, TaskKind, TaskStatus
from app.planning.engine import (
    BUFFERED_KINDS,
    build_plan,
    ceil_minutes,
    compute_inputs_hash,
    day_bounds,
    find_slot,
    focus_window,
    local_date,
    minutes_between,
    overlaps,
    preference_windows,
    task_deadline,
)
from app.planning.explain import REASON_ORDER, explain_codes, explanation_text, render_reason

DHAKA = "Asia/Dhaka"
TZ = ZoneInfo(DHAKA)
# 2026-12-22 09:00 in Dhaka (+06:00), a Tuesday.
NOW = datetime(2026, 12, 22, 3, 0, tzinfo=UTC)
TODAY = date(2026, 12, 22)
USER = uuid.UUID(int=1)


def at(day: date, hh: int, mm: int = 0, zone: ZoneInfo = TZ) -> datetime:
    return datetime.combine(day, time(hh, mm), tzinfo=zone).astimezone(UTC)


def d(offset: int) -> date:
    return TODAY + timedelta(days=offset)


_counter = iter(range(10_000, 10_000_000))


def tid() -> uuid.UUID:
    return uuid.UUID(int=next(_counter))


def task(
    minutes: int = 60,
    *,
    due: datetime | None = None,
    due_has_time: bool = True,
    kind: TaskKind = TaskKind.TASK,
    priority: Priority = Priority.MEDIUM,
    deps: tuple[uuid.UUID, ...] = (),
    exam_at: datetime | None = None,
    not_before: datetime | None = None,
    status: TaskStatus = TaskStatus.TODO,
    assumed: bool = False,
    reschedule_count: int = 0,
    created: datetime | None = None,
    id: uuid.UUID | None = None,
) -> TaskCandidate:
    return TaskCandidate(
        id=id or tid(),
        title="t",
        kind=kind,
        category=None,
        priority=priority,
        status=status,
        due_at=due,
        due_has_time=due_has_time,
        not_before=not_before,
        remaining_minutes=minutes,
        estimate_assumed=assumed,
        depends_on=deps,
        schedule_item_id=uuid.uuid4() if exam_at else None,
        exam_at=exam_at,
        reschedule_count=reschedule_count,
        created_at=created or NOW - timedelta(days=1),
    )


def busy(start: datetime, end: datetime, kind: Any = "calendar_event") -> Interval:
    return Interval(start=start, end=end, kind=kind, fixed=True, ref_type=kind, ref_id=tid())


def block(
    t: TaskCandidate | None,
    start: datetime,
    end: datetime,
    *,
    status: PlanBlockStatus = PlanBlockStatus.PROPOSED,
    pinned: bool = False,
    kind: PlanBlockKind = PlanBlockKind.TASK,
) -> ExistingBlock:
    return ExistingBlock(
        id=tid(),
        task_id=t.id if t is not None else None,
        kind=kind,
        status=status,
        starts_at=start,
        ends_at=end,
        pinned=pinned,
    )


def make_inputs(
    tasks: tuple[TaskCandidate, ...] = (),
    busy_: tuple[Interval, ...] = (),
    existing: tuple[ExistingBlock, ...] = (),
    *,
    prefs: PlanningPrefs | None = None,
    days: int = 7,
    now: datetime = NOW,
    start: date | None = None,
    tz: str = DHAKA,
    overrides: dict[date, int] | None = None,
    hints: tuple[PriorityHint, ...] = (),
    force: bool = False,
) -> PlanningInputs:
    zone = ZoneInfo(tz)
    return PlanningInputs(
        user_id=USER,
        timezone=tz,
        now=now,
        start_date=start or local_date(now, zone),
        days=days,
        prefs=prefs or PlanningPrefs(),
        busy=busy_,
        tasks=tasks,
        existing_blocks=existing,
        capacity_overrides=overrides or {},
        hints=hints,
        force_reshuffle=force,
    )


def task_blocks(result: PlanResult, t: TaskCandidate | None = None) -> list[Any]:
    return [
        b
        for b in result.blocks
        if b.kind == PlanBlockKind.TASK and (t is None or b.task_id == t.id)
    ]


def minutes_of(result: PlanResult, t: TaskCandidate) -> int:
    return sum(b.minutes for b in task_blocks(result, t))


def unscheduled_reason(result: PlanResult, t: TaskCandidate) -> str | None:
    for u in result.unscheduled:
        if u.task_id == t.id:
            return u.reason
    return None


def codes(result: PlanResult) -> set[str]:
    return {w.code for w in result.warnings}


# --- invariants (shared with the randomized tests) ----------------------------------------------


def assert_invariants(inputs: PlanningInputs, result: PlanResult) -> None:
    """C.2 guarantees 1-5 for a plan built without existing blocks."""
    zone = ZoneInfo(inputs.timezone)
    prefs = inputs.prefs
    now = inputs.now
    tasks = {t.id: t for t in inputs.tasks}
    new = [b for b in result.blocks if b.kept_block_id is None]
    planned_days = set(result.days)
    # Blocks never overlap each other and have sane shapes.
    ordered = sorted(result.blocks, key=lambda b: b.starts_at)
    for a, b in itertools.pairwise(ordered):
        assert a.ends_at <= b.starts_at, (a, b)
    for b in new:
        assert b.ends_at > b.starts_at
        assert b.minutes == minutes_between(b.starts_at, b.ends_at)
        assert b.minutes % 5 == 0
        assert b.starts_at >= now
        day = local_date(b.starts_at, zone)
        assert day in planned_days
        window = focus_window(prefs, day, zone)
        assert window is not None
        assert window[0] <= b.starts_at and b.ends_at <= window[1], (b, window)
        # 1. busy (buffered commitments), breaks and personal time.
        for iv in inputs.busy:
            padded = iv.padded(prefs.buffer_minutes) if iv.kind in BUFFERED_KINDS else iv
            assert not overlaps((b.starts_at, b.ends_at), (padded.start, padded.end)), (b, iv)
        for span in preference_windows(prefs, day, zone):
            assert not overlaps((b.starts_at, b.ends_at), span), (b, span)
        if b.kind == PlanBlockKind.TASK:
            assert b.task_id in tasks
            t = tasks[b.task_id]
            # 2. deadlines (overdue tasks are planned as early as possible instead).
            deadline = task_deadline(t, prefs, zone)
            if deadline is not None and deadline > now:
                assert b.ends_at <= deadline, (b, deadline)
            if t.not_before is not None:
                assert b.starts_at >= t.not_before
            assert b.minutes <= prefs.max_block_minutes
            # No block is shorter than min_block, unless the whole task is.
            whole = ceil_minutes(max(t.remaining_minutes, 0))
            assert b.minutes >= min(prefs.min_block_minutes, whole), (b, whole)
    # 3. dependencies.
    by_task: dict[uuid.UUID, list[Any]] = defaultdict(list)
    for b in result.blocks:
        if b.kind == PlanBlockKind.TASK and b.task_id is not None:
            by_task[b.task_id].append(b)
    for task_id, blocks in by_task.items():
        t = tasks[task_id]
        assert sum(b.minutes for b in blocks) <= max(t.remaining_minutes, 0) + 4
        for dep in t.depends_on:
            assert dep in tasks, "a task with an unplannable prerequisite was planned"
            assert dep not in {u.task_id for u in result.unscheduled}
            if by_task.get(dep):
                last = max(b.ends_at for b in by_task[dep])
                assert min(b.starts_at for b in blocks) >= last
    # 4. caps and utilization.
    loads = {load.date: load for load in result.loads}
    per_day: dict[date, int] = defaultdict(int)
    per_task_day: dict[tuple[uuid.UUID, date], int] = defaultdict(int)
    for b in new:
        if b.kind == PlanBlockKind.TASK and b.task_id is not None:
            day = local_date(b.starts_at, zone)
            per_day[day] += b.minutes
            per_task_day[(b.task_id, day)] += b.minutes
    for day, minutes in per_day.items():
        load = loads[day]
        assert minutes <= load.capacity_minutes, (day, minutes, load)
        assert minutes <= prefs.max_focus_minutes_per_day
        assert minutes <= load.free_minutes * prefs.max_utilization_percent // 100
        override = inputs.capacity_overrides.get(day)
        if override is not None:
            assert minutes <= override
    for minutes in per_task_day.values():
        assert minutes <= prefs.max_task_minutes_per_day
    # Breaks: no focus run (blocks less than a break apart) exceeds the maximum.
    gap = timedelta(minutes=prefs.break_minutes)
    work = sorted((b.starts_at, b.ends_at) for b in result.blocks if b.kind == PlanBlockKind.TASK)
    run = 0
    previous_end: datetime | None = None
    for start, end in work:
        if previous_end is not None and start - previous_end < gap:
            run += minutes_between(start, end)
        else:
            run = minutes_between(start, end)
        assert run <= prefs.max_continuous_focus_minutes, (start, run)
        previous_end = end
    for b in result.blocks:
        if b.kind == PlanBlockKind.BREAK:
            assert b.minutes == prefs.break_minutes
    # 5. determinism.
    assert build_plan(inputs) == result
    assert result.inputs_hash == compute_inputs_hash(inputs)


def as_existing(result: PlanResult) -> tuple[ExistingBlock, ...]:
    """The plan as stored (all proposed, fresh ids), for stability tests."""
    return tuple(
        ExistingBlock(
            id=tid(),
            task_id=b.task_id,
            kind=b.kind,
            status=PlanBlockStatus.PROPOSED,
            starts_at=b.starts_at,
            ends_at=b.ends_at,
            pinned=False,
        )
        for b in result.blocks
    )


def spans(result: PlanResult, kind: PlanBlockKind = PlanBlockKind.TASK) -> set[tuple[Any, ...]]:
    return {(b.task_id, b.starts_at, b.ends_at) for b in result.blocks if b.kind == kind}


# --- basics --------------------------------------------------------------------------------------


def test_single_task_is_placed_at_the_earliest_free_slot_after_the_lead_time() -> None:
    t = task(60)
    result = build_plan(make_inputs((t,)))
    blocks = task_blocks(result, t)
    assert [(b.starts_at, b.ends_at) for b in blocks] == [(at(TODAY, 9, 10), at(TODAY, 10, 10))]
    assert "earliest_free_slot" in blocks[0].reason_codes
    assert result.unscheduled == ()
    assert_invariants(make_inputs((t,)), result)


def test_no_tasks_gives_an_empty_plan_with_loads() -> None:
    result = build_plan(make_inputs(days=3))
    assert result.blocks == ()
    assert [load.date for load in result.loads] == [d(0), d(1), d(2)]
    # Today from 09:00: 12 h minus the 1 h lunch; capped at 360 by max focus.
    assert result.loads[0].free_minutes == 660
    assert result.loads[0].capacity_minutes == 360


def test_busy_time_is_avoided_with_buffers() -> None:
    t = task(90)
    meeting = busy(at(TODAY, 9, 30), at(TODAY, 10, 30))
    inputs = make_inputs((t,), (meeting,), days=1)
    result = build_plan(inputs)
    blocks = task_blocks(result, t)
    # 09:10-09:20 is too short; the buffer keeps 10:30-10:40 free.
    assert blocks[0].starts_at == at(TODAY, 10, 40)
    assert_invariants(inputs, result)


def test_personal_time_and_breaks_are_never_planned_over() -> None:
    prefs = PlanningPrefs(
        personal_time=(TimeWindowJSON(start=time(9, 0), end=time(12, 0), label="Gym"),),
    )
    t = task(180)
    inputs = make_inputs((t,), prefs=prefs, days=1)
    result = build_plan(inputs)
    for b in task_blocks(result, t):
        assert b.starts_at >= at(TODAY, 12)
        assert not overlaps((b.starts_at, b.ends_at), (at(TODAY, 13), at(TODAY, 14)))
    assert_invariants(inputs, result)


def test_long_work_gets_a_break_after_max_continuous_focus() -> None:
    prefs = PlanningPrefs(breaks=(), max_task_minutes_per_day=300, max_focus_minutes_per_day=300)
    t = task(240)
    inputs = make_inputs((t,), prefs=prefs, days=1)
    result = build_plan(inputs)
    blocks = sorted(task_blocks(result, t), key=lambda b: b.starts_at)
    assert len(blocks) >= 3
    breaks = [b for b in result.blocks if b.kind == PlanBlockKind.BREAK]
    assert breaks, "a break block is emitted between long runs"
    assert breaks[0].starts_at == blocks[0].ends_at
    assert breaks[0].reason_codes == ("focus_break",)
    assert_invariants(inputs, result)


def test_blocks_respect_min_and_max_block_size() -> None:
    prefs = PlanningPrefs(min_block_minutes=45, max_block_minutes=60)
    t = task(200)
    inputs = make_inputs((t,), prefs=prefs, days=2)
    result = build_plan(inputs)
    for b in task_blocks(result, t):
        assert 45 <= b.minutes <= 60
    assert minutes_of(result, t) == 200
    assert_invariants(inputs, result)


def test_short_task_below_min_block_is_still_planned() -> None:
    t = task(15)
    result = build_plan(make_inputs((t,), days=1))
    assert minutes_of(result, t) == 15


def test_odd_estimates_are_rounded_up_to_five_minutes() -> None:
    t = task(47)
    result = build_plan(make_inputs((t,), days=1))
    assert minutes_of(result, t) == 50


# --- prioritization ----------------------------------------------------------------------------


def test_earliest_deadline_first_beats_priority() -> None:
    later_urgent = task(90, due=at(d(5), 17), priority=Priority.URGENT)
    sooner_low = task(90, due=at(d(1), 17), priority=Priority.LOW)
    result = build_plan(make_inputs((later_urgent, sooner_low), days=1))
    first = min(task_blocks(result), key=lambda b: b.starts_at)
    assert first.task_id == sooner_low.id


def test_priority_breaks_ties_between_equal_deadlines() -> None:
    due = at(d(2), 17)
    low = task(60, due=due, priority=Priority.LOW)
    high = task(60, due=due, priority=Priority.HIGH)
    result = build_plan(make_inputs((low, high), days=1))
    first = min(task_blocks(result), key=lambda b: b.starts_at)
    assert first.task_id == high.id
    assert "priority" in first.reason_codes


def test_band_order_due_before_exam_prep_before_undated() -> None:
    undated = task(60, priority=Priority.URGENT)
    dated = task(60, due=at(d(10), 17))
    inputs = make_inputs((undated, dated), days=1)
    result = build_plan(inputs)
    first = min(task_blocks(result), key=lambda b: b.starts_at)
    assert first.task_id == dated.id


def test_hint_breaks_a_tie_but_never_crosses_a_deadline_band() -> None:
    due = at(d(2), 17)
    a = task(60, due=due, created=NOW - timedelta(days=3))
    b = task(60, due=due, created=NOW - timedelta(days=2))
    plain = build_plan(make_inputs((a, b), days=1))
    assert min(task_blocks(plain), key=lambda x: x.starts_at).task_id == a.id
    hinted = build_plan(make_inputs((a, b), days=1, hints=(PriorityHint(b.id, 1, "user"),)))
    assert min(task_blocks(hinted), key=lambda x: x.starts_at).task_id == b.id
    # A boosted undated task never jumps ahead of a task due within the horizon.
    undated = task(60)
    boosted = build_plan(
        make_inputs((a, undated), days=1, hints=(PriorityHint(undated.id, 1, "x"),))
    )
    assert min(task_blocks(boosted), key=lambda x: x.starts_at).task_id == a.id
    assert plain.inputs_hash != hinted.inputs_hash


# --- deadlines -----------------------------------------------------------------------------------


def test_no_block_ends_after_the_deadline() -> None:
    t = task(300, due=at(TODAY, 12))
    inputs = make_inputs((t,), days=3)
    result = build_plan(inputs)
    for b in task_blocks(result, t):
        assert b.ends_at <= at(TODAY, 12)
    assert unscheduled_reason(result, t) in ("no_capacity_before_due", "no_free_window")
    assert "deadline_risk" in codes(result)
    assert any(w.code == "extend_due" for w in result.requires_confirmation)
    assert_invariants(inputs, result)


def test_due_date_without_time_means_end_of_that_local_day() -> None:
    due = at(TODAY, 0)  # stored as a date
    t = task(600, due=due, due_has_time=False)
    zone = TZ
    assert task_deadline(t, PlanningPrefs(), zone) == at(TODAY, 23, 59)
    prefs = PlanningPrefs(max_task_minutes_per_day=720, max_focus_minutes_per_day=720)
    result = build_plan(make_inputs((t,), prefs=prefs, days=3))
    assert {local_date(b.starts_at, zone) for b in task_blocks(result, t)} == {TODAY}


def test_overdue_task_goes_first_today_with_a_warning() -> None:
    overdue = task(60, due=NOW - timedelta(days=1))
    other = task(60, due=at(d(1), 12), priority=Priority.URGENT)
    result = build_plan(make_inputs((overdue, other), days=2))
    first = min(task_blocks(result), key=lambda b: b.starts_at)
    assert first.task_id == overdue.id
    assert local_date(first.starts_at, TZ) == TODAY
    assert "overdue" in first.reason_codes
    assert any(w.code == "past_due" and w.task_id == overdue.id for w in result.warnings)


def test_daily_task_cap_spreads_a_long_task_over_days() -> None:
    t = task(400, due=at(d(4), 18))
    inputs = make_inputs((t,), days=5)
    result = build_plan(inputs)
    per_day: dict[date, int] = defaultdict(int)
    for b in task_blocks(result, t):
        per_day[local_date(b.starts_at, TZ)] += b.minutes
    assert max(per_day.values()) <= 180
    assert sum(per_day.values()) == 400
    later = [b for b in task_blocks(result, t) if local_date(b.starts_at, TZ) > TODAY]
    assert all("daily_task_cap" in b.reason_codes for b in later)
    assert_invariants(inputs, result)


# --- exam preparation ---------------------------------------------------------------------------


def test_exam_prep_is_spread_evenly_and_excludes_the_exam_day() -> None:
    exam = at(d(5), 10)
    prep = task(360, kind=TaskKind.EXAM_PREP, exam_at=exam)
    inputs = make_inputs((prep,), days=7)
    result = build_plan(inputs)
    per_day: dict[date, int] = defaultdict(int)
    for b in task_blocks(result, prep):
        per_day[local_date(b.starts_at, TZ)] += b.minutes
        assert "exam_prep_for" in b.reason_codes
        assert "spread_across_days" in b.reason_codes
    assert d(5) not in per_day
    # Lead 5 days ending the day before the exam: d(0)..d(4); 360/5 -> 75 (15-min steps).
    assert set(per_day) == {d(i) for i in range(5)}
    assert sum(per_day.values()) == 360
    assert all(60 <= m <= 75 for m in per_day.values())
    assert_invariants(inputs, result)


def test_exam_prep_without_excluding_the_exam_day_ends_two_hours_before() -> None:
    exam = at(d(1), 14)
    prefs = PlanningPrefs(exam_prep_exclude_exam_day=False, exam_prep_lead_days=1)
    prep = task(120, kind=TaskKind.EXAM_PREP, exam_at=exam)
    result = build_plan(make_inputs((prep,), prefs=prefs, days=3))
    blocks = task_blocks(result, prep)
    assert blocks
    assert all(local_date(b.starts_at, TZ) == d(1) for b in blocks)
    assert all(b.ends_at <= exam - timedelta(hours=2) for b in blocks)


def test_exam_prep_due_today_with_exclude_exam_day_cannot_be_planned() -> None:
    exam = at(TODAY, 16)
    prep = task(120, kind=TaskKind.EXAM_PREP, exam_at=exam)
    result = build_plan(make_inputs((prep,), days=2))
    assert task_blocks(result, prep) == []
    assert unscheduled_reason(result, prep) == "past_due"
    assert "deadline_risk" in codes(result)


def test_exam_in_the_past_gives_a_warning_and_no_prep() -> None:
    prep = task(120, kind=TaskKind.EXAM_PREP, exam_at=NOW - timedelta(hours=1))
    result = build_plan(make_inputs((prep,), days=2))
    assert task_blocks(result, prep) == []
    assert "exam_past" in codes(result)
    assert unscheduled_reason(result, prep) == "past_due"


def test_exam_far_beyond_the_horizon_defers_prep() -> None:
    prep = task(300, kind=TaskKind.EXAM_PREP, exam_at=at(d(9), 10))
    result = build_plan(make_inputs((prep,), days=6))
    # Lead days d(4)..d(8): 60 a day; d(4) and d(5) are within the horizon.
    per_day: dict[date, int] = defaultdict(int)
    for b in task_blocks(result, prep):
        per_day[local_date(b.starts_at, TZ)] += b.minutes
    assert per_day == {d(4): 60, d(5): 60}
    assert unscheduled_reason(result, prep) == "beyond_horizon"
    assert "deadline_risk" not in codes(result)


# --- dependencies --------------------------------------------------------------------------------


def test_dependent_task_starts_after_its_prerequisite_ends() -> None:
    first = task(150, due=at(d(3), 18))
    second = task(60, deps=(first.id,), due=at(d(1), 18), priority=Priority.URGENT)
    inputs = make_inputs((first, second), days=3)
    result = build_plan(inputs)
    last_first = max(b.ends_at for b in task_blocks(result, first))
    assert min(b.starts_at for b in task_blocks(result, second)) >= last_first
    assert all("after_dependency" in b.reason_codes for b in task_blocks(result, second))
    assert_invariants(inputs, result)


def test_prerequisite_that_does_not_fit_leaves_the_dependent_unscheduled() -> None:
    prefs = PlanningPrefs(max_task_minutes_per_day=60)
    big = task(600)
    after = task(30, deps=(big.id,))
    result = build_plan(make_inputs((big, after), prefs=prefs, days=2))
    assert task_blocks(result, after) == []
    assert unscheduled_reason(result, after) == "dependency_unmet"


def test_unplannable_prerequisite_blocks_the_dependent() -> None:
    blocked = task(30, status=TaskStatus.BLOCKED)
    after = task(30, deps=(blocked.id,))
    result = build_plan(make_inputs((blocked, after), days=1))
    assert unscheduled_reason(result, blocked) == "blocked"
    assert "blocked" in codes(result)
    assert unscheduled_reason(result, after) == "dependency_unmet"


def test_dependency_cycle_is_reported_defensively() -> None:
    a_id, b_id = tid(), tid()
    a = task(30, deps=(b_id,), id=a_id)
    b = task(30, deps=(a_id,), id=b_id)
    free = task(30)
    result = build_plan(make_inputs((a, b, free), days=1))
    assert unscheduled_reason(result, a) == "dependency_cycle"
    assert unscheduled_reason(result, b) == "dependency_cycle"
    assert "dependency_cycle" in codes(result)
    assert minutes_of(result, free) == 30


# --- capacity and overload --------------------------------------------------------------------


def test_capacity_override_limits_the_day_and_zero_means_nothing() -> None:
    t = task(300, due=at(d(3), 20))
    inputs = make_inputs((t,), days=3, overrides={d(0): 0, d(1): 60})
    result = build_plan(inputs)
    per_day: dict[date, int] = defaultdict(int)
    for b in task_blocks(result, t):
        per_day[local_date(b.starts_at, TZ)] += b.minutes
    assert per_day.get(d(0), 0) == 0
    assert per_day[d(1)] == 60
    assert all(
        "capacity_override" in b.reason_codes
        for b in task_blocks(result, t)
        if local_date(b.starts_at, TZ) == d(1)
    )
    assert result.loads[0].capacity_minutes == 0
    assert_invariants(inputs, result)


def test_overload_detection_uses_cumulative_deficit_math() -> None:
    prefs = PlanningPrefs(max_focus_minutes_per_day=120, max_task_minutes_per_day=720)
    # Day 0 capacity 120, day 1 capacity 120.
    a = task(200, due=at(d(0), 20))
    b = task(30, due=at(d(1), 20))
    result = build_plan(make_inputs((a, b), prefs=prefs, days=2))
    loads = {load.date: load for load in result.loads}
    assert loads[d(0)].capacity_minutes == 120
    assert loads[d(0)].demand_due_minutes == 200
    assert loads[d(0)].overload_minutes == 80  # 200 - 120
    # Cumulative: 230 demand vs 240 capacity -> no deficit on day 1.
    assert loads[d(1)].overload_minutes == 0
    overloaded = [w for w in result.warnings if w.code == "overloaded"]
    assert [(w.date, w.detail["deficit_minutes"]) for w in overloaded] == [(d(0), 80)]
    assert any(w.code == "drop_low_priority" for w in result.requires_confirmation) or any(
        w.code == "extend_due" for w in result.requires_confirmation
    )


def test_estimate_larger_than_the_horizon_capacity() -> None:
    t = task(5000, due=at(d(2), 20))
    inputs = make_inputs((t,), days=3)
    result = build_plan(inputs)
    assert minutes_of(result, t) == 3 * 180
    assert unscheduled_reason(result, t) == "no_capacity_before_due"
    assert "overloaded" in codes(result)
    assert "deadline_risk" in codes(result)
    assert_invariants(inputs, result)


def test_heavy_day_warning() -> None:
    long_meeting = busy(at(TODAY, 9), at(TODAY, 18), "schedule_item")
    t = task(120)
    prefs = PlanningPrefs(focus_end=time(23, 0))
    result = build_plan(make_inputs((t,), (long_meeting,), prefs=prefs, days=1))
    assert "heavy_day" in codes(result)


# --- windows and edge cases -------------------------------------------------------------------


def test_now_after_focus_end_gives_no_capacity_today() -> None:
    late = at(TODAY, 21, 30)
    t = task(60)
    result = build_plan(make_inputs((t,), now=late, days=2))
    assert result.loads[0].capacity_minutes == 0
    assert all(local_date(b.starts_at, TZ) == d(1) for b in task_blocks(result, t))


def test_fully_booked_day() -> None:
    allday = busy(at(TODAY, 8), at(TODAY, 22))
    t = task(60, due=at(TODAY, 23))
    result = build_plan(make_inputs((t,), (allday,), days=1))
    assert task_blocks(result) == []
    assert result.loads[0].free_minutes == 0
    assert unscheduled_reason(result, t) == "no_free_window"
    assert "deadline_risk" in codes(result)


def test_event_across_midnight_blocks_both_days() -> None:
    prefs = PlanningPrefs(focus_start=time(6, 0), focus_end=time(23, 59))
    night = busy(at(TODAY, 22), at(d(1), 8))
    t = task(600, due=at(d(1), 23))
    inputs = make_inputs((t,), (night,), prefs=prefs, days=2)
    result = build_plan(inputs)
    for b in task_blocks(result, t):
        assert not overlaps((b.starts_at, b.ends_at), (at(TODAY, 21, 50), at(d(1), 8, 10)))
    assert any(local_date(b.starts_at, TZ) == d(1) for b in task_blocks(result, t))
    assert_invariants(inputs, result)


def test_weekday_override_null_means_no_planning_that_day() -> None:
    wednesday = d(1).weekday()
    prefs = PlanningPrefs(
        weekday_overrides={
            wednesday: None,
            d(2).weekday(): DayOverrideJSON(start=time(14, 0), end=time(16, 0)),
        }
    )
    t = task(400)
    inputs = make_inputs((t,), prefs=prefs, days=3)
    result = build_plan(inputs)
    days_used = {local_date(b.starts_at, TZ) for b in task_blocks(result, t)}
    assert d(1) not in days_used
    for b in task_blocks(result, t):
        if local_date(b.starts_at, TZ) == d(2):
            assert at(d(2), 14) <= b.starts_at and b.ends_at <= at(d(2), 16)
    assert result.loads[1].capacity_minutes == 0
    assert_invariants(inputs, result)


def test_not_before_beyond_the_horizon() -> None:
    t = task(60, not_before=at(d(10), 9))
    result = build_plan(make_inputs((t,), days=3))
    assert task_blocks(result, t) == []
    assert unscheduled_reason(result, t) == "beyond_horizon"


def test_not_before_inside_the_horizon_is_respected() -> None:
    t = task(60, not_before=at(d(1), 15))
    result = build_plan(make_inputs((t,), days=3))
    assert task_blocks(result, t)[0].starts_at == at(d(1), 15)


def test_past_start_date_days_are_not_planned() -> None:
    t = task(60)
    result = build_plan(make_inputs((t,), start=d(-1), days=2))
    assert all(local_date(b.starts_at, TZ) == TODAY for b in task_blocks(result, t))
    assert result.loads[0].capacity_minutes == 0


def test_two_hundred_tasks() -> None:
    tasks = tuple(
        task(30 + (i % 5) * 15, due=at(d(i % 14), 20) if i % 3 else None) for i in range(220)
    )
    inputs = make_inputs(tasks, days=14)
    result = build_plan(inputs)
    assert task_blocks(result)
    assert_invariants(inputs, result)


def test_estimate_assumed_and_carried_over_reasons() -> None:
    t = task(60, assumed=True, reschedule_count=3)
    result = build_plan(make_inputs((t,), days=1))
    reasons = task_blocks(result, t)[0].reason_codes
    assert {"estimate_assumed", "carried_over", "moved_often"} <= set(reasons)


# --- existing blocks: pinned, confirmed, stability --------------------------------------------


def test_identical_inputs_give_identical_outputs() -> None:
    tasks = (task(120, due=at(d(2), 12)), task(90), task(200, due=at(d(4), 9)))
    inputs = make_inputs(tasks, (busy(at(TODAY, 15), at(TODAY, 16)),))
    assert build_plan(inputs) == build_plan(inputs)
    assert compute_inputs_hash(inputs) == compute_inputs_hash(replace(inputs))


def test_regeneration_with_its_own_output_keeps_every_block() -> None:
    tasks = (task(240, due=at(d(2), 12)), task(90), task(150, due=at(d(4), 9)))
    inputs = make_inputs(tasks, (busy(at(TODAY, 15), at(TODAY, 16)),))
    first = build_plan(inputs)
    second = build_plan(replace(inputs, existing_blocks=as_existing(first)))
    assert spans(second) == spans(first)
    assert spans(second, PlanBlockKind.BREAK) == spans(first, PlanBlockKind.BREAK)
    assert all(b.kept_block_id is not None for b in second.blocks)
    assert all("kept_from_previous_plan" in b.reason_codes for b in task_blocks(second))
    # The engine's own proposed blocks are not inputs: the hash is unchanged.
    assert second.inputs_hash == first.inputs_hash


def test_a_new_event_moves_only_the_conflicting_blocks() -> None:
    a, b, c = task(90, due=at(d(1), 20)), task(90, due=at(d(2), 20)), task(90)
    inputs = make_inputs((a, b, c), days=3)
    first = build_plan(inputs)
    existing = as_existing(first)
    target = min(task_blocks(first), key=lambda x: x.starts_at)
    event = busy(target.starts_at, target.ends_at)
    second = build_plan(replace(inputs, busy=(event,), existing_blocks=existing))
    kept = {x.kept_block_id for x in second.blocks if x.kept_block_id}
    moved = [e for e in existing if e.id not in kept and e.kind == PlanBlockKind.TASK]
    assert len(moved) == 1
    assert moved[0].starts_at == target.starts_at
    replacement = [x for x in task_blocks(second) if x.kept_block_id is None]
    assert replacement and all("moved_due_to_conflict" in x.reason_codes for x in replacement)
    assert replacement[0].moved_from == target.starts_at
    assert all(
        not overlaps((x.starts_at, x.ends_at), (event.start, event.end)) for x in replacement
    )


def test_task_done_or_shrunk_releases_its_blocks() -> None:
    a, b = task(180), task(60)
    inputs = make_inputs((a, b), days=2)
    first = build_plan(inputs)
    existing = as_existing(first)
    shrunk = replace(a, remaining_minutes=90)
    second = build_plan(replace(inputs, tasks=(shrunk,), existing_blocks=existing))
    assert task_blocks(second, b) == []  # b finished: its blocks are dropped
    assert minutes_of(second, shrunk) == 90


def test_force_reshuffle_does_not_keep_proposed_blocks() -> None:
    a = task(120)
    inputs = make_inputs((a,), days=2)
    first = build_plan(inputs)
    second = build_plan(replace(inputs, existing_blocks=as_existing(first), force_reshuffle=True))
    assert all(b.kept_block_id is None for b in task_blocks(second))
    assert spans(second) == spans(first)
    assert second.inputs_hash != first.inputs_hash


def test_pinned_block_is_never_moved_even_in_conflict() -> None:
    a = task(120)
    pinned = block(a, at(TODAY, 15), at(TODAY, 16), pinned=True)
    event = busy(at(TODAY, 15, 30), at(TODAY, 16, 30))
    result = build_plan(make_inputs((a,), (event,), (pinned,), days=1))
    kept = [b for b in result.blocks if b.kept_block_id == pinned.id]
    assert len(kept) == 1 and kept[0].starts_at == at(TODAY, 15)
    assert "pinned_conflict" in codes(result)
    assert any(w.code == "unpin_block" for w in result.requires_confirmation)
    # The pinned hour counts toward the task: only 60 more minutes are placed.
    assert minutes_of(result, a) == 120


def test_confirmed_block_in_conflict_becomes_movable() -> None:
    a = task(60)
    confirmed = block(a, at(TODAY, 15), at(TODAY, 16), status=PlanBlockStatus.CONFIRMED)
    event = busy(at(TODAY, 15), at(TODAY, 15, 30))
    result = build_plan(make_inputs((a,), (event,), (confirmed,), days=1))
    assert all(b.kept_block_id != confirmed.id for b in result.blocks)
    replacement = task_blocks(result, a)
    assert replacement and "moved_due_to_conflict" in replacement[0].reason_codes


def test_confirmed_block_without_conflict_is_kept() -> None:
    a = task(60)
    confirmed = block(a, at(TODAY, 15), at(TODAY, 16), status=PlanBlockStatus.CONFIRMED)
    result = build_plan(make_inputs((a,), (), (confirmed,), days=1))
    assert [b.kept_block_id for b in task_blocks(result, a)] == [confirmed.id]
    assert task_blocks(result, a)[0].reason_codes == ("user_confirmed",)


def test_past_and_done_blocks_are_kept_and_count_toward_the_day() -> None:
    later = NOW + timedelta(hours=5)  # 14:00
    a = task(60)
    done = block(a, at(TODAY, 9, 30), at(TODAY, 11), status=PlanBlockStatus.DONE)
    result = build_plan(make_inputs((a,), (), (done,), now=later, days=1))
    assert any(b.kept_block_id == done.id for b in result.blocks)
    # Done work counts toward max focus (360 - 90 = 270).
    assert result.loads[0].capacity_minutes <= 270


def test_blocks_of_finished_tasks_are_dropped() -> None:
    gone = task(60)
    stale = block(gone, at(TODAY, 15), at(TODAY, 16), pinned=True)
    result = build_plan(make_inputs((), (), (stale,), days=1))
    assert result.blocks == ()


def test_blocks_outside_the_planned_days_count_as_planned_work() -> None:
    a = task(120)
    tomorrow_block = block(a, at(d(1), 10), at(d(1), 11))
    result = build_plan(make_inputs((a,), (), (tomorrow_block,), days=1))
    assert minutes_of(result, a) == 60


# --- time zones ----------------------------------------------------------------------------------


def test_dhaka_local_windows_map_to_utc() -> None:
    window = focus_window(PlanningPrefs(), TODAY, TZ)
    assert window == (
        datetime(2026, 12, 22, 3, 0, tzinfo=UTC),
        datetime(2026, 12, 22, 15, 0, tzinfo=UTC),
    )


@pytest.mark.parametrize(
    ("day", "hours"),
    [(date(2026, 3, 8), 23), (date(2026, 11, 1), 25), (date(2026, 3, 9), 24)],
)
def test_dst_day_lengths_in_new_york(day: date, hours: int) -> None:
    zone = ZoneInfo("America/New_York")
    start, end = day_bounds(day, zone)
    assert (end - start) == timedelta(hours=hours)


def test_dst_spring_forward_plans_on_the_real_timeline() -> None:
    tz = "America/New_York"
    zone = ZoneInfo(tz)
    day = date(2026, 3, 8)  # 02:00 -> 03:00
    now = datetime.combine(date(2026, 3, 7), time(22, 0), tzinfo=zone).astimezone(UTC)
    # A focus window starting in the gap is normalized; personal time inside the gap too.
    prefs = PlanningPrefs(
        focus_start=time(2, 30),
        focus_end=time(9, 0),
        breaks=(TimeWindowJSON(start=time(2, 15), end=time(3, 15)),),
        max_task_minutes_per_day=600,
    )
    t = task(300, due=datetime.combine(date(2026, 3, 9), time(12), tzinfo=zone).astimezone(UTC))
    inputs = make_inputs((t,), prefs=prefs, now=now, start=day, days=2, tz=tz)
    result = build_plan(inputs)
    window = focus_window(prefs, day, zone)
    assert window is not None
    # 02:30 does not exist: it maps to 03:30 EDT (the UTC round trip of -05:00).
    assert window[0] == datetime(2026, 3, 8, 7, 30, tzinfo=UTC)
    assert_invariants(inputs, result)


def test_dst_fall_back_day_has_an_extra_hour() -> None:
    tz = "America/New_York"
    zone = ZoneInfo(tz)
    day = date(2026, 11, 1)
    now = datetime.combine(date(2026, 10, 31), time(22, 0), tzinfo=zone).astimezone(UTC)
    prefs = PlanningPrefs(focus_start=time(0, 30), focus_end=time(3, 30), breaks=())
    inputs = make_inputs((task(600),), prefs=prefs, now=now, start=day, days=1, tz=tz)
    result = build_plan(inputs)
    # 00:30-03:30 local spans 4 real hours on the fall-back night.
    assert result.loads[0].free_minutes == 240
    assert_invariants(inputs, result)


# --- slots for moves ---------------------------------------------------------------------------


def test_find_slot_skips_busy_time_and_other_blocks() -> None:
    a = task(60)
    other = block(a, at(TODAY, 9, 10), at(TODAY, 10, 10))
    event = busy(at(TODAY, 10, 30), at(TODAY, 11, 30))
    inputs = make_inputs((a,), (event,), (other,), days=2)
    slot = find_slot(inputs, minutes=60, after=NOW)
    assert slot == (at(TODAY, 11, 40), at(TODAY, 12, 40))
    tomorrow = find_slot(inputs, minutes=60, after=day_bounds(d(1), TZ)[0])
    assert tomorrow == (at(d(1), 9), at(d(1), 10))
    assert find_slot(inputs, minutes=60, after=NOW, exclude_block_ids=frozenset({other.id})) == (
        at(TODAY, 9, 10),
        at(TODAY, 10, 10),
    )


# --- explanations --------------------------------------------------------------------------


def test_every_reason_code_renders_deterministic_english() -> None:
    params = {"due_local": "Thu 24 Dec 17:00", "exam_local": "Sat 26 Dec 10:00"}
    for code in REASON_ORDER:
        text = render_reason(code, params)
        assert text and text.endswith(".")
        assert render_reason(code, params) == text
    assert render_reason("unknown_code", {}) == "Placed by the planner."
    ordered = explain_codes(["earliest_free_slot", "due_soon", "due_soon"], params)
    assert [c for c, _ in ordered] == ["due_soon", "earliest_free_slot"]
    assert "Thu 24 Dec 17:00" in ordered[0][1]
    assert len(explanation_text(list(REASON_ORDER) * 3, params)) <= 500

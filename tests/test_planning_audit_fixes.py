"""Audit regressions for the planning engine (PLAN6 C.2/C.3):

- a due at exactly 00:00 local carries a time (only 23:59 marks a date-only due);
- confirmed, unpinned blocks move when they now end after the deadline or overlap breaks or
  personal time; pinned blocks never move;
- no block is shorter than min_block_minutes unless the whole task is;
- an independent checker over adversarial inputs (DST, existing blocks of every status).
"""

import itertools
import random
import time as clock
import uuid
from collections import defaultdict
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from app.domain.contracts import (
    ExistingBlock,
    Interval,
    PlanningInputs,
    PlanningPrefs,
    PlanResult,
    TaskCandidate,
    TimeWindowJSON,
)
from app.models.enums import PlanBlockKind, PlanBlockStatus, Priority, TaskKind, TaskStatus
from app.planning.engine import build_plan
from app.planning.inputs import due_has_time
from tests.test_planning_engine import (
    assert_invariants,
    at,
    block,
    codes,
    d,
    make_inputs,
    minutes_of,
    task,
    task_blocks,
)

USER = uuid.UUID(int=1)
# 2026-12-23 09:00 in Dhaka, a Wednesday.
NOW = datetime(2026, 12, 23, 3, 0, tzinfo=UTC)
DHAKA = ZoneInfo("Asia/Dhaka")


def cand(i: int, minutes: int = 60, **kw: Any) -> TaskCandidate:
    base: dict[str, Any] = {
        "id": uuid.UUID(int=1000 + i),
        "title": "t",
        "kind": TaskKind.TASK,
        "category": None,
        "priority": Priority.MEDIUM,
        "status": TaskStatus.TODO,
        "due_at": None,
        "due_has_time": True,
        "not_before": None,
        "remaining_minutes": minutes,
        "estimate_assumed": False,
        "depends_on": (),
        "schedule_item_id": None,
        "exam_at": None,
        "reschedule_count": 0,
        "created_at": datetime(2026, 1, 1, tzinfo=UTC),
    }
    base.update(kw)
    return TaskCandidate(**base)


def plan_inputs(
    now: datetime,
    *,
    tz: str = "Asia/Dhaka",
    days: int = 3,
    prefs: PlanningPrefs | None = None,
    busy: tuple[Interval, ...] = (),
    tasks: tuple[TaskCandidate, ...] = (),
    blocks: tuple[ExistingBlock, ...] = (),
) -> PlanningInputs:
    return PlanningInputs(
        user_id=USER,
        timezone=tz,
        now=now,
        start_date=now.astimezone(ZoneInfo(tz)).date(),
        days=days,
        prefs=prefs or PlanningPrefs(),
        busy=busy,
        tasks=tasks,
        existing_blocks=blocks,
        capacity_overrides={},
        hints=(),
    )


def check(inp: PlanningInputs, res: PlanResult) -> list[tuple[Any, ...]]:
    """An independent checker (reuses no engine helper)."""
    zone = ZoneInfo(inp.timezone)
    p = inp.prefs
    errs: list[tuple[Any, ...]] = []
    blocks = sorted(res.blocks, key=lambda b: b.starts_at)
    for a, b in itertools.pairwise(blocks):
        if a.ends_at > b.starts_at:
            errs.append(("overlap", a, b))
    tasks = {t.id: t for t in inp.tasks}
    for b in blocks:
        if b.kept_block_id is not None:
            continue
        pad = timedelta(minutes=p.buffer_minutes)
        for iv in inp.busy:
            if b.starts_at < iv.end + pad and iv.start - pad < b.ends_at:
                errs.append(("busy", b, iv))
        loc_s = b.starts_at.astimezone(zone)
        loc_e = b.ends_at.astimezone(zone)
        for w in (*p.breaks, *p.personal_time):
            if loc_s.weekday() in w.weekdays:
                ws = datetime.combine(loc_s.date(), w.start, tzinfo=zone)
                we = datetime.combine(loc_s.date(), w.end, tzinfo=zone)
                if loc_s < we and ws < loc_e:
                    errs.append(("pref_window", b, w))
        if loc_s.date() != (loc_e - timedelta(microseconds=1)).date():
            errs.append(("crosses_midnight", b))
        if b.kind == PlanBlockKind.TASK:
            assert b.task_id is not None
            t = tasks[b.task_id]
            if t.due_at and t.due_at > inp.now and t.due_has_time and b.ends_at > t.due_at:
                errs.append(("after_due", b, t.due_at))
            if t.exam_at and b.ends_at > t.exam_at:
                errs.append(("after_exam", b, t.exam_at))
            whole = -(-max(t.remaining_minutes, 0) // 5) * 5
            if b.minutes < min(p.min_block_minutes, whole):
                errs.append(("short_block", b))
    skipped = {b.id for b in inp.existing_blocks if b.status == PlanBlockStatus.SKIPPED}
    by_task: dict[uuid.UUID, list[Any]] = defaultdict(list)
    for b in blocks:
        if b.task_id and b.kept_block_id not in skipped:
            by_task[b.task_id].append(b)
    for task_id, task_blocks_ in by_task.items():
        for dep in tasks[task_id].depends_on:
            new = [x for x in task_blocks_ if x.kept_block_id is None]
            if (
                new
                and dep in by_task
                and min(x.starts_at for x in new) < max(x.ends_at for x in by_task[dep])
            ):
                errs.append(("dep", task_id, dep))
    per_day: dict[Any, int] = defaultdict(int)
    per_task_day: dict[Any, int] = defaultdict(int)
    for b in blocks:
        if b.kind == PlanBlockKind.TASK and b.kept_block_id is None:
            day = b.starts_at.astimezone(zone).date()
            per_day[day] += b.minutes
            per_task_day[(b.task_id, day)] += b.minutes
    for day, minutes in per_day.items():
        if minutes > p.max_focus_minutes_per_day:
            errs.append(("focus_cap", day, minutes))
        if day in inp.capacity_overrides and minutes > inp.capacity_overrides[day]:
            errs.append(("override_cap", day, minutes))
    for key, minutes in per_task_day.items():
        if minutes > p.max_task_minutes_per_day:
            errs.append(("task_cap", key, minutes))
    return errs


def confirmed(t: TaskCandidate, start: datetime, end: datetime) -> ExistingBlock:
    return block(t, start, end, status=PlanBlockStatus.CONFIRMED)


# --- 1. date-only dues -------------------------------------------------------------------------


def test_only_23_59_local_marks_a_date_only_due() -> None:
    assert (
        due_has_time(datetime(2026, 12, 25, 23, 59, tzinfo=DHAKA).astimezone(UTC), DHAKA) is False
    )
    assert due_has_time(datetime(2026, 12, 25, 0, 0, tzinfo=DHAKA).astimezone(UTC), DHAKA) is True
    assert due_has_time(datetime(2026, 12, 25, 9, 30, tzinfo=DHAKA).astimezone(UTC), DHAKA) is True


def test_task_due_at_local_midnight_is_finished_before_midnight() -> None:
    due = datetime(2026, 12, 25, 0, 0, tzinfo=DHAKA).astimezone(UTC)
    t = cand(1, 600, due_at=due, due_has_time=due_has_time(due, DHAKA))
    inp = plan_inputs(NOW, days=4, tasks=(t,), prefs=PlanningPrefs(max_task_minutes_per_day=180))
    res = build_plan(inp)
    placed = [b for b in res.blocks if b.task_id == t.id]
    assert placed
    assert all(b.ends_at <= due for b in placed), [b.ends_at for b in placed]


# --- 2. confirmed and pinned blocks --------------------------------------------------------------


def test_confirmed_block_after_a_new_deadline_moves_before_it() -> None:
    due = at(d(1), 12)
    t = task(120, due=due)
    old = confirmed(t, at(d(1), 15), at(d(1), 16))
    res = build_plan(make_inputs((t,), existing=(old,), days=3))
    assert not [b for b in res.blocks if b.kept_block_id == old.id]
    placed = task_blocks(res, t)
    assert placed and all(b.ends_at <= due for b in placed)
    assert minutes_of(res, t) == 120
    assert placed[0].moved_from == old.starts_at


def test_confirmed_block_inside_new_personal_time_moves() -> None:
    t = task(120)
    old = confirmed(t, at(d(1), 18), at(d(1), 19))
    prefs = PlanningPrefs(personal_time=(TimeWindowJSON(start=time(17), end=time(21)),))
    inputs = make_inputs((t,), existing=(old,), prefs=prefs, days=3)
    res = build_plan(inputs)
    assert not [b for b in res.blocks if b.kept_block_id == old.id]
    assert minutes_of(res, t) == 120
    first = task_blocks(res, t)[0]
    assert "moved_due_to_conflict" in first.reason_codes
    assert first.moved_from == old.starts_at
    assert not check(inputs, res)


def test_confirmed_block_inside_a_break_moves() -> None:
    t = task(60)
    old = confirmed(t, at(d(1), 13), at(d(1), 14))
    prefs = PlanningPrefs(breaks=(TimeWindowJSON(start=time(13), end=time(14)),))
    res = build_plan(make_inputs((t,), existing=(old,), prefs=prefs, days=3))
    assert not [b for b in res.blocks if b.kept_block_id == old.id]
    assert minutes_of(res, t) == 60


def test_confirmed_block_that_still_fits_is_kept() -> None:
    t = task(120, due=at(d(2), 12))
    old = confirmed(t, at(d(1), 15), at(d(1), 16))
    res = build_plan(make_inputs((t,), existing=(old,), days=3))
    kept = [b for b in res.blocks if b.kept_block_id == old.id]
    assert kept and "user_confirmed" in kept[0].reason_codes


def test_pinned_block_in_personal_time_or_after_deadline_never_moves() -> None:
    t = task(120, due=at(d(1), 12))
    pinned = block(t, at(d(1), 18), at(d(1), 19), pinned=True)
    prefs = PlanningPrefs(personal_time=(TimeWindowJSON(start=time(17), end=time(21)),))
    res = build_plan(make_inputs((t,), existing=(pinned,), prefs=prefs, days=3))
    kept = [b for b in res.blocks if b.kept_block_id == pinned.id]
    assert kept and kept[0].starts_at == pinned.starts_at
    assert "pinned_conflict" in codes(res)


def test_pinned_block_is_kept_and_not_overlapped() -> None:
    t = cand(1, 300)
    pin = ExistingBlock(
        id=uuid.UUID(int=9),
        task_id=t.id,
        kind=PlanBlockKind.TASK,
        status=PlanBlockStatus.PROPOSED,
        starts_at=datetime(2026, 12, 23, 10, 0, tzinfo=DHAKA).astimezone(UTC),
        ends_at=datetime(2026, 12, 23, 11, 0, tzinfo=DHAKA).astimezone(UTC),
        pinned=True,
    )
    inp = plan_inputs(NOW, tasks=(t,), blocks=(pin,))
    res = build_plan(inp)
    kept = [b for b in res.blocks if b.kept_block_id == pin.id]
    assert kept and kept[0].starts_at == pin.starts_at
    assert not check(inp, res)


# --- 3. minimum block size -----------------------------------------------------------------------


def test_daily_cap_does_not_leave_a_five_minute_block() -> None:
    t = task(185)
    inputs = make_inputs((t,), days=3)
    res = build_plan(inputs)
    assert minutes_of(res, t) == 185
    assert all(b.minutes >= 30 for b in task_blocks(res, t))
    assert_invariants(inputs, res)


def test_a_tail_shorter_than_min_block_is_unscheduled_not_placed() -> None:
    t = task(185)
    res = build_plan(make_inputs((t,), days=1))
    assert all(b.minutes >= 30 for b in task_blocks(res, t))
    assert minutes_of(res, t) == 180
    assert [u.minutes for u in res.unscheduled if u.task_id == t.id] == [5]


def test_a_task_shorter_than_min_block_is_still_one_block() -> None:
    t = task(20)
    res = build_plan(make_inputs((t,), days=1))
    assert [b.minutes for b in task_blocks(res, t)] == [20]


# --- adversarial probes --------------------------------------------------------------------------


def test_zero_capacity_and_degenerate_prefs_do_not_crash() -> None:
    prefs = PlanningPrefs(max_focus_minutes_per_day=0, max_utilization_percent=0)
    res = build_plan(plan_inputs(NOW, prefs=prefs, tasks=(cand(1, 0), cand(2, 60), cand(3, -5))))
    assert not [b for b in res.blocks if b.kind == PlanBlockKind.TASK]
    build_plan(plan_inputs(NOW, days=0, tasks=(cand(1),)))


def test_many_tasks_are_fast_and_order_independent() -> None:
    tasks = tuple(
        cand(
            i,
            30 + i % 200,
            due_at=NOW + timedelta(hours=6 + i % 150),
            depends_on=(uuid.UUID(int=1000 + i - 1),) if i % 7 == 0 and i else (),
        )
        for i in range(400)
    )
    inp = plan_inputs(NOW, days=14, tasks=tasks)
    started = clock.monotonic()
    a = build_plan(inp)
    elapsed = clock.monotonic() - started
    b = build_plan(replace(inp, tasks=tuple(reversed(inp.tasks))))
    assert a.blocks == b.blocks
    assert elapsed < 10, elapsed
    assert not check(inp, a)


@pytest.mark.parametrize(
    "now", [datetime(2026, 3, 8, 5, 0, tzinfo=UTC), datetime(2026, 11, 1, 4, 0, tzinfo=UTC)]
)
def test_new_york_dst_days(now: datetime) -> None:
    prefs = PlanningPrefs(
        focus_start=time(0, 30),
        focus_end=time(23, 30),
        breaks=(),
        max_focus_minutes_per_day=1200,
        max_task_minutes_per_day=1200,
        max_utilization_percent=100,
    )
    event = Interval(
        start=now + timedelta(hours=2),
        end=now + timedelta(hours=3),
        kind="calendar_event",
        fixed=True,
    )
    inp = plan_inputs(
        now,
        tz="America/New_York",
        days=2,
        prefs=prefs,
        tasks=tuple(cand(i, 240) for i in range(6)),
        busy=(event,),
    )
    res = build_plan(inp)
    assert not check(inp, res)


def test_personal_time_next_to_midnight() -> None:
    prefs = PlanningPrefs(
        focus_start=time(6),
        focus_end=time(23, 30),
        breaks=(),
        personal_time=(
            TimeWindowJSON(start=time(22), end=time(23, 59)),
            TimeWindowJSON(start=time(0), end=time(7)),
        ),
    )
    inp = plan_inputs(NOW, prefs=prefs, tasks=tuple(cand(i, 180) for i in range(5)))
    assert not check(inp, build_plan(inp))


@pytest.mark.parametrize("seed", range(300))
def test_fuzz_with_existing_blocks(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 - reproducible test data, not security
    tz = rng.choice(["Asia/Dhaka", "America/New_York", "Europe/London"])
    zone = ZoneInfo(tz)
    now = rng.choice(
        [NOW, datetime(2026, 3, 7, 14, tzinfo=UTC), datetime(2026, 10, 31, 15, tzinfo=UTC)]
    )
    now += timedelta(minutes=rng.randrange(0, 1440, 7))
    tasks = tuple(
        cand(
            i,
            rng.randrange(0, 500),
            priority=rng.choice(list(Priority)),
            due_at=(
                now + timedelta(minutes=rng.randrange(-600, 6 * 1440))
                if rng.random() < 0.7
                else None
            ),
            due_has_time=rng.random() < 0.7,
            depends_on=(uuid.UUID(int=1000 + rng.randrange(i)),)
            if i and rng.random() < 0.3
            else (),
        )
        for i in range(rng.randint(1, 15))
    )
    existing: list[ExistingBlock] = []
    for k in range(rng.randint(0, 12)):
        start = now + timedelta(minutes=rng.randrange(-600, 4 * 1440, 5))
        owner = rng.choice(tasks)
        existing.append(
            ExistingBlock(
                id=uuid.UUID(int=50000 + k),
                task_id=owner.id,
                kind=PlanBlockKind.TASK,
                status=rng.choice(list(PlanBlockStatus)),
                starts_at=start,
                ends_at=start + timedelta(minutes=rng.choice([30, 60, 90])),
                pinned=rng.random() < 0.2,
            )
        )
    busy: list[Interval] = []
    for _ in range(rng.randint(0, 10)):
        start = now + timedelta(minutes=rng.randrange(-300, 4 * 1440, 7))
        busy.append(
            Interval(
                start=start,
                end=start + timedelta(minutes=rng.choice([30, 90, 600])),
                kind=rng.choice(["calendar_event", "class_slot", "schedule_item"]),
                fixed=True,
            )
        )
    inp = plan_inputs(now, tz=tz, days=4, tasks=tasks, blocks=tuple(existing), busy=tuple(busy))
    res = build_plan(inp)
    # Pinned blocks survive unchanged.
    for b in existing:
        if b.pinned and b.status not in (PlanBlockStatus.MOVED, PlanBlockStatus.CANCELLED):
            if b.starts_at.astimezone(zone).date() in res.days:
                assert any(
                    x.kept_block_id == b.id and x.starts_at == b.starts_at for x in res.blocks
                ), b
    # New blocks overlap neither kept blocks nor each other.
    new = [b for b in res.blocks if b.kept_block_id is None]
    kept = [b for b in res.blocks if b.kept_block_id is not None]
    for i, n in enumerate(new):
        for other in kept + new[i + 1 :]:
            assert not (n.starts_at < other.ends_at and other.starts_at < n.ends_at), (n, other)
    errs = [e for e in check(inp, res) if e[0] != "overlap"]
    assert not errs, errs[:3]
    assert build_plan(inp) == res

"""Randomized invariant tests for the planning engine (seeded, 240 scenarios).

Each scenario draws preferences, busy time (including events across midnight), tasks with
deadlines, exam prep, dependencies (sometimes cyclic), not-before times, blocked tasks and
capacity overrides, in Asia/Dhaka and in DST zones around their transitions. Every plan must
satisfy the C.2 guarantees (``assert_invariants``) and be stable: regenerating with its own
output keeps every block and the same inputs hash.
"""

import random
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.domain.contracts import (
    DayOverrideJSON,
    Interval,
    PlanningInputs,
    PlanningPrefs,
    PriorityHint,
    TaskCandidate,
    TimeWindowJSON,
)
from app.models.enums import PlanBlockKind, Priority, TaskKind, TaskStatus
from app.planning.engine import build_plan, local_date
from tests.test_planning_engine import as_existing, assert_invariants, spans

SCENARIOS = 240
ZONES = ("Asia/Dhaka", "America/New_York", "Europe/London", "Asia/Kathmandu", "UTC")
# Starting points near DST transitions (and an ordinary week in December).
ANCHORS = (
    datetime(2026, 3, 7, 13, 17, tzinfo=UTC),
    datetime(2026, 3, 28, 9, 2, tzinfo=UTC),
    datetime(2026, 10, 24, 20, 41, tzinfo=UTC),
    datetime(2026, 10, 31, 11, 59, tzinfo=UTC),
    datetime(2026, 12, 22, 3, 0, tzinfo=UTC),
)


def _uuid(rng: random.Random) -> uuid.UUID:
    return uuid.UUID(int=rng.getrandbits(128))


def _time(rng: random.Random, lo: int, hi: int) -> time:
    minutes = rng.randrange(lo * 60, hi * 60, 5)
    return time(minutes // 60, minutes % 60)


def _window(rng: random.Random, lo: int, hi: int) -> TimeWindowJSON:
    start = rng.randrange(lo * 60, hi * 60 - 30, 5)
    end = min(start + rng.randrange(15, 150, 5), 23 * 60 + 55)
    return TimeWindowJSON(
        start=time(start // 60, start % 60),
        end=time(end // 60, end % 60),
        weekdays=sorted(rng.sample(range(7), rng.randint(1, 7))),
    )


def _prefs(rng: random.Random) -> PlanningPrefs:
    min_block = rng.choice((15, 20, 30, 45, 60))
    focus_start = _time(rng, 5, 11)
    focus_end = _time(rng, 15, 23)
    overrides: dict[int, DayOverrideJSON | None] = {}
    for weekday in rng.sample(range(7), rng.randint(0, 3)):
        if rng.random() < 0.5:
            overrides[weekday] = None
        else:
            s = _time(rng, 8, 12)
            overrides[weekday] = DayOverrideJSON(start=s, end=_time(rng, 13, 22))
    return PlanningPrefs(
        focus_start=focus_start,
        focus_end=focus_end,
        weekday_overrides=overrides,
        breaks=tuple(_window(rng, 10, 22) for _ in range(rng.randint(0, 2))),
        personal_time=tuple(_window(rng, 1, 22) for _ in range(rng.randint(0, 2))),
        buffer_minutes=rng.choice((0, 5, 10, 15, 30)),
        break_minutes=rng.choice((5, 10, 15, 20, 30)),
        max_continuous_focus_minutes=rng.choice((30, 60, 90, 120, 180)),
        min_block_minutes=min_block,
        max_block_minutes=max(min_block, rng.choice((30, 45, 60, 90, 120))),
        max_focus_minutes_per_day=rng.choice((60, 120, 240, 360, 600)),
        max_task_minutes_per_day=rng.choice((30, 60, 120, 180, 300)),
        max_utilization_percent=rng.choice((30, 50, 75, 90, 100)),
        exam_prep_lead_days=rng.randint(1, 7),
        exam_prep_exclude_exam_day=rng.random() < 0.7,
    )


def _busy(rng: random.Random, start: datetime, days: int) -> tuple[Interval, ...]:
    items: list[Interval] = []
    kinds = ("calendar_event", "class_slot", "schedule_item")
    for _ in range(rng.randint(0, 4 * days)):
        s = start + timedelta(minutes=rng.randrange(-120, days * 24 * 60, 7))
        length = rng.choice((30, 45, 60, 90, 120, 180, 600))
        items.append(
            Interval(
                start=s,
                end=s + timedelta(minutes=length),
                kind=rng.choice(kinds),  # type: ignore[arg-type]
                fixed=True,
                ref_type="x",
                ref_id=_uuid(rng),
            )
        )
    return tuple(items)


def _tasks(rng: random.Random, now: datetime, days: int) -> tuple[TaskCandidate, ...]:
    count = rng.randint(0, 25)
    ids = [_uuid(rng) for _ in range(count)]
    tasks: list[TaskCandidate] = []
    for i, task_id in enumerate(ids):
        kind = rng.choice(
            (TaskKind.TASK, TaskKind.TASK, TaskKind.ASSIGNMENT, TaskKind.EXAM_PREP, TaskKind.WORK)
        )
        due = None
        if rng.random() < 0.7:
            due = now + timedelta(minutes=rng.randrange(-2 * 1440, (days + 3) * 1440, 11))
        exam_at = None
        if kind == TaskKind.EXAM_PREP and rng.random() < 0.85:
            exam_at = now + timedelta(minutes=rng.randrange(-600, (days + 6) * 1440, 13))
        deps: list[uuid.UUID] = []
        if i and rng.random() < 0.3:
            deps = rng.sample(ids[:i], rng.randint(1, min(2, i)))
        if rng.random() < 0.03 and i + 1 < count:
            deps.append(ids[i + 1])  # occasionally a cycle or a forward edge
        not_before = None
        if rng.random() < 0.15:
            not_before = now + timedelta(minutes=rng.randrange(0, (days + 2) * 1440, 17))
        tasks.append(
            TaskCandidate(
                id=task_id,
                title="t",
                kind=kind,
                category=None,
                priority=rng.choice(list(Priority)),
                status=rng.choice(
                    (TaskStatus.TODO,) * 8 + (TaskStatus.IN_PROGRESS, TaskStatus.BLOCKED)
                ),
                due_at=due,
                due_has_time=rng.random() < 0.7,
                not_before=not_before,
                remaining_minutes=rng.randrange(0, 700, 1),
                estimate_assumed=rng.random() < 0.2,
                depends_on=tuple(deps),
                schedule_item_id=_uuid(rng) if exam_at else None,
                exam_at=exam_at,
                reschedule_count=rng.choice((0, 0, 0, 1, 3)),
                created_at=now - timedelta(minutes=rng.randrange(1, 100_000)),
            )
        )
    return tuple(tasks)


def scenario(seed: int) -> PlanningInputs:
    rng = random.Random(seed)  # noqa: S311 - reproducible test data, not security
    tz = rng.choice(ZONES)
    zone = ZoneInfo(tz)
    now = rng.choice(ANCHORS) + timedelta(minutes=rng.randrange(0, 3 * 1440, 1))
    days = rng.randint(1, 7)
    start = local_date(now, zone) + timedelta(days=rng.choice((0, 0, 0, 1)))
    tasks = _tasks(rng, now, days)
    overrides: dict[date, int] = {}
    for offset in range(days):
        if rng.random() < 0.15:
            overrides[start + timedelta(days=offset)] = rng.choice((0, 30, 90, 240))
    hints = tuple(
        PriorityHint(task_id=t.id, boost=rng.choice((-1, 0, 1)), reason="r")
        for t in rng.sample(tasks, min(len(tasks), rng.randint(0, 3)))
    )
    return PlanningInputs(
        user_id=uuid.UUID(int=seed + 1),
        timezone=tz,
        now=now,
        start_date=start,
        days=days,
        prefs=_prefs(rng),
        busy=_busy(rng, now, days + 1),
        tasks=tasks,
        existing_blocks=(),
        capacity_overrides=overrides,
        hints=hints,
    )


@pytest.mark.parametrize("seed", range(SCENARIOS))
def test_random_plans_satisfy_the_guarantees(seed: int) -> None:
    inputs = scenario(seed)
    result = build_plan(inputs)
    assert_invariants(inputs, result)
    # Nothing is both placed in full and reported unscheduled; reasons are known codes.
    for u in result.unscheduled:
        assert u.minutes >= 0
    # Stability: regenerating with the stored plan keeps every block and writes nothing new.
    again = build_plan(replace(inputs, existing_blocks=as_existing(result)))
    assert spans(again) == spans(result)
    assert spans(again, PlanBlockKind.BREAK) == spans(result, PlanBlockKind.BREAK)
    assert all(b.kept_block_id is not None for b in again.blocks)
    assert again.inputs_hash == result.inputs_hash


def test_scenarios_exercise_the_interesting_paths() -> None:
    """The generator really produces plans, unscheduled work, breaks and DST zones."""
    placed = unscheduled = breaks = dst = 0
    for seed in range(SCENARIOS):
        inputs = scenario(seed)
        result = build_plan(inputs)
        placed += any(b.kind == PlanBlockKind.TASK for b in result.blocks)
        unscheduled += bool(result.unscheduled)
        breaks += any(b.kind == PlanBlockKind.BREAK for b in result.blocks)
        dst += inputs.timezone in ("America/New_York", "Europe/London")
    assert placed > SCENARIOS // 2
    assert unscheduled > SCENARIOS // 4
    assert breaks > 10
    assert dst > 40

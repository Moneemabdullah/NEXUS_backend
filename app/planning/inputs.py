"""Collect the planning engine's inputs from the database (PLAN6 C.1).

Busy time comes from ``app.scheduling.conflicts.busy_intervals`` (calendar events, class
slots of the active routine, schedule items) when the scheduling package provides it;
otherwise the same sources are read here directly. Preferences' breaks and personal time are
applied by the engine itself. Only pending (todo/in_progress) non-template tasks are planned;
blocked tasks are passed through so the engine reports them.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.logging import get_logger
from app.domain.contracts import (
    ExistingBlock,
    Interval,
    PlanningInputs,
    PlanningPrefs,
    PlanWarning,
    PriorityHint,
    TaskCandidate,
)
from app.integrations.context.deadlines import safe_zone, user_timezone
from app.models import (
    CalendarEvent,
    ClassRoutine,
    ClassSlot,
    PlanBlockStatus,
    Priority,
    RoutineStatus,
    Schedule,
    ScheduleItem,
    ScheduleItemStatus,
    Task,
    TaskKind,
    TaskStatus,
)
from app.models.enums import PENDING_TASK_STATUSES
from app.models.planning import PlanBlock
from app.models.task import TaskDependency
from app.planning.engine import aware, day_bounds, local_date
from app.planning.preferences import load_prefs
from app.scheduling.conflicts import busy_intervals as scheduling_busy_intervals

logger = get_logger(__name__)

PLANNED_STATUSES = (TaskStatus.TODO, TaskStatus.IN_PROGRESS)
CANDIDATE_STATUSES = tuple(sorted(PENDING_TASK_STATUSES))
PENDING_PREREQ_STATUSES = CANDIDATE_STATUSES
BUSY_KINDS = frozenset({"calendar_event", "class_slot", "schedule_item"})
# Busy time is read this far around the planned days (buffers, events across midnight).
BUSY_MARGIN = timedelta(hours=2)
# Date-only dues are always stored at 23:59 local (tasks, documents, Classroom); anything else,
# including an explicit 00:00, carries a time.
_DATE_ONLY_TIMES = (time(23, 59),)
_PRIORITY_RANK = {Priority.URGENT: 0, Priority.HIGH: 1, Priority.MEDIUM: 2, Priority.LOW: 3}

BusySource = Callable[..., Awaitable[Sequence[Interval]]]


@dataclass(frozen=True, slots=True)
class CollectedInputs:
    """``inputs`` plus collection-time warnings (``too_many_tasks``)."""

    inputs: PlanningInputs
    warnings: tuple[PlanWarning, ...] = ()
    titles: Mapping[uuid.UUID, str] = field(default_factory=dict)


# --- busy time ---------------------------------------------------------------------------------


async def model_busy_intervals(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    start: datetime,
    end: datetime,
    *,
    exclude: frozenset[tuple[str, uuid.UUID]] = frozenset(),
) -> list[Interval]:
    """Commitments overlapping [start, end), read directly from the tables:
    calendar events (not cancelled, timed), timed tentative/confirmed schedule items and the
    active class routine's slots inside its term (an empty term means always)."""
    zone = safe_zone(await user_timezone(session, settings, user_id), settings.default_timezone)
    intervals: list[Interval] = []
    events = await session.scalars(
        select(CalendarEvent).where(
            CalendarEvent.user_id == user_id,
            CalendarEvent.status != "cancelled",
            CalendarEvent.is_all_day.is_(False),
            CalendarEvent.starts_at < end,
            CalendarEvent.ends_at > start,
        )
    )
    for event in events:
        if ("calendar_event", event.id) in exclude:
            continue
        intervals.append(
            Interval(
                start=aware(event.starts_at),
                end=aware(event.ends_at),
                kind="calendar_event",
                fixed=True,
                ref_type="calendar_event",
                ref_id=event.id,
                label=event.title,
            )
        )
    items = await session.scalars(
        select(ScheduleItem).where(
            ScheduleItem.user_id == user_id,
            ScheduleItem.status.in_((ScheduleItemStatus.TENTATIVE, ScheduleItemStatus.CONFIRMED)),
            ScheduleItem.time_known.is_(True),
            ScheduleItem.all_day.is_(False),
            ScheduleItem.ends_at.is_not(None),
            ScheduleItem.starts_at < end,
            ScheduleItem.ends_at > start,
        )
    )
    for item in items:
        if ("schedule_item", item.id) in exclude or item.ends_at is None:
            continue
        intervals.append(
            Interval(
                start=aware(item.starts_at),
                end=aware(item.ends_at),
                kind="schedule_item",
                fixed=True,
                ref_type="schedule_item",
                ref_id=item.id,
                label=item.title,
            )
        )
    rows = await session.execute(
        select(ClassSlot, ClassRoutine)
        .join(ClassRoutine, ClassSlot.routine_id == ClassRoutine.id)
        .where(ClassSlot.user_id == user_id, ClassRoutine.status == RoutineStatus.ACTIVE)
    )
    first = local_date(start, zone) - timedelta(days=1)
    last = local_date(end, zone) + timedelta(days=1)
    for slot, routine in rows.all():
        if ("class_slot", slot.id) in exclude:
            continue
        slot_zone = safe_zone(routine.timezone, settings.default_timezone)
        day = first
        while day <= last:
            in_term = (routine.term_start is None or day >= routine.term_start) and (
                routine.term_end is None or day <= routine.term_end
            )
            if in_term and day.weekday() == slot.weekday:
                s = datetime.combine(day, slot.start_time, tzinfo=slot_zone).astimezone(UTC)
                e = datetime.combine(day, slot.end_time, tzinfo=slot_zone).astimezone(UTC)
                if s < end and e > start and e > s:
                    label = slot.course_code or slot.course_name
                    intervals.append(
                        Interval(
                            start=s,
                            end=e,
                            kind="class_slot",
                            fixed=True,
                            ref_type="class_slot",
                            ref_id=slot.id,
                            label=label,
                        )
                    )
            day += timedelta(days=1)
    return sorted(intervals, key=lambda iv: (iv.start, iv.end, iv.kind, str(iv.ref_id)))


async def busy_intervals(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    start: datetime,
    end: datetime,
) -> list[Interval]:
    """Commitments for planning from WS1's ``app.scheduling.conflicts.busy_intervals``.
    Only commitment kinds are kept (the engine adds breaks, personal time and blocks)."""
    raw = await scheduling_busy_intervals(session, settings, user_id, start, end)
    result = [
        Interval(
            start=aware(iv.start),
            end=aware(iv.end),
            kind=iv.kind,
            fixed=iv.fixed,
            ref_type=iv.ref_type,
            ref_id=iv.ref_id,
            label=iv.label,
        )
        for iv in raw
        if iv.kind in BUSY_KINDS and aware(iv.end) > aware(iv.start)
    ]
    return sorted(result, key=lambda iv: (iv.start, iv.end, iv.kind, str(iv.ref_id)))


# --- tasks -------------------------------------------------------------------------------------


def remaining_minutes(task: Task, prefs: PlanningPrefs) -> tuple[int, bool]:
    """(minutes still needed, estimate_assumed): estimate - spent, capped by reported
    progress; without an estimate the default for the kind, scaled by progress."""
    progress = min(100, max(0, task.progress_percent or 0))
    if task.status in (TaskStatus.DONE, TaskStatus.CANCELLED) or progress >= 100:
        return 0, False
    if task.estimated_minutes:
        estimate = task.estimated_minutes
        remaining = estimate - (task.spent_minutes or 0)
        if progress:
            remaining = min(remaining, math.ceil(estimate * (100 - progress) / 100))
        if remaining <= 0:
            # Spent more than estimated but not finished: what progress says is left.
            remaining = math.ceil(estimate * (100 - progress) / 100) if progress else 0
        return max(0, remaining), False
    default = (
        prefs.exam_prep_default_minutes
        if task.kind == TaskKind.EXAM_PREP
        else prefs.default_task_minutes
    )
    return max(0, math.ceil(default * (100 - progress) / 100)), True


def due_has_time(due_at: datetime, zone: ZoneInfo) -> bool:
    """Date-only dues are stored at 23:59 local time; an explicit 00:00 is a real time."""
    local = aware(due_at).astimezone(zone).time().replace(second=0, microsecond=0)
    return local not in _DATE_ONLY_TIMES


def _sort_key(task: Task) -> tuple[Any, ...]:
    due = aware(task.due_at) if task.due_at is not None else datetime.max.replace(tzinfo=UTC)
    created = (
        aware(task.created_at) if task.created_at is not None else datetime.min.replace(tzinfo=UTC)
    )
    return (due, _PRIORITY_RANK.get(task.priority, 2), created, str(task.id))


async def _task_candidates(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    prefs: PlanningPrefs,
    zone: ZoneInfo,
    now: datetime,
) -> tuple[list[TaskCandidate], list[PlanWarning], dict[uuid.UUID, str]]:
    rows = list(
        await session.scalars(
            select(Task).where(
                Task.user_id == user_id,
                Task.status.in_(CANDIDATE_STATUSES),
                Task.is_template.is_(False),
            )
        )
    )
    # A parent with pending subtasks is a container: only its subtasks are planned (its
    # time would otherwise count twice). Dependencies on it mean "on its subtasks".
    children: dict[uuid.UUID, list[uuid.UUID]] = {}
    for row in rows:
        if row.parent_task_id is not None and row.status in PLANNED_STATUSES:
            children.setdefault(row.parent_task_id, []).append(row.id)
    rows = [row for row in rows if row.id not in children]
    rows.sort(key=_sort_key)
    warnings: list[PlanWarning] = []
    limit = settings.planning_max_tasks
    if len(rows) > limit:
        warnings.append(
            PlanWarning(code="too_many_tasks", detail={"total": len(rows), "planned": limit})
        )
        rows = rows[:limit]
    ids = [t.id for t in rows]
    deps: dict[uuid.UUID, list[uuid.UUID]] = {}
    if ids:
        dep_rows = await session.execute(
            select(TaskDependency.task_id, TaskDependency.depends_on_task_id)
            .join(Task, Task.id == TaskDependency.depends_on_task_id)
            .where(
                TaskDependency.user_id == user_id,
                TaskDependency.task_id.in_(ids),
                Task.status.in_(PENDING_PREREQ_STATUSES),
            )
        )
        for task_id, dep_id in dep_rows.all():
            deps.setdefault(task_id, []).extend(children.get(dep_id, [dep_id]))
    exam_ids = {t.schedule_item_id for t in rows if t.schedule_item_id is not None}
    exams: dict[uuid.UUID, datetime] = {}
    if exam_ids:
        items = await session.execute(
            select(ScheduleItem.id, ScheduleItem.starts_at).where(
                ScheduleItem.user_id == user_id,
                ScheduleItem.id.in_(exam_ids),
                ScheduleItem.status != ScheduleItemStatus.CANCELLED,
            )
        )
        exams = {item_id: aware(starts) for item_id, starts in items.all()}
    candidates: list[TaskCandidate] = []
    titles: dict[uuid.UUID, str] = {}
    for task in rows:
        minutes, assumed = remaining_minutes(task, prefs)
        exam_at = exams.get(task.schedule_item_id) if task.schedule_item_id else None
        candidates.append(
            TaskCandidate(
                id=task.id,
                title=task.title,
                kind=task.kind,
                category=task.category,
                priority=task.priority,
                status=task.status,
                due_at=aware(task.due_at) if task.due_at is not None else None,
                due_has_time=due_has_time(task.due_at, zone) if task.due_at is not None else False,
                not_before=aware(task.not_before) if task.not_before is not None else None,
                remaining_minutes=minutes,
                estimate_assumed=assumed,
                depends_on=tuple(sorted(dict.fromkeys(deps.get(task.id, [])), key=str)),
                schedule_item_id=task.schedule_item_id,
                exam_at=exam_at,
                reschedule_count=task.reschedule_count or 0,
                created_at=aware(task.created_at) if task.created_at is not None else now,
            )
        )
        titles[task.id] = task.title
    return candidates, warnings, titles


# --- existing plan -----------------------------------------------------------------------------


async def existing_blocks(
    session: AsyncSession, user_id: uuid.UUID, first: date, last: date
) -> list[ExistingBlock]:
    """Every non-history block of the user's plans dated ``first``..``last``."""
    rows = await session.scalars(
        select(PlanBlock)
        .join(Schedule, Schedule.id == PlanBlock.plan_id)
        .where(
            PlanBlock.user_id == user_id,
            Schedule.plan_date >= first,
            Schedule.plan_date <= last,
            PlanBlock.status.not_in((PlanBlockStatus.MOVED, PlanBlockStatus.CANCELLED)),
        )
    )
    return [
        ExistingBlock(
            id=b.id,
            task_id=b.task_id,
            kind=b.kind,
            status=b.status,
            starts_at=aware(b.starts_at),
            ends_at=aware(b.ends_at),
            pinned=b.pinned,
        )
        for b in rows
    ]


async def capacity_overrides(
    session: AsyncSession, user_id: uuid.UUID, first: date, last: date
) -> dict[date, int]:
    rows = await session.execute(
        select(Schedule.plan_date, Schedule.capacity_override_minutes).where(
            Schedule.user_id == user_id,
            Schedule.plan_date >= first,
            Schedule.plan_date <= last,
            Schedule.capacity_override_minutes.is_not(None),
        )
    )
    return {day: minutes for day, minutes in rows.all() if minutes is not None}


async def validate_hints(
    session: AsyncSession, user_id: uuid.UUID, hints: Sequence[PriorityHint]
) -> tuple[PriorityHint, ...]:
    """Hints for the user's own pending tasks only (at most 10, last one per task wins).
    Hints never carry correctness: unknown ids are dropped silently."""
    by_task: dict[uuid.UUID, PriorityHint] = {}
    for hint in hints:
        if hint.boost in (-1, 0, 1):
            by_task[hint.task_id] = PriorityHint(
                task_id=hint.task_id, boost=hint.boost, reason=hint.reason[:120]
            )
    if not by_task:
        return ()
    owned = set(
        await session.scalars(
            select(Task.id).where(
                Task.user_id == user_id,
                Task.id.in_(list(by_task)),
                Task.status.in_(PLANNED_STATUSES),
                Task.is_template.is_(False),
            )
        )
    )
    valid = [by_task[tid] for tid in sorted(by_task, key=str) if tid in owned]
    return tuple(valid[:10])


# --- entry points ------------------------------------------------------------------------------


async def collect(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    start: date,
    days: int,
    now: datetime,
    *,
    hints: Sequence[PriorityHint] = (),
    force_reshuffle: bool = False,
    prefs: PlanningPrefs | None = None,
) -> CollectedInputs:
    now = aware(now)
    tz_name = await user_timezone(session, settings, user_id)
    zone = safe_zone(tz_name, settings.default_timezone)
    prefs = prefs or await load_prefs(session, settings, user_id)
    days = max(1, days)
    last = start + timedelta(days=days - 1)
    today = local_date(now, zone)
    busy_start = day_bounds(start, zone)[0] - BUSY_MARGIN
    busy_end = day_bounds(last, zone)[1] + BUSY_MARGIN
    busy = await busy_intervals(session, settings, user_id, busy_start, busy_end)
    tasks, warnings, titles = await _task_candidates(session, settings, user_id, prefs, zone, now)
    # Blocks from today through the horizon: those outside the planned days are context
    # (their work is already planned and is not placed twice).
    context_last = max(last, today + timedelta(days=prefs.planning_horizon_days))
    blocks = await existing_blocks(session, user_id, min(start, today), context_last)
    overrides = await capacity_overrides(session, user_id, start, last)
    valid_hints = await validate_hints(session, user_id, hints)
    inputs = PlanningInputs(
        user_id=user_id,
        timezone=str(zone.key),
        now=now,
        start_date=start,
        days=days,
        prefs=prefs,
        busy=tuple(busy),
        tasks=tuple(tasks),
        existing_blocks=tuple(sorted(blocks, key=lambda b: (b.starts_at, str(b.id)))),
        capacity_overrides=overrides,
        hints=valid_hints,
        force_reshuffle=force_reshuffle,
    )
    return CollectedInputs(inputs=inputs, warnings=tuple(warnings), titles=titles)


async def collect_inputs(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    start: date,
    days: int,
    now: datetime,
    *,
    hints: Sequence[PriorityHint] = (),
    force_reshuffle: bool = False,
) -> PlanningInputs:
    """The engine's inputs for ``days`` local days from ``start`` (PLAN6 I.2)."""
    collected = await collect(
        session, settings, user_id, start, days, now, hints=hints, force_reshuffle=force_reshuffle
    )
    return collected.inputs


__all__ = [
    "CollectedInputs",
    "busy_intervals",
    "collect",
    "collect_inputs",
    "existing_blocks",
    "model_busy_intervals",
    "remaining_minutes",
    "validate_hints",
]

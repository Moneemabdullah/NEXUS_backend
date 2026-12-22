"""The deterministic planning engine (PLAN6 C.2). Pure: no I/O, no clock, no randomness.

``build_plan(inputs)`` turns busy time, preferences, pending tasks and the existing plan
into the blocks of a daily/weekly plan, the per-day load, overload warnings and the work
that could not be placed. Identical inputs always give identical outputs.

Time model: every ``datetime`` is an aware UTC instant; a "day" is a local calendar date in
``inputs.timezone``. Local wall times (focus window, breaks, personal time) are turned into
instants with ``zoneinfo`` (a nonexistent local time in a DST gap is normalized by the UTC
round trip). Durations are measured on the UTC timeline, so DST days are 23 or 25 hours.
Block boundaries are multiples of 5 minutes.

Guarantees (each covered by tests):
1. No block overlaps busy time (commitments padded by ``buffer_minutes``), personal time,
   breaks or blocks the planner keeps.
2. No block ends after its task's deadline (overdue tasks excepted: they go first).
3. A task with prerequisites never starts before their last block ends.
4. Per day: task minutes <= max_focus_minutes_per_day (and the capacity override); new
   minutes <= max_utilization_percent of the free time; one task <= max_task_minutes_per_day.
5. Identical inputs give identical outputs.
6. Commitments are never moved or modified (the engine only proposes plan blocks).
"""

from __future__ import annotations

import hashlib
import heapq
import itertools
import json
import math
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from enum import Enum
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel

from app.domain.contracts import (
    DayLoad,
    ExistingBlock,
    Interval,
    PlannedBlock,
    PlanningInputs,
    PlanningPrefs,
    PlanResult,
    PlanWarning,
    TaskCandidate,
    Unscheduled,
    UnscheduledReason,
)
from app.models.enums import (
    SCHEDULABLE_TASK_STATUSES,
    PlanBlockKind,
    PlanBlockStatus,
    Priority,
    TaskKind,
    TaskStatus,
)

ENGINE_VERSION = 1
STEP_MINUTES = 5
# New blocks today start at least this long after "now" (rounded up to STEP_MINUTES).
START_LEAD = timedelta(minutes=10)
# Without exam_prep_exclude_exam_day, preparation must end this long before the exam.
EXAM_PREP_MARGIN = timedelta(hours=2)
HEAVY_DAY_MINUTES = 600
DUE_SOON = timedelta(hours=48)
MAX_SUGGESTIONS = 5

PRIO: Mapping[Priority, int] = {
    Priority.URGENT: 3,
    Priority.HIGH: 2,
    Priority.MEDIUM: 1,
    Priority.LOW: 0,
}
# Commitments padded by buffer_minutes; personal time, breaks and plan blocks are not.
BUFFERED_KINDS = frozenset({"calendar_event", "class_slot", "schedule_item"})
# Existing blocks the planner keeps as they are (besides pinned and already-started ones).
KEEP_STATUSES = frozenset(
    {
        PlanBlockStatus.CONFIRMED,
        PlanBlockStatus.IN_PROGRESS,
        PlanBlockStatus.DONE,
        PlanBlockStatus.PARTIAL,
        PlanBlockStatus.SKIPPED,
    }
)
HISTORY_STATUSES = frozenset({PlanBlockStatus.MOVED, PlanBlockStatus.CANCELLED})
# Planned work not yet reported: it counts toward the task (not planned again) and the day.
OPEN_STATUSES = frozenset(
    {PlanBlockStatus.PROPOSED, PlanBlockStatus.CONFIRMED, PlanBlockStatus.IN_PROGRESS}
)
# Reported work: counts toward the day's focus time; the task's progress already has it.
WORKED_STATUSES = frozenset({PlanBlockStatus.DONE, PlanBlockStatus.PARTIAL})

# Preference fields that shape a plan (the hash ignores briefing/monitoring settings).
PLANNING_PREF_FIELDS: tuple[str, ...] = (
    "focus_start",
    "focus_end",
    "weekday_overrides",
    "breaks",
    "personal_time",
    "buffer_minutes",
    "break_minutes",
    "max_continuous_focus_minutes",
    "min_block_minutes",
    "max_block_minutes",
    "max_focus_minutes_per_day",
    "max_task_minutes_per_day",
    "max_utilization_percent",
    "planning_horizon_days",
    "default_task_minutes",
    "exam_prep_default_minutes",
    "exam_prep_lead_days",
    "exam_prep_exclude_exam_day",
)

Span = tuple[datetime, datetime]
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_FAR_FUTURE = datetime(9999, 1, 1, tzinfo=UTC)

# --- time helpers ------------------------------------------------------------------------------


def zone_of(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def aware(value: datetime) -> datetime:
    """``value`` as an aware UTC instant (naive values are taken as UTC, e.g. from SQLite)."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def minutes_between(start: datetime, end: datetime) -> int:
    return int((end - start).total_seconds() // 60)


def ceil_step(value: datetime) -> datetime:
    step = STEP_MINUTES * 60
    seconds = (value - _EPOCH) // timedelta(microseconds=1)
    unit = step * 1_000_000
    return _EPOCH + timedelta(microseconds=-(-seconds // unit) * unit)


def floor_minutes(minutes: int, step: int = STEP_MINUTES) -> int:
    return minutes - minutes % step if minutes > 0 else minutes


def ceil_minutes(minutes: int, step: int = STEP_MINUTES) -> int:
    return -(-minutes // step) * step


def local_instant(day: date, wall: time, zone: ZoneInfo) -> datetime:
    """The UTC instant of a local wall time (DST gaps normalized by the UTC round trip)."""
    return datetime.combine(day, wall, tzinfo=zone).astimezone(UTC)


def day_bounds(day: date, zone: ZoneInfo) -> Span:
    """[start, end) of a local calendar day, in UTC."""
    return local_instant(day, time(0), zone), local_instant(day + timedelta(days=1), time(0), zone)


def local_date(value: datetime, zone: ZoneInfo) -> date:
    return aware(value).astimezone(zone).date()


def overlaps(a: Span, b: Span) -> bool:
    """Half-open intervals intersect (touching is not overlapping)."""
    return a[0] < b[1] and b[0] < a[1]


def subtract(base: Span, cuts: Iterable[Span]) -> list[Span]:
    """``base`` minus every cut, as sorted disjoint spans."""
    segments = [base]
    for cut_start, cut_end in sorted(cuts):
        result: list[Span] = []
        for start, end in segments:
            if cut_end <= start or cut_start >= end:
                result.append((start, end))
                continue
            if cut_start > start:
                result.append((start, cut_start))
            if cut_end < end:
                result.append((cut_end, end))
        segments = result
    return segments


def union_minutes(spans: Iterable[Span], lo: datetime, hi: datetime) -> int:
    """Minutes covered by the union of ``spans`` clipped to [lo, hi)."""
    clipped = sorted((max(s, lo), min(e, hi)) for s, e in spans if s < hi and e > lo)
    total = 0
    cur_start: datetime | None = None
    cur_end: datetime | None = None
    for start, end in clipped:
        if cur_end is None or start > cur_end:
            if cur_start is not None and cur_end is not None:
                total += minutes_between(cur_start, cur_end)
            cur_start, cur_end = start, end
        else:
            cur_end = max(cur_end, end)
    if cur_start is not None and cur_end is not None:
        total += minutes_between(cur_start, cur_end)
    return total


def focus_window(prefs: PlanningPrefs, day: date, zone: ZoneInfo) -> Span | None:
    """The day's planning window (a weekday override wins; ``None`` override = no planning)."""
    weekday = day.weekday()
    if weekday in prefs.weekday_overrides:
        override = prefs.weekday_overrides[weekday]
        if override is None:
            return None
        start_t, end_t = override.start, override.end
    else:
        start_t, end_t = prefs.focus_start, prefs.focus_end
    start, end = local_instant(day, start_t, zone), local_instant(day, end_t, zone)
    return (start, end) if end > start else None


def preference_windows(prefs: PlanningPrefs, day: date, zone: ZoneInfo) -> list[Span]:
    """Breaks and personal time on ``day`` (never planned over, not buffered)."""
    spans: list[Span] = []
    for window in (*prefs.breaks, *prefs.personal_time):
        if day.weekday() in window.weekdays:
            start = local_instant(day, window.start, zone)
            end = local_instant(day, window.end, zone)
            if end > start:
                spans.append((start, end))
    return spans


def due_deadline(task: TaskCandidate, zone: ZoneInfo) -> datetime | None:
    """The due instant; a date-only due means 23:59 local on that date."""
    if task.due_at is None:
        return None
    due = aware(task.due_at)
    if task.due_has_time:
        return due
    return local_instant(local_date(due, zone), time(23, 59), zone)


def task_deadline(task: TaskCandidate, prefs: PlanningPrefs, zone: ZoneInfo) -> datetime | None:
    """When work on the task must be finished. Exam prep: the start of the exam day
    (``exam_prep_exclude_exam_day``) else two hours before the exam; never after its own due."""
    due = due_deadline(task, zone)
    if task.kind == TaskKind.EXAM_PREP and task.exam_at is not None:
        exam_at = aware(task.exam_at)
        if prefs.exam_prep_exclude_exam_day:
            deadline = day_bounds(local_date(exam_at, zone), zone)[0]
        else:
            deadline = exam_at - EXAM_PREP_MARGIN
        return min(deadline, due) if due is not None else deadline
    return due


# --- the inputs hash -------------------------------------------------------------------------


def _canon(value: Any) -> Any:
    if isinstance(value, datetime):
        return aware(value).isoformat()
    if isinstance(value, date | time):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, BaseModel):
        return _canon(value.model_dump(mode="json"))
    if isinstance(value, Mapping):
        return {str(k): _canon(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, list | tuple):
        return [_canon(v) for v in value]
    return value


def hash_relevant_blocks(blocks: Iterable[ExistingBlock]) -> list[ExistingBlock]:
    """Existing blocks that are inputs rather than the engine's own output: pinned ones and
    every block whose status the user (or a check-in) changed. Unpinned ``proposed`` blocks
    are what the last run wrote; excluding them keeps regeneration with unchanged inputs a
    no-op."""
    return [
        b
        for b in blocks
        if b.status not in HISTORY_STATUSES and (b.pinned or b.status != PlanBlockStatus.PROPOSED)
    ]


def compute_inputs_hash(inputs: PlanningInputs) -> str:
    """SHA-256 of the canonical inputs. ``now`` is reduced to what changes a plan: today's
    local date and which deadlines have passed (later "now"s inside the same state only
    shrink today's window, which the stored plan already respects)."""
    zone = zone_of(inputs.timezone)
    now = aware(inputs.now)
    prefs = inputs.prefs
    payload = {
        "v": ENGINE_VERSION,
        "tz": inputs.timezone,
        "today": local_date(now, zone),
        "start": inputs.start_date,
        "days": inputs.days,
        "prefs": {name: getattr(prefs, name) for name in PLANNING_PREF_FIELDS},
        "busy": sorted(
            [[iv.start, iv.end, iv.kind, iv.fixed, iv.ref_type, iv.ref_id] for iv in inputs.busy],
            key=lambda row: json.dumps(_canon(row)),
        ),
        "tasks": sorted(
            (
                {
                    "id": t.id,
                    "kind": t.kind,
                    "category": t.category,
                    "priority": t.priority,
                    "status": t.status,
                    "due_at": t.due_at,
                    "due_has_time": t.due_has_time,
                    "not_before": t.not_before,
                    "remaining": t.remaining_minutes,
                    "assumed": t.estimate_assumed,
                    "deps": sorted(str(d) for d in t.depends_on),
                    "schedule_item_id": t.schedule_item_id,
                    "exam_at": t.exam_at,
                    "reschedule_count": t.reschedule_count,
                    "created_at": t.created_at,
                    "passed": ((dl := task_deadline(t, prefs, zone)) is not None and dl <= now),
                }
                for t in inputs.tasks
            ),
            key=lambda row: str(row["id"]),
        ),
        "blocks": sorted(
            (
                [b.id, b.task_id, b.kind, b.status, b.starts_at, b.ends_at, b.pinned]
                for b in hash_relevant_blocks(inputs.existing_blocks)
            ),
            key=lambda row: str(row[0]),
        ),
        "overrides": dict(inputs.capacity_overrides),
        "hints": sorted(([h.task_id, h.boost] for h in inputs.hints), key=lambda row: str(row[0])),
        "force": inputs.force_reshuffle,
    }
    encoded = json.dumps(_canon(payload), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# --- planner state -----------------------------------------------------------------------------


@dataclass
class _Day:
    date: date
    index: int
    bounds: Span
    window: Span | None
    override: int | None
    raw_busy: list[Span] = field(default_factory=list)  # commitments (unpadded)
    cuts: list[Span] = field(default_factory=list)  # everything new blocks must avoid
    free: list[list[datetime]] = field(default_factory=list)  # mutable [start, end]
    floor: datetime | None = None  # earliest start of a new block
    occupied: list[Span] = field(default_factory=list)  # task work blocks, any source
    kept_minutes: int = 0
    free_minutes: int = 0
    cap: int = 0
    cap_start: int = 0
    work_minutes: int = 0  # task minutes in the final plan (kept + sticky + new)
    per_task: dict[uuid.UUID, int] = field(default_factory=dict)


@dataclass
class _Task:
    c: TaskCandidate
    deadline: datetime  # placement deadline (horizon end without a due date or when overdue)
    real_deadline: datetime | None
    overdue: bool
    remaining: int
    band: int = 3
    key: tuple[Any, ...] = ()
    demand: int = 0
    last_end: datetime | None = None
    unmet: bool = False
    moved_conflict: bool = False
    moved_from: datetime | None = None
    reason: UnscheduledReason | None = None
    capacity_limited: bool = False
    quota_hit: bool = False
    deferred: bool = False
    spread_days: int = 0
    placed_any: bool = False
    # Shortest block allowed: min_block_minutes, or the whole task when its remaining time
    # (from the inputs, before kept blocks are counted) is shorter than that. Fixed per task, so
    # a regeneration from the kept blocks makes the same choice.
    min_chunk: int = 0


class _Planner:
    def __init__(self, inputs: PlanningInputs) -> None:
        self.inputs = inputs
        self.prefs = inputs.prefs
        self.zone = zone_of(inputs.timezone)
        self.now = aware(inputs.now)
        self.today = local_date(self.now, self.zone)
        self.break_td = timedelta(minutes=self.prefs.break_minutes)
        self.days: list[_Day] = []
        for i in range(max(0, inputs.days)):
            d = inputs.start_date + timedelta(days=i)
            window = focus_window(self.prefs, d, self.zone) if d >= self.today else None
            self.days.append(
                _Day(
                    date=d,
                    index=i,
                    bounds=day_bounds(d, self.zone),
                    window=window,
                    override=inputs.capacity_overrides.get(d),
                )
            )
        self.by_date = {d.date: d for d in self.days}
        if self.days:
            self.horizon_start = self.days[0].bounds[0]
            self.horizon_end = self.days[-1].bounds[1]
        else:
            self.horizon_start = self.horizon_end = day_bounds(inputs.start_date, self.zone)[0]
        self.blocks: list[PlannedBlock] = []
        self.warnings: list[PlanWarning] = []
        self.unscheduled: list[Unscheduled] = []
        self.tasks: dict[uuid.UUID, _Task] = {}
        self.sticky: dict[uuid.UUID, list[ExistingBlock]] = {}
        self.reusable_breaks: dict[Span, uuid.UUID] = {}
        self.pinned_conflicts: list[ExistingBlock] = []
        self.order: list[_Task] = []
        self.hints = {h.task_id: int(h.boost) for h in inputs.hints}

    # --- helpers ---------------------------------------------------------------------------

    def day_of(self, instant: datetime) -> _Day | None:
        return self.by_date.get(local_date(instant, self.zone))

    def _warn(self, code: str, **kw: Any) -> None:
        self.warnings.append(PlanWarning(code=code, **kw))

    def _unscheduled(self, t: _Task, reason: UnscheduledReason, minutes: int) -> None:
        t.reason = reason
        self.unscheduled.append(Unscheduled(task_id=t.c.id, minutes=minutes, reason=reason))

    # --- 1. tasks ----------------------------------------------------------------------------

    def _prepare_tasks(self) -> None:
        for c in sorted(self.inputs.tasks, key=lambda t: str(t.id)):
            if c.status == TaskStatus.BLOCKED:
                self._warn("blocked", task_id=c.id)
                self.unscheduled.append(
                    Unscheduled(task_id=c.id, minutes=max(0, c.remaining_minutes), reason="blocked")
                )
                continue
            if c.status not in SCHEDULABLE_TASK_STATUSES:
                continue
            remaining = ceil_minutes(max(0, c.remaining_minutes))
            deadline = task_deadline(c, self.prefs, self.zone)
            if c.kind == TaskKind.EXAM_PREP and c.exam_at is not None:
                if aware(c.exam_at) <= self.now:
                    self._warn("exam_past", task_id=c.id)
                    self.unscheduled.append(
                        Unscheduled(task_id=c.id, minutes=remaining, reason="past_due")
                    )
                    continue
            overdue = (
                deadline is not None
                and deadline <= self.now
                and not (c.kind == TaskKind.EXAM_PREP and c.exam_at is not None)
            )
            if overdue and deadline is not None:
                self._warn("past_due", task_id=c.id, detail={"due_at": deadline.isoformat()})
            placement = self.horizon_end if deadline is None or overdue else deadline
            self.tasks[c.id] = _Task(
                c=c,
                deadline=placement,
                real_deadline=deadline,
                overdue=overdue,
                remaining=remaining,
                min_chunk=min(self.prefs.min_block_minutes, remaining),
            )

    # --- 2. existing blocks ------------------------------------------------------------------

    def _commitment_overlap(self, span: Span) -> bool:
        return any(overlaps(span, (aware(iv.start), aware(iv.end))) for iv in self.inputs.busy)

    def _count_block(self, t: _Task | None, day: _Day | None, b: ExistingBlock) -> None:
        """Account an existing block the planner keeps: planned (open) work counts toward
        its task and day; reported work toward the day only."""
        start, end = aware(b.starts_at), aware(b.ends_at)
        minutes = minutes_between(start, end)
        counts_day = b.status in OPEN_STATUSES or b.status in WORKED_STATUSES
        if day is not None and b.kind == PlanBlockKind.TASK and counts_day:
            day.kept_minutes += minutes
            day.work_minutes += minutes
            if b.task_id is not None:
                day.per_task[b.task_id] = day.per_task.get(b.task_id, 0) + minutes
        if t is not None and b.kind == PlanBlockKind.TASK and counts_day:
            if b.status in OPEN_STATUSES:
                t.remaining = max(0, t.remaining - minutes)
            t.last_end = end if t.last_end is None else max(t.last_end, end)

    def _classify_existing(self) -> None:
        ordered = sorted(self.inputs.existing_blocks, key=lambda b: (aware(b.starts_at), str(b.id)))
        for b in ordered:
            if b.status in HISTORY_STATUSES:
                continue
            start, end = aware(b.starts_at), aware(b.ends_at)
            if end <= start:
                continue
            day = self.day_of(start)
            past = start < self.now
            if b.kind == PlanBlockKind.BREAK:
                if day is None:
                    continue
                if b.pinned or b.status != PlanBlockStatus.PROPOSED or past:
                    self._keep(b, day, None)
                else:
                    self.reusable_breaks[(start, end)] = b.id
                continue
            t = self.tasks.get(b.task_id) if b.task_id is not None else None
            if day is None:
                # Outside the planned days: context only (the work is already planned).
                self._count_block(t, None, b)
                continue
            fixed = b.pinned or b.status in KEEP_STATUSES or past
            if not fixed:
                if t is not None:
                    self.sticky.setdefault(t.c.id, []).append(b)
                continue  # the task is finished (or not plannable): the block is dropped
            if (
                not past
                and t is None
                and b.status
                in (
                    PlanBlockStatus.PROPOSED,
                    PlanBlockStatus.CONFIRMED,
                )
            ):
                continue  # future block of a finished task: dropped (cancelled)
            conflict = not past and (
                self._commitment_overlap((start, end))
                or any(
                    overlaps((start, end), window)
                    for window in preference_windows(self.prefs, day.date, self.zone)
                )
            )
            # A confirmed (unpinned) block moves when new busy time, a break or personal time
            # now overlaps it, or when it now ends after the task's deadline (C.3).
            late = not past and t is not None and end > t.deadline
            if (conflict or late) and b.status == PlanBlockStatus.CONFIRMED and not b.pinned:
                if t is not None:
                    t.moved_conflict = t.moved_conflict or conflict
                    t.moved_from = start if t.moved_from is None else min(t.moved_from, start)
                continue  # becomes movable: replaced elsewhere
            if conflict and b.pinned and b.status in OPEN_STATUSES:
                self.pinned_conflicts.append(b)
                self._warn(
                    "pinned_conflict",
                    date=day.date,
                    task_id=b.task_id,
                    detail={"block_id": str(b.id)},
                )
            self._keep(b, day, t)

    def _keep(self, b: ExistingBlock, day: _Day, t: _Task | None) -> None:
        start, end = aware(b.starts_at), aware(b.ends_at)
        codes: list[str] = []
        if b.pinned:
            codes.append("user_pinned")
        elif b.status == PlanBlockStatus.CONFIRMED:
            codes.append("user_confirmed")
        self.blocks.append(
            PlannedBlock(
                kind=b.kind,
                task_id=b.task_id,
                starts_at=start,
                ends_at=end,
                minutes=minutes_between(start, end),
                reason_codes=tuple(codes),
                kept_block_id=b.id,
            )
        )
        # Every kept block's time stays taken (a skipped one too: it remains on record);
        # only work blocks form focus runs.
        day.cuts.append((start, end))
        if b.kind == PlanBlockKind.TASK and b.status != PlanBlockStatus.SKIPPED:
            day.occupied.append((start, end))
        self._count_block(t, day, b)

    # --- 3. free time and capacity -------------------------------------------------------------

    def _build_days(self) -> None:
        p = self.prefs
        lead_floor = ceil_step(self.now + START_LEAD)
        for day in self.days:
            day.raw_busy = [
                (aware(iv.start), aware(iv.end))
                for iv in self.inputs.busy
                if aware(iv.start) < day.bounds[1] and aware(iv.end) > day.bounds[0]
            ]
            day.occupied.sort()
            if day.window is None:
                continue
            start, end = day.window
            if day.date == self.today:
                start = max(start, self.now)
            if start >= end:
                day.window = None
                continue
            for iv in self.inputs.busy:
                padded = iv.padded(p.buffer_minutes) if iv.kind in BUFFERED_KINDS else iv
                span = (aware(padded.start), aware(padded.end))
                if overlaps(span, (start, end)):
                    day.cuts.append(span)
            day.cuts.extend(preference_windows(p, day.date, self.zone))
            segments = [
                [s, e]
                for s, e in subtract((start, end), day.cuts)
                if minutes_between(s, e) >= p.min_block_minutes
            ]
            day.free = segments
            day.floor = max(day.window[0], lead_floor) if day.date == self.today else start
            day.free_minutes = sum(minutes_between(s, e) for s, e in segments)
            limits = [
                p.max_focus_minutes_per_day - day.kept_minutes,
                day.free_minutes * p.max_utilization_percent // 100,
            ]
            if day.override is not None:
                limits.append(day.override - day.kept_minutes)
            day.cap = max(0, min(limits))
            day.cap_start = day.cap

    # --- 4. order ------------------------------------------------------------------------------

    def _order(self) -> None:
        p = self.prefs
        lead = timedelta(days=p.exam_prep_lead_days)
        for t in self.tasks.values():
            c = t.c
            t.demand = t.remaining
            if t.real_deadline is not None and (t.overdue or t.real_deadline <= self.horizon_end):
                t.band = 0
            elif (
                c.kind == TaskKind.EXAM_PREP
                and c.exam_at is not None
                and aware(c.exam_at) <= self.horizon_end + lead
            ):
                t.band = 1
            elif t.real_deadline is not None:
                t.band = 2
            else:
                t.band = 3
            basis = t.real_deadline if t.overdue and t.real_deadline is not None else t.deadline
            last_day = local_date(basis - timedelta(microseconds=1), self.zone)
            days_needed = math.ceil(t.remaining / max(1, p.max_task_minutes_per_day))
            latest_start = last_day.toordinal() - days_needed
            due_key = t.real_deadline if t.real_deadline is not None else _FAR_FUTURE
            boost = self.hints.get(c.id, 0)
            t.key = (
                t.band,
                latest_start,
                -(PRIO.get(c.priority, 1) + boost),
                due_key,
                aware(c.created_at),
                str(c.id),
            )

        dependents: dict[uuid.UUID, list[uuid.UUID]] = {tid: [] for tid in self.tasks}
        indegree: dict[uuid.UUID, int] = {tid: 0 for tid in self.tasks}
        for t in self.tasks.values():
            for dep in dict.fromkeys(t.c.depends_on):
                if dep == t.c.id:
                    continue
                if dep not in self.tasks:
                    t.unmet = True  # a prerequisite that cannot be planned (blocked, ...)
                    continue
                dependents[dep].append(t.c.id)
                indegree[t.c.id] += 1
        heap: list[tuple[tuple[Any, ...], uuid.UUID]] = [
            (self.tasks[tid].key, tid) for tid, n in indegree.items() if n == 0
        ]
        heapq.heapify(heap)
        while heap:
            _, tid = heapq.heappop(heap)
            self.order.append(self.tasks[tid])
            for child in sorted(dependents[tid], key=str):
                indegree[child] -= 1
                if indegree[child] == 0:
                    heapq.heappush(heap, (self.tasks[child].key, child))
        ordered = {t.c.id for t in self.order}
        for tid in sorted((tid for tid in self.tasks if tid not in ordered), key=str):
            t = self.tasks[tid]
            self._warn("dependency_cycle", task_id=tid)
            self._unscheduled(t, "dependency_cycle", t.remaining)

    # --- 5. runs of continuous focus -------------------------------------------------------

    def _run_before(self, day: _Day, at: datetime) -> tuple[int, datetime | None]:
        """Minutes of the focus run ending at ``at`` (blocks separated by less than a break)
        and the end of the block right before ``at``."""
        run = 0
        cursor = at
        chain_end: datetime | None = None
        for start, end in sorted(day.occupied, key=lambda s: s[1], reverse=True):
            if end > cursor:
                continue
            if cursor - end < self.break_td:
                run += minutes_between(start, end)
                if chain_end is None:
                    chain_end = end
                cursor = start
            else:
                break
        return run, chain_end

    def _run_after(self, day: _Day, at: datetime) -> tuple[int, datetime | None]:
        """Minutes of the focus run starting within a break after ``at``, and its first
        block's start."""
        run = 0
        cursor = at
        first: datetime | None = None
        for start, end in sorted(day.occupied):
            if start < cursor:
                continue
            if start - cursor < self.break_td:
                run += minutes_between(start, end)
                if first is None:
                    first = start
                cursor = end
            else:
                break
        return run, first

    def _run_ok(self, day: _Day, start: datetime, end: datetime) -> bool:
        before, _ = self._run_before(day, start)
        after, _ = self._run_after(day, end)
        total = before + minutes_between(start, end) + after
        return total <= self.prefs.max_continuous_focus_minutes

    def _fit(
        self,
        day: _Day,
        lo: datetime,
        hi: datetime,
        want: int,
        min_chunk: int,
        remaining: int,
    ) -> Span | None:
        """The earliest block in [lo, hi) of at most ``want`` minutes (>= ``min_chunk``)
        that keeps every focus run within max_continuous_focus_minutes."""
        p = self.prefs
        start = ceil_step(lo)
        for _ in range(64):  # each retry moves past a run; a day has few runs
            if minutes_between(start, hi) < min_chunk:
                return None
            before, chain_end = self._run_before(day, start)
            room = p.max_continuous_focus_minutes - before
            if before > 0 and room < min_chunk and chain_end is not None:
                start = ceil_step(chain_end + self.break_td)
                continue
            limit = min(want, p.max_block_minutes, room, minutes_between(start, hi))
            after, nxt = self._run_after(day, start + timedelta(minutes=limit))
            if nxt is not None and before + limit + after > p.max_continuous_focus_minutes:
                rest = minutes_between(start, nxt - self.break_td)
                chained = p.max_continuous_focus_minutes - before - after
                limit = max(min(limit, rest), min(limit, chained))
            limit = floor_minutes(limit)
            if limit < min_chunk:
                return None
            leftover = remaining - limit
            if 0 < leftover < p.min_block_minutes:
                shorter = limit - (p.min_block_minutes - leftover)
                if shorter >= min_chunk:
                    limit = shorter
            return start, start + timedelta(minutes=limit)
        return None

    def _reserve(self, day: _Day, t: _Task, span: Span) -> int:
        start, end = span
        minutes = minutes_between(start, end)
        for seg in day.free:
            if seg[0] <= start and end <= seg[1]:
                index = day.free.index(seg)
                pieces = [[seg[0], start], [end, seg[1]]]
                day.free[index : index + 1] = [x for x in pieces if x[1] > x[0]]
                break
        day.occupied.append(span)
        day.occupied.sort()
        day.cap = max(0, day.cap - minutes)
        day.work_minutes += minutes
        day.per_task[t.c.id] = day.per_task.get(t.c.id, 0) + minutes
        t.remaining = max(0, t.remaining - minutes)
        t.last_end = end if t.last_end is None else max(t.last_end, end)
        return minutes

    def _prereqs(self, t: _Task) -> list[_Task]:
        return [self.tasks[d] for d in dict.fromkeys(t.c.depends_on) if d in self.tasks]

    # --- 6. sticky pass ------------------------------------------------------------------------

    def _sticky_pass(self) -> None:
        for t in self.order:
            candidates = sorted(
                self.sticky.get(t.c.id, []), key=lambda b: (aware(b.starts_at), str(b.id))
            )
            for b in candidates:
                ok, conflict = (
                    (False, False) if self.inputs.force_reshuffle else self._sticky_ok(t, b)
                )
                start = aware(b.starts_at)
                if ok:
                    day = self.day_of(start)
                    assert day is not None
                    self._reserve(day, t, (start, aware(b.ends_at)))
                    self.blocks.append(
                        PlannedBlock(
                            kind=PlanBlockKind.TASK,
                            task_id=t.c.id,
                            starts_at=start,
                            ends_at=aware(b.ends_at),
                            minutes=minutes_between(start, aware(b.ends_at)),
                            reason_codes=("kept_from_previous_plan",),
                            kept_block_id=b.id,
                        )
                    )
                    t.placed_any = True
                else:
                    if conflict:
                        t.moved_conflict = True
                    t.moved_from = start if t.moved_from is None else min(t.moved_from, start)

    def _sticky_ok(self, t: _Task, b: ExistingBlock) -> tuple[bool, bool]:
        """(keep, failed_because_of_new_busy_time)."""
        start, end = aware(b.starts_at), aware(b.ends_at)
        minutes = minutes_between(start, end)
        day = self.day_of(start)
        if day is None or day.window is None or t.unmet:
            return False, False
        if minutes > t.remaining or end > t.deadline:
            return False, False
        if t.c.not_before is not None and start < aware(t.c.not_before):
            return False, False
        for pre in self._prereqs(t):
            if pre.reason is not None or pre.remaining > 0:
                return False, False
            if pre.last_end is not None and pre.last_end > start:
                return False, False
        inside = any(seg[0] <= start and end <= seg[1] for seg in day.free)
        if not inside:
            return False, any(overlaps((start, end), cut) for cut in day.cuts)
        if day.cap < minutes:
            return False, False
        if day.per_task.get(t.c.id, 0) + minutes > self.prefs.max_task_minutes_per_day:
            return False, False
        if not self._run_ok(day, start, end):
            return False, False
        return True, False

    # --- 7. allocation -----------------------------------------------------------------------

    def _allocate(self) -> None:
        for t in self.order:
            if t.reason is not None:
                continue
            prereqs = self._prereqs(t)
            if t.unmet or any(pre.reason is not None or pre.remaining > 0 for pre in prereqs):
                if t.remaining > 0:
                    self._unscheduled(t, "dependency_unmet", t.remaining)
                else:
                    t.reason = "dependency_unmet"
                continue
            if t.remaining <= 0:
                continue
            self._allocate_task(t)
            if t.remaining > 0 and t.reason is None:
                self._unscheduled(t, self._why(t), t.remaining)

    def _why(self, t: _Task) -> UnscheduledReason:
        if t.real_deadline is not None and t.real_deadline <= self.now and not t.overdue:
            return "past_due"
        if t.deferred:
            return "beyond_horizon"
        if t.capacity_limited:
            return "no_capacity_before_due"
        return "no_free_window"

    def _allocate_task(self, t: _Task) -> None:
        c, p = t.c, self.prefs
        earliest = self.now
        if c.not_before is not None:
            earliest = max(earliest, aware(c.not_before))
        prereqs = self._prereqs(t)
        for pre in prereqs:
            if pre.last_end is not None:
                earliest = max(earliest, pre.last_end)
        if earliest >= self.horizon_end:
            self._unscheduled(t, "beyond_horizon", t.remaining)
            return
        deadline = t.deadline
        if deadline <= earliest:
            if t.real_deadline is not None and t.real_deadline <= self.now:
                self._unscheduled(t, "past_due", t.remaining)
            else:
                self._unscheduled(t, "no_capacity_before_due", t.remaining)
            return
        days_t = [d for d in self.days if d.bounds[1] > earliest and d.bounds[0] < deadline]
        base_codes = self._base_codes(t, bool(prereqs))
        if c.kind == TaskKind.EXAM_PREP and c.exam_at is not None:
            exam_day = local_date(aware(c.exam_at), self.zone)
            last_day = exam_day - timedelta(days=1) if p.exam_prep_exclude_exam_day else exam_day
            first_day = max(
                last_day - timedelta(days=p.exam_prep_lead_days - 1),
                local_date(earliest, self.zone),
            )
            lead_count = (last_day - first_day).days + 1
            if lead_count <= 0:
                self._unscheduled(t, "past_due", t.remaining)
                return
            t.spread_days = lead_count
            quota = min(
                ceil_minutes(math.ceil(t.remaining / lead_count), 15),
                p.max_task_minutes_per_day,
            )
            lead_days = [d for d in days_t if first_day <= d.date <= last_day]
            self._fill(t, lead_days, quota, earliest, base_codes)
            horizon_last = self.days[-1].date if self.days else self.inputs.start_date
            if t.remaining > 0:
                if last_day > horizon_last:
                    t.deferred = True  # the rest belongs to lead days after the horizon
                else:
                    self._fill(t, days_t, p.max_task_minutes_per_day, earliest, base_codes)
        else:
            self._fill(t, days_t, p.max_task_minutes_per_day, earliest, base_codes)

    def _base_codes(self, t: _Task, after_dependency: bool) -> list[str]:
        c = t.c
        codes: list[str] = []
        if t.overdue:
            codes.append("overdue")
        elif c.kind == TaskKind.EXAM_PREP and c.exam_at is not None:
            codes.append("exam_prep_for")
        elif t.real_deadline is not None and t.real_deadline - self.now <= DUE_SOON:
            codes.append("due_soon")
        if c.priority in (Priority.HIGH, Priority.URGENT):
            codes.append("priority")
        if after_dependency:
            codes.append("after_dependency")
        if c.estimate_assumed:
            codes.append("estimate_assumed")
        if c.reschedule_count > 0:
            codes.append("carried_over")
        if t.moved_conflict:
            codes.append("moved_due_to_conflict")
        if c.reschedule_count >= 3:
            codes.append("moved_often")
        return codes

    def _fill(
        self,
        t: _Task,
        days: Sequence[_Day],
        quota: int,
        earliest: datetime,
        base_codes: list[str],
    ) -> None:
        # A pass over the days can leave a tail shorter than the chunk size it was cut with;
        # another pass places that tail on the earliest day it fits (so a regeneration that
        # starts from the shorter remainder reaches the same plan).
        for _ in range(3):
            before = t.remaining
            self._fill_pass(t, days, quota, earliest, base_codes)
            if t.remaining <= 0 or t.remaining == before:
                return

    def _fill_pass(
        self,
        t: _Task,
        days: Sequence[_Day],
        quota: int,
        earliest: datetime,
        base_codes: list[str],
    ) -> None:
        p = self.prefs
        for day in days:
            if t.remaining <= 0:
                return
            if day.window is None or day.floor is None:
                continue
            while t.remaining > 0:
                used = day.per_task.get(t.c.id, 0)
                min_chunk = t.min_chunk
                target = min(quota - used, t.remaining)
                if 0 < t.remaining - target < min_chunk and day is not days[-1]:
                    # The daily cap would leave a tail shorter than a block: stop earlier so
                    # the rest can still be placed on a later day as one block >= min_block.
                    target = t.remaining - min_chunk
                want = min(target, day.cap)
                if want < min_chunk:
                    if day.cap < min_chunk and day.free_minutes > 0:
                        t.capacity_limited = True
                    if quota - used < min_chunk and quota >= p.max_task_minutes_per_day:
                        t.quota_hit = True
                        t.capacity_limited = True
                    break
                slot: Span | None = None
                for seg in day.free:
                    lo = max(seg[0], earliest, day.floor)
                    hi = min(seg[1], t.deadline)
                    if hi <= lo:
                        continue
                    slot = self._fit(day, lo, hi, want, min_chunk, target)
                    if slot is not None:
                        break
                if slot is None:
                    break
                codes = list(base_codes)
                if t.spread_days > 1:
                    codes.append("spread_across_days")
                if t.quota_hit:
                    codes.append("daily_task_cap")
                if day.override is not None:
                    codes.append("capacity_override")
                codes.append("earliest_free_slot")
                moved_from = t.moved_from if not t.placed_any else None
                minutes = self._reserve(day, t, slot)
                self.blocks.append(
                    PlannedBlock(
                        kind=PlanBlockKind.TASK,
                        task_id=t.c.id,
                        starts_at=slot[0],
                        ends_at=slot[1],
                        minutes=minutes,
                        reason_codes=tuple(codes),
                        moved_from=moved_from,
                    )
                )
                t.placed_any = True

    # --- 8. breaks ---------------------------------------------------------------------------

    def _breaks(self) -> None:
        p = self.prefs
        for day in self.days:
            spans = sorted(day.occupied)
            for (_, a_end), (b_start, _) in itertools.pairwise(spans):
                gap = b_start - a_end
                if not (self.break_td <= gap <= 2 * self.break_td):
                    continue
                before, _ = self._run_before(day, a_end)
                after, _ = self._run_after(day, b_start)
                if before + after <= p.max_continuous_focus_minutes:
                    continue  # no rest was needed between these blocks
                span = (a_end, a_end + self.break_td)
                if any(overlaps(span, cut) for cut in day.cuts):
                    continue
                if any(
                    b.kind == PlanBlockKind.BREAK and overlaps(span, (b.starts_at, b.ends_at))
                    for b in self.blocks
                ):
                    continue
                self.blocks.append(
                    PlannedBlock(
                        kind=PlanBlockKind.BREAK,
                        task_id=None,
                        starts_at=span[0],
                        ends_at=span[1],
                        minutes=p.break_minutes,
                        reason_codes=("focus_break",),
                        kept_block_id=self.reusable_breaks.get(span),
                    )
                )

    # --- 9. loads and warnings ---------------------------------------------------------------

    def _loads(self) -> tuple[list[DayLoad], list[PlanWarning]]:
        suggestions: list[PlanWarning] = []
        demand_tasks = [
            t for t in self.tasks.values() if t.real_deadline is not None and t.demand > 0
        ]
        loads: list[DayLoad] = []
        cap_cum = 0
        for day in self.days:
            cap_cum += day.cap_start
            end = day.bounds[1]
            due_today = [
                t
                for t in demand_tasks
                if t.real_deadline is not None
                and (
                    (day.index == 0 and t.real_deadline < day.bounds[0])
                    or day.bounds[0] <= t.real_deadline < end
                )
            ]
            cum = [t for t in demand_tasks if t.real_deadline is not None and t.real_deadline < end]
            demand_cum = sum(t.demand for t in cum)
            deficit = demand_cum - cap_cum
            overload = deficit if deficit > 0 and due_today else 0
            if overload > 0:
                self._warn(
                    "overloaded",
                    date=day.date,
                    detail={
                        "deficit_minutes": deficit,
                        "demand_minutes": demand_cum,
                        "capacity_minutes": cap_cum,
                        "task_count": len(cum),
                    },
                )
                low = sorted(
                    (t for t in cum if t.c.priority in (Priority.LOW, Priority.MEDIUM)),
                    key=lambda t: (PRIO.get(t.c.priority, 1), t.key),
                )
                if low:
                    suggestions.append(
                        PlanWarning(
                            code="drop_low_priority",
                            date=day.date,
                            task_id=low[0].c.id,
                            detail={"minutes": low[0].demand},
                        )
                    )
            fixed = union_minutes(day.raw_busy, day.bounds[0], day.bounds[1])
            if fixed + day.work_minutes > HEAVY_DAY_MINUTES:
                self._warn(
                    "heavy_day",
                    date=day.date,
                    detail={"fixed_minutes": fixed, "planned_minutes": day.work_minutes},
                )
            loads.append(
                DayLoad(
                    date=day.date,
                    free_minutes=day.free_minutes,
                    capacity_minutes=day.cap_start,
                    fixed_minutes=fixed,
                    planned_minutes=day.work_minutes,
                    demand_due_minutes=sum(t.demand for t in due_today),
                    overload_minutes=overload,
                )
            )
        for u in self.unscheduled:
            t = self.tasks.get(u.task_id)
            if t is None or t.real_deadline is None or u.minutes <= 0:
                continue
            if u.reason in ("dependency_cycle", "beyond_horizon", "blocked"):
                continue
            if t.real_deadline > self.horizon_end:
                continue
            self._warn("deadline_risk", task_id=u.task_id, detail={"minutes": u.minutes})
            suggestions.append(
                PlanWarning(code="extend_due", task_id=u.task_id, detail={"minutes": u.minutes})
            )
        for b in self.pinned_conflicts:
            suggestions.append(
                PlanWarning(
                    code="unpin_block",
                    date=local_date(aware(b.starts_at), self.zone),
                    task_id=b.task_id,
                    detail={"block_id": str(b.id)},
                )
            )
        unique: dict[tuple[Any, ...], PlanWarning] = {}
        for s in suggestions:
            unique.setdefault((s.code, s.task_id, s.detail.get("block_id")), s)
        return loads, list(unique.values())[:MAX_SUGGESTIONS]

    # --- run ---------------------------------------------------------------------------------

    def run(self) -> PlanResult:
        self._prepare_tasks()
        self._classify_existing()
        self._build_days()
        self._order()
        self._sticky_pass()
        self._allocate()
        self._breaks()
        loads, suggestions = self._loads()
        blocks = sorted(
            self.blocks,
            key=lambda b: (b.starts_at, b.kind.value, str(b.task_id), str(b.kept_block_id)),
        )
        warnings = _dedupe_warnings(self.warnings)
        unscheduled = sorted(self.unscheduled, key=lambda u: (u.reason, str(u.task_id)))
        return PlanResult(
            days=tuple(d.date for d in self.days),
            blocks=tuple(blocks),
            loads=tuple(loads),
            unscheduled=tuple(unscheduled),
            warnings=tuple(warnings),
            requires_confirmation=tuple(suggestions),
            inputs_hash=compute_inputs_hash(self.inputs),
        )


def _dedupe_warnings(warnings: Sequence[PlanWarning]) -> list[PlanWarning]:
    seen: set[str] = set()
    result: list[PlanWarning] = []
    for w in warnings:
        key = json.dumps(_canon([w.code, w.date, w.task_id, dict(w.detail)]), sort_keys=True)
        if key not in seen:
            seen.add(key)
            result.append(w)
    return result


def build_plan(inputs: PlanningInputs) -> PlanResult:
    """The plan for ``inputs.days`` local days from ``inputs.start_date`` (pure)."""
    return _Planner(inputs).run()


# --- helpers for single-block operations (move / exact placement) ------------------------------


def find_slot(
    inputs: PlanningInputs,
    *,
    minutes: int,
    after: datetime,
    exclude_block_ids: frozenset[uuid.UUID] = frozenset(),
) -> Span | None:
    """The earliest ``minutes``-long free span starting at or after ``after`` within the
    planned days: focus windows, busy time (buffered), breaks, personal time, every other
    active block and the focus-run rule are respected; daily caps are not (the user asked
    for this move)."""
    existing = tuple(
        ExistingBlock(
            id=b.id,
            task_id=b.task_id,
            kind=b.kind,
            status=b.status,
            starts_at=b.starts_at,
            ends_at=b.ends_at,
            pinned=True,
        )
        for b in inputs.existing_blocks
        if b.id not in exclude_block_ids
    )
    planner = _Planner(
        PlanningInputs(
            user_id=inputs.user_id,
            timezone=inputs.timezone,
            now=inputs.now,
            start_date=inputs.start_date,
            days=inputs.days,
            prefs=inputs.prefs,
            busy=inputs.busy,
            tasks=(),
            existing_blocks=existing,
            capacity_overrides={},
            hints=(),
        )
    )
    # Keep every non-history block as occupied time, whatever its task's state.
    for b in existing:
        if b.status in HISTORY_STATUSES:
            continue
        day = planner.day_of(aware(b.starts_at))
        if day is not None:
            planner._keep(b, day, None)
    planner._build_days()
    after = aware(after)
    for day in planner.days:
        if day.window is None or day.floor is None:
            continue
        for seg in day.free:
            lo = max(seg[0], after, day.floor)
            if seg[1] <= lo:
                continue
            slot = planner._fit(day, lo, seg[1], minutes, minutes, minutes)
            if slot is not None:
                return slot
    return None


def commitment_conflicts(
    busy: Sequence[Interval], start: datetime, end: datetime
) -> list[Interval]:
    """Commitments overlapping [start, end) (unbuffered; touching is not a conflict)."""
    span = (aware(start), aware(end))
    return [iv for iv in busy if overlaps(span, (aware(iv.start), aware(iv.end)))]

"""PlanningService: generate, read and adjust the user's daily/weekly plans.

The engine (``app.planning.engine``) is pure; this service collects its inputs, locks the
plan headers, writes the difference and keeps ``schedules`` in step:

* ``generate`` upserts the horizon's ``schedules`` rows (``ON CONFLICT DO NOTHING``), then
  locks them ``FOR UPDATE`` ordered by date (PostgreSQL; SQLite runs one writer at a time),
  so concurrent generations of the same days are serialized. Blocks are replaced inside the
  same transaction and ``revision`` grows by one per changing run.
* Nothing is written when the inputs hash is unchanged (unless ``force_reshuffle``).
* Past days are never regenerated; blocks that already started are kept.
* Commitments are never touched: only ``plan_blocks``, ``schedules`` and ``tasks``'
  planning counters (``last_planned_at``, ``reschedule_count``) are written.

Methods flush but commit only when ``commit=True`` (jobs and the API); tool handlers run
inside the turn transaction.
"""

from __future__ import annotations

import time as time_module
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.activity import ActivityLogger
from app.core.config import Settings
from app.core.errors import AppError, NotFoundError
from app.domain.contracts import (
    DayLoad,
    Interval,
    PlanOutcome,
    PlanResult,
    PlanTrigger,
    PlanWarning,
    PriorityHint,
    TaskCandidate,
    Unscheduled,
)
from app.integrations.context.deadlines import safe_zone, user_timezone
from app.models import (
    ActivityType,
    AgentActivityStatus,
    PlanBlockKind,
    PlanBlockSource,
    PlanBlockStatus,
    Schedule,
    ScheduleStatus,
    Task,
)
from app.models.enums import PENDING_TASK_STATUSES, SCHEDULABLE_TASK_STATUSES
from app.models.planning import PlanBlock
from app.planning.dirty import lock_user_plans, mark_plans_dirty
from app.planning.engine import (
    START_LEAD,
    aware,
    build_plan,
    commitment_conflicts,
    day_bounds,
    find_slot,
    local_date,
    minutes_between,
    overlaps,
)
from app.planning.explain import (
    MOVED_OFTEN_THRESHOLD,
    explain_codes,
    explanation_text,
)
from app.planning.inputs import CollectedInputs, busy_intervals, collect
from app.planning.preferences import load_prefs
from app.tasks.service import TaskService

MAX_DAYS = 14
# Generation triggers that run in background jobs: their lock waits are bounded.
JOB_TRIGGERS: frozenset[str] = frozenset({"dirty", "morning"})
JOB_LOCK_TIMEOUT_SECONDS = 5.0
DIRTY_DEBOUNCE = timedelta(minutes=5)
MAX_TITLE = 120
HISTORY = (PlanBlockStatus.MOVED, PlanBlockStatus.CANCELLED)
OPEN = (PlanBlockStatus.PROPOSED, PlanBlockStatus.CONFIRMED, PlanBlockStatus.IN_PROGRESS)
MOVABLE = (PlanBlockStatus.PROPOSED, PlanBlockStatus.CONFIRMED)
SETTABLE_STATUSES = frozenset(
    {
        PlanBlockStatus.PROPOSED,
        PlanBlockStatus.CONFIRMED,
        PlanBlockStatus.IN_PROGRESS,
        PlanBlockStatus.DONE,
        PlanBlockStatus.PARTIAL,
        PlanBlockStatus.SKIPPED,
    }
)
# Unfinished blocks carried over: open ones become ``moved``; skipped ones too (no work was
# recorded); partial ones keep their status (their actual minutes are history) but their
# task is carried.
CARRY_BLOCK_STATUSES = (*OPEN, PlanBlockStatus.PARTIAL, PlanBlockStatus.SKIPPED)
CARRY_MOVED_STATUSES = (*OPEN, PlanBlockStatus.SKIPPED)
NON_AGENT_TRIGGERS = frozenset({"dirty", "morning", "checkin"})

MoveTarget = Literal["next_free", "tomorrow", "exact"]
CarryTarget = Literal["tomorrow", "next_free"]
CarryScope = Literal["all", "listed"]


# --- errors ------------------------------------------------------------------------------------


class PlanningError(AppError):
    status_code = 422
    code = "planning_error"


class BlockNotFoundError(NotFoundError):
    pass


class BlockConflictError(AppError):
    """The requested time overlaps a commitment or another block (``details`` lists them)."""

    status_code = 422
    code = "block_conflict"


class InvalidBlockOperationError(AppError):
    status_code = 409
    code = "invalid_block_operation"


# --- views -------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DailyPlanView:
    """One local day: the stored plan header (None when never generated), its active blocks
    with task titles, the commitments it works around, and the stored warnings."""

    date: date
    timezone: str
    plan: Schedule | None
    blocks: tuple[PlanBlock, ...]
    titles: Mapping[uuid.UUID, str]
    commitments: tuple[Interval, ...]
    warnings: tuple[Mapping[str, Any], ...]
    unscheduled: tuple[Mapping[str, Any], ...]


@dataclass(frozen=True, slots=True)
class CarryOverResult:
    from_date: date
    carried_block_ids: tuple[uuid.UUID, ...]
    task_ids: tuple[uuid.UUID, ...]
    plan: PlanOutcome | None


# --- serialization helpers ---------------------------------------------------------------------


def warning_json(w: PlanWarning) -> dict[str, Any]:
    return {
        "code": w.code,
        "date": w.date.isoformat() if w.date else None,
        "task_id": str(w.task_id) if w.task_id else None,
        "detail": dict(w.detail),
    }


def unscheduled_json(u: Unscheduled) -> dict[str, Any]:
    return {"task_id": str(u.task_id), "minutes": u.minutes, "reason": u.reason}


def _local_label(value: datetime, zone: Any) -> str:
    return aware(value).astimezone(zone).strftime("%a %d %b %H:%M")


class PlanningService:
    """Plans for one user. ``now`` is a clock (or a fixed datetime); ``monotonic`` measures
    job budgets."""

    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        user_id: uuid.UUID,
        *,
        now: Callable[[], datetime] | datetime | None = None,
        monotonic: Callable[[], float] | None = None,
        lock_timeout_seconds: float | None = None,
    ) -> None:
        """``lock_timeout_seconds``: bound lock waits (background jobs; PostgreSQL)."""
        self.session = session
        self._lock_timeout = lock_timeout_seconds
        self.settings = settings
        self.user_id = user_id
        if isinstance(now, datetime):
            fixed = aware(now)
            self._clock: Callable[[], datetime] = lambda: fixed
        else:
            self._clock = now or (lambda: datetime.now(UTC))
        self._monotonic = monotonic or time_module.monotonic
        self._tz: tuple[str, Any] | None = None

    # --- context ---------------------------------------------------------------------------

    def now(self) -> datetime:
        return aware(self._clock())

    async def zone(self) -> tuple[str, Any]:
        if self._tz is None:
            name = await user_timezone(self.session, self.settings, self.user_id)
            zone = safe_zone(name, self.settings.default_timezone)
            self._tz = (str(zone.key), zone)
        return self._tz

    async def today(self) -> date:
        _, zone = await self.zone()
        return local_date(self.now(), zone)

    def _is_pg(self) -> bool:
        return self.session.get_bind().dialect.name == "postgresql"

    # --- plan headers --------------------------------------------------------------------------

    async def _lock_user(self) -> None:
        """The per-user plan lock (see ``app.planning.dirty``): taken before any plan row
        lock so turns and jobs serialize instead of deadlocking."""
        await lock_user_plans(self.session, self.user_id, lock_timeout_seconds=self._lock_timeout)

    async def _lock_plans(self, dates: Sequence[date], tz_name: str) -> list[Schedule]:
        """Create missing headers, then lock all of them in date order (PG)."""
        await self._lock_user()
        insert = pg_insert if self._is_pg() else sqlite_insert
        await self.session.execute(
            insert(Schedule)
            .values(
                [
                    {
                        "id": uuid.uuid4(),
                        "user_id": self.user_id,
                        "plan_date": d,
                        "timezone": tz_name,
                        "blocks": [],
                        "meta": {},
                    }
                    for d in dates
                ]
            )
            .on_conflict_do_nothing(index_elements=["user_id", "plan_date"])
        )
        rows = await self.session.scalars(
            select(Schedule)
            .where(Schedule.user_id == self.user_id, Schedule.plan_date.in_(list(dates)))
            .order_by(Schedule.plan_date)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return list(rows)

    async def _plan_for(self, day: date, *, lock: bool = False) -> Schedule | None:
        stmt = select(Schedule).where(Schedule.user_id == self.user_id, Schedule.plan_date == day)
        if lock:
            await self._lock_user()
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return await self.session.scalar(stmt)

    async def _stored_hints(self, plan: Schedule) -> tuple[PriorityHint, ...]:
        hints: list[PriorityHint] = []
        raw = (plan.meta or {}).get("hints")
        if not isinstance(raw, list):
            return ()
        for item in raw[:10]:
            try:
                boost = int(item["boost"])
                if boost not in (-1, 0, 1):
                    continue
                hints.append(
                    PriorityHint(
                        task_id=uuid.UUID(str(item["task_id"])),
                        boost=-1 if boost < 0 else (1 if boost > 0 else 0),
                        reason=str(item.get("reason", ""))[:120],
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
        return tuple(hints)

    # --- generate -------------------------------------------------------------------------------

    async def generate(
        self,
        start: date | None = None,
        days: int = 1,
        *,
        force_reshuffle: bool = False,
        hints: Sequence[PriorityHint] | None = None,
        trigger: PlanTrigger = "manual",
        commit: bool = False,
    ) -> PlanOutcome:
        """(Re)generate ``days`` local days from ``start`` (default today; never the past).
        ``hints=None`` reuses the hints stored with the plan; ``()`` clears them."""
        if trigger in JOB_TRIGGERS and self._lock_timeout is None:
            self._lock_timeout = JOB_LOCK_TIMEOUT_SECONDS
        now = self.now()
        tz_name, zone = await self.zone()
        today = local_date(now, zone)
        first = max(start or today, today)
        count = max(1, min(MAX_DAYS, days))
        dates = [first + timedelta(days=i) for i in range(count)]
        plans = await self._lock_plans(dates, tz_name)
        if hints is None:
            hints = await self._stored_hints(plans[0])
        collected = await collect(
            self.session,
            self.settings,
            self.user_id,
            first,
            count,
            now,
            hints=hints,
            force_reshuffle=force_reshuffle,
        )
        result = build_plan(collected.inputs)
        if collected.warnings:
            result = replace(result, warnings=tuple(collected.warnings) + result.warnings)
        unchanged = not force_reshuffle and all(
            p.inputs_hash == result.inputs_hash
            and not p.needs_regeneration
            and p.generated_at is not None
            for p in plans
        )
        if unchanged:
            if commit:
                await self.session.commit()
            return PlanOutcome(
                plan_ids=tuple(p.id for p in plans),
                result=result,
                changed=False,
                moved_block_ids=(),
            )
        moved, changed = await self._apply(plans, collected, result, now, trigger, tz_name, zone)
        if changed and trigger in NON_AGENT_TRIGGERS:
            await ActivityLogger(self.session, self.user_id).record(
                activity_type=ActivityType.PLAN_GENERATION,
                action="plan_generation",
                status=AgentActivityStatus.SUCCEEDED,
                summary=f"Plan regenerated ({trigger}) for {count} day(s)",
                output={
                    "trigger": trigger,
                    "days": count,
                    "blocks": sum(1 for b in result.blocks if b.kind == PlanBlockKind.TASK),
                    "moved": len(moved),
                    "unscheduled": len(result.unscheduled),
                },
                started_at=now,
                completed_at=now,
            )
        if commit:
            await self.session.commit()
        return PlanOutcome(
            plan_ids=tuple(p.id for p in plans),
            result=result,
            changed=changed,
            moved_block_ids=tuple(moved),
        )

    def _explain_params(
        self, task: TaskCandidate | None, zone: Any, prefs_cap: int, move_count: int = 0
    ) -> dict[str, object]:
        params: dict[str, object] = {"max_task_minutes_per_day": prefs_cap}
        if task is None:
            return params
        params["priority"] = task.priority.value
        if task.due_at is not None:
            params["due_local"] = _local_label(task.due_at, zone)
        if task.exam_at is not None:
            params["exam_local"] = _local_label(task.exam_at, zone)
        if task.estimate_assumed:
            params["assumed_minutes"] = task.remaining_minutes
        params["move_count"] = max(move_count, task.reschedule_count)
        return params

    async def _apply(
        self,
        plans: list[Schedule],
        collected: CollectedInputs,
        result: PlanResult,
        now: datetime,
        trigger: PlanTrigger,
        tz_name: str,
        zone: Any,
    ) -> tuple[list[uuid.UUID], bool]:
        inputs = collected.inputs
        plan_by_date = {p.plan_date: p for p in plans}
        candidates = {t.id: t for t in inputs.tasks}
        pending = {t.id for t in inputs.tasks if t.status in SCHEDULABLE_TASK_STATUSES}
        rows = list(
            await self.session.scalars(
                select(PlanBlock).where(PlanBlock.plan_id.in_([p.id for p in plans]))
            )
        )
        kept_ids = {b.kept_block_id for b in result.blocks if b.kept_block_id is not None}
        changed = False
        moved: list[uuid.UUID] = []
        dropped_by_task: dict[uuid.UUID, list[PlanBlock]] = {}
        reusable: dict[tuple[Any, ...], PlanBlock] = {}
        for row in rows:
            if row.id in kept_ids:
                continue
            if row.status not in HISTORY:
                if row.kind == PlanBlockKind.BREAK:
                    await self.session.delete(row)
                    changed = True
                    continue
                if row.task_id in pending:
                    row.status = PlanBlockStatus.MOVED
                    moved.append(row.id)
                    dropped_by_task.setdefault(row.task_id, []).append(row)
                else:
                    row.status = PlanBlockStatus.CANCELLED
                changed = True
            if row.kind == PlanBlockKind.TASK:
                reusable[(row.plan_id, row.task_id, aware(row.starts_at))] = row
        await self.session.flush()

        planned_tasks: set[uuid.UUID] = set()
        for block in result.blocks:
            if block.kept_block_id is not None:
                continue
            plan = plan_by_date.get(local_date(block.starts_at, zone))
            if plan is None:  # pragma: no cover - the engine only plans the locked days
                continue
            changed = True
            task = candidates.get(block.task_id) if block.task_id else None
            previous = dropped_by_task.get(block.task_id, []) if block.task_id else []
            move_count = max((r.move_count for r in previous), default=0)
            if block.moved_from is not None:
                move_count += 1
            codes = list(block.reason_codes)
            if task is not None and max(move_count, task.reschedule_count) >= MOVED_OFTEN_THRESHOLD:
                if "moved_often" not in codes:
                    codes.append("moved_often")
            params = self._explain_params(
                task, zone, inputs.prefs.max_task_minutes_per_day, move_count
            )
            explanation = explanation_text(codes, params)
            reuse = (
                reusable.pop((plan.id, block.task_id, block.starts_at), None)
                if block.kind == PlanBlockKind.TASK
                else None
            )
            if reuse is not None:
                if reuse.id in moved:
                    moved.remove(reuse.id)
                reuse.status = PlanBlockStatus.PROPOSED
                reuse.source = PlanBlockSource.ENGINE
                reuse.pinned = False
                reuse.ends_at = block.ends_at
                reuse.planned_minutes = block.minutes
                reuse.reason_codes = codes
                reuse.explanation = explanation
                if block.moved_from is not None:
                    reuse.moved_from_starts_at = block.moved_from
                    reuse.move_count = move_count
            else:
                self.session.add(
                    PlanBlock(
                        user_id=self.user_id,
                        plan_id=plan.id,
                        task_id=block.task_id,
                        kind=block.kind,
                        status=PlanBlockStatus.PROPOSED,
                        source=PlanBlockSource.ENGINE,
                        starts_at=block.starts_at,
                        ends_at=block.ends_at,
                        planned_minutes=block.minutes,
                        position=0,
                        pinned=False,
                        reason_codes=codes,
                        explanation=explanation,
                        moved_from_starts_at=block.moved_from,
                        move_count=move_count if block.moved_from is not None else 0,
                    )
                )
            if block.task_id is not None:
                planned_tasks.add(block.task_id)
        await self.session.flush()

        loads = {load.date: load for load in result.loads}
        warnings_by_day: dict[date | None, list[dict[str, Any]]] = {}
        for w in result.warnings:
            warnings_by_day.setdefault(w.date, []).append(warning_json(w))
        first_day = plans[0].plan_date
        hints_json = [
            {"task_id": str(h.task_id), "boost": h.boost, "reason": h.reason} for h in inputs.hints
        ]
        for plan in plans:
            load = loads.get(plan.plan_date)
            meta: dict[str, Any] = {
                "trigger": trigger,
                "warnings": warnings_by_day.get(plan.plan_date, []),
                "hints": hints_json,
            }
            if plan.plan_date == first_day:
                meta["warnings"] = warnings_by_day.get(None, []) + meta["warnings"]
                meta["unscheduled"] = [unscheduled_json(u) for u in result.unscheduled]
                meta["requires_confirmation"] = [
                    warning_json(w) for w in result.requires_confirmation
                ]
            plan_changed = await self._refresh_snapshot(plan, collected.titles, zone)
            if changed or plan_changed:
                plan.revision = (plan.revision or 0) + 1
            plan.timezone = tz_name
            plan.generated_at = now
            plan.inputs_hash = result.inputs_hash
            plan.needs_regeneration = False
            plan.dirty_since = None
            if load is not None:
                plan.capacity_minutes = load.capacity_minutes
                plan.planned_minutes = load.planned_minutes
                plan.overload_minutes = load.overload_minutes
            plan.meta = meta
        if planned_tasks:
            await self.session.execute(
                update(Task)
                .where(Task.user_id == self.user_id, Task.id.in_(list(planned_tasks)))
                .values(last_planned_at=now)
                .execution_options(synchronize_session=False)
            )
        await self.session.flush()
        return moved, changed

    async def _refresh_snapshot(
        self, plan: Schedule, titles: Mapping[uuid.UUID, str] | None, zone: Any
    ) -> bool:
        """Renumber the plan's active blocks and rewrite the legacy ``blocks`` snapshot
        ``[{start, end, title}]``. Returns True when anything changed."""
        rows = list(
            await self.session.scalars(
                select(PlanBlock)
                .where(PlanBlock.plan_id == plan.id, PlanBlock.status.not_in(HISTORY))
                .order_by(PlanBlock.starts_at, PlanBlock.kind, PlanBlock.id)
            )
        )
        names = dict(titles or {})
        missing = {r.task_id for r in rows if r.task_id is not None and r.task_id not in names}
        if missing:
            found = await self.session.execute(
                select(Task.id, Task.title).where(Task.id.in_(list(missing)))
            )
            names.update({tid: title for tid, title in found.all()})
        changed = False
        snapshot: list[dict[str, Any]] = []
        for position, row in enumerate(rows):
            if row.position != position:
                row.position = position
                changed = True
            title = (
                "Break"
                if row.kind == PlanBlockKind.BREAK or row.task_id is None
                else names.get(row.task_id, "Task")
            )
            snapshot.append(
                {
                    "start": aware(row.starts_at).astimezone(zone).strftime("%H:%M"),
                    "end": aware(row.ends_at).astimezone(zone).strftime("%H:%M"),
                    "title": (title or "Task")[:MAX_TITLE],
                }
            )
        if plan.blocks != snapshot:
            plan.blocks = snapshot
            changed = True
        return changed

    # --- reads -----------------------------------------------------------------------------

    async def get_day(self, day: date) -> DailyPlanView:
        tz_name, zone = await self.zone()
        plan = await self._plan_for(day)
        blocks: list[PlanBlock] = []
        if plan is not None:
            blocks = list(
                await self.session.scalars(
                    select(PlanBlock)
                    .where(PlanBlock.plan_id == plan.id, PlanBlock.status.not_in(HISTORY))
                    .order_by(PlanBlock.starts_at, PlanBlock.kind, PlanBlock.id)
                )
            )
        task_ids = {b.task_id for b in blocks if b.task_id is not None}
        meta = (plan.meta or {}) if plan is not None else {}
        unscheduled = [u for u in meta.get("unscheduled", []) if isinstance(u, dict)]
        for u in unscheduled:
            try:
                task_ids.add(uuid.UUID(str(u.get("task_id"))))
            except ValueError:
                continue
        titles: dict[uuid.UUID, str] = {}
        if task_ids:
            rows = await self.session.execute(
                select(Task.id, Task.title).where(
                    Task.user_id == self.user_id, Task.id.in_(list(task_ids))
                )
            )
            titles = {tid: title for tid, title in rows.all()}
        start, end = day_bounds(day, zone)
        commitments = await busy_intervals(self.session, self.settings, self.user_id, start, end)
        return DailyPlanView(
            date=day,
            timezone=tz_name,
            plan=plan,
            blocks=tuple(blocks),
            titles=titles,
            commitments=tuple(commitments),
            warnings=tuple(w for w in meta.get("warnings", []) if isinstance(w, dict)),
            unscheduled=tuple(unscheduled),
        )

    async def get_range(self, start: date, days: int) -> list[DailyPlanView]:
        count = max(1, min(MAX_DAYS, days))
        return [await self.get_day(start + timedelta(days=i)) for i in range(count)]

    async def workload(self, start: date, days: int) -> list[DayLoad]:
        """Per-day load computed by the engine over the current inputs (no writes)."""
        count = max(1, min(MAX_DAYS, days))
        collected = await collect(
            self.session, self.settings, self.user_id, start, count, self.now()
        )
        return list(build_plan(collected.inputs).loads)

    # --- block operations ----------------------------------------------------------------------

    async def _block(self, block_id: uuid.UUID, *, lock: bool = False) -> PlanBlock:
        stmt = select(PlanBlock).where(PlanBlock.id == block_id, PlanBlock.user_id == self.user_id)
        if lock:
            await self._lock_user()
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        row = await self.session.scalar(stmt)
        if row is None:
            raise BlockNotFoundError("Plan block not found.")
        return row

    async def get_block(self, block_id: uuid.UUID) -> PlanBlock:
        """The user's block (``BlockNotFoundError`` otherwise)."""
        return await self._block(block_id)

    async def _ensure_plan(self, day: date) -> Schedule:
        tz_name, _ = await self.zone()
        plans = await self._lock_plans([day], tz_name)
        return plans[0]

    async def _conflicts(
        self, start: datetime, end: datetime, *, exclude_block: uuid.UUID
    ) -> list[dict[str, Any]]:
        busy = await busy_intervals(self.session, self.settings, self.user_id, start, end)
        found: list[dict[str, Any]] = [
            {
                "kind": iv.kind,
                "ref_id": str(iv.ref_id) if iv.ref_id else None,
                "starts_at": iv.start.isoformat(),
                "ends_at": iv.end.isoformat(),
            }
            for iv in commitment_conflicts(busy, start, end)
        ]
        others = await self.session.scalars(
            select(PlanBlock).where(
                PlanBlock.user_id == self.user_id,
                PlanBlock.id != exclude_block,
                PlanBlock.status.not_in((*HISTORY, PlanBlockStatus.SKIPPED)),
                PlanBlock.starts_at < end,
                PlanBlock.ends_at > start,
            )
        )
        for other in others:
            if overlaps((aware(other.starts_at), aware(other.ends_at)), (start, end)):
                found.append(
                    {
                        "kind": "plan_block",
                        "ref_id": str(other.id),
                        "starts_at": aware(other.starts_at).isoformat(),
                        "ends_at": aware(other.ends_at).isoformat(),
                    }
                )
        return found

    async def _place(
        self,
        row: PlanBlock,
        start: datetime,
        end: datetime,
        *,
        pinned: bool | None,
        source: PlanBlockSource | None,
    ) -> PlanBlock:
        """Move ``row`` to [start, end), re-homing it to that day's plan."""
        _, zone = await self.zone()
        now = self.now()
        old_plan_id = row.plan_id
        old_start = aware(row.starts_at)
        plan = await self._ensure_plan(local_date(start, zone))
        clash = await self.session.scalar(
            select(PlanBlock).where(
                PlanBlock.plan_id == plan.id,
                PlanBlock.kind == row.kind,
                PlanBlock.task_id == row.task_id,
                PlanBlock.starts_at == start,
                PlanBlock.id != row.id,
            )
        )
        if clash is not None:
            if clash.status not in HISTORY:
                raise BlockConflictError("Another block of this task already starts then.")
            await self.session.delete(clash)
            await self.session.flush()
        row.plan_id = plan.id
        row.starts_at = start
        row.ends_at = end
        row.planned_minutes = minutes_between(start, end)
        row.moved_from_starts_at = old_start
        row.move_count = (row.move_count or 0) + 1
        if pinned is not None:
            row.pinned = pinned
        if source is not None:
            row.source = source
        if old_start < now and row.task_id is not None:
            # The block's time passed without completion: a non-completion move.
            await self.session.execute(
                update(Task)
                .where(Task.id == row.task_id, Task.user_id == self.user_id)
                .values(reschedule_count=Task.reschedule_count + 1)
                .execution_options(synchronize_session="fetch")
            )
        await self.session.flush()
        for plan_id in {old_plan_id, plan.id}:
            header = await self.session.get(Schedule, plan_id)
            if header is not None:
                await self._refresh_snapshot(header, None, zone)
        await self.session.flush()
        return row

    async def move_block(
        self, block_id: uuid.UUID, *, to: MoveTarget, starts_at: datetime | None = None
    ) -> PlanBlock:
        """Move a planned task block: to an exact time (which pins it), to the next free
        slot, or to the first free slot tomorrow. Commitments and other blocks are never
        overlapped; ``BlockConflictError`` lists what is in the way."""
        row = await self._block(block_id, lock=True)
        if row.kind != PlanBlockKind.TASK or row.status not in MOVABLE:
            raise InvalidBlockOperationError(
                f"Only proposed or confirmed task blocks can be moved (this one is {row.status})."
            )
        now = self.now()
        _, zone = await self.zone()
        duration = timedelta(minutes=minutes_between(aware(row.starts_at), aware(row.ends_at)))
        if to == "exact":
            if starts_at is None:
                raise PlanningError("An exact move needs the new start time.")
            start = aware(starts_at).replace(second=0, microsecond=0)
            end = start + duration
            if start < now:
                raise PlanningError("A block cannot be moved into the past.")
            conflicts = await self._conflicts(start, end, exclude_block=row.id)
            if conflicts:
                raise BlockConflictError(
                    "That time overlaps a commitment or another block.", details=conflicts
                )
            return await self._place(row, start, end, pinned=True, source=PlanBlockSource.USER)
        today = local_date(now, zone)
        block_day = local_date(aware(row.starts_at), zone)
        prefs = await load_prefs(self.session, self.settings, self.user_id)
        if to == "tomorrow":
            first = max(today, block_day) + timedelta(days=1)
            days = 1
            after = day_bounds(first, zone)[0]
        else:
            first = today
            days = max(1, prefs.planning_horizon_days)
            after = max(now + START_LEAD, aware(row.starts_at) + timedelta(minutes=5))
        collected = await collect(self.session, self.settings, self.user_id, first, days, now)
        inputs = replace(
            collected.inputs,
            existing_blocks=tuple(
                b for b in collected.inputs.existing_blocks if b.status != PlanBlockStatus.SKIPPED
            ),
        )
        slot = find_slot(
            inputs,
            minutes=int(duration.total_seconds() // 60),
            after=after,
            exclude_block_ids=frozenset({row.id}),
        )
        if slot is None:
            raise BlockConflictError(
                "No free slot of that length was found "
                + ("tomorrow." if to == "tomorrow" else "in the planning horizon.")
            )
        return await self._place(row, slot[0], slot[1], pinned=None, source=None)

    async def set_block_status(
        self,
        block_id: uuid.UUID,
        status: PlanBlockStatus,
        *,
        actual_minutes: int | None = None,
    ) -> PlanBlock:
        """Record what happened to a block (done, partial, skipped, ...). The task itself is
        updated by the check-in/task services; plans after it are marked for regeneration."""
        if status not in SETTABLE_STATUSES:
            raise PlanningError(f"A block cannot be set to {status} directly.")
        row = await self._block(block_id, lock=True)
        if row.status in HISTORY:
            raise InvalidBlockOperationError("This block is no longer part of the plan.")
        now = self.now()
        row.status = status
        if status in (PlanBlockStatus.DONE, PlanBlockStatus.PARTIAL):
            row.completed_at = now
            row.actual_minutes = (
                actual_minutes if actual_minutes is not None else row.planned_minutes
            )
        elif actual_minutes is not None:
            row.actual_minutes = actual_minutes
        _, zone = await self.zone()
        await mark_plans_dirty(
            self.session,
            self.user_id,
            from_day=local_date(aware(row.starts_at), zone),
            now=now,
        )
        await self.session.flush()
        return row

    async def pin_block(self, block_id: uuid.UUID, pinned: bool) -> PlanBlock:
        row = await self._block(block_id, lock=True)
        if row.status in HISTORY:
            raise InvalidBlockOperationError("This block is no longer part of the plan.")
        row.pinned = pinned
        await self.session.flush()
        return row

    async def confirm_day(self, day: date) -> int:
        """Confirm the day's proposed blocks; the plan becomes active. Returns the count."""
        plan = await self._plan_for(day, lock=True)
        if plan is None:
            return 0
        rows = list(
            await self.session.scalars(
                select(PlanBlock).where(
                    PlanBlock.plan_id == plan.id, PlanBlock.status == PlanBlockStatus.PROPOSED
                )
            )
        )
        for row in rows:
            row.status = PlanBlockStatus.CONFIRMED
        plan.status = ScheduleStatus.ACTIVE
        await self.session.flush()
        return len(rows)

    async def set_capacity(self, day: date, minutes: int | None) -> Schedule:
        """ "I only have N minutes that day" (None clears it). The plan is marked dirty."""
        if minutes is not None and not 0 <= minutes <= 720:
            raise PlanningError("Capacity must be between 0 and 720 minutes.")
        if day < await self.today():
            raise PlanningError("Past days cannot be changed.")
        plan = await self._ensure_plan(day)
        plan.capacity_override_minutes = minutes
        plan.needs_regeneration = True
        plan.dirty_since = plan.dirty_since or self.now()
        await self.session.flush()
        return plan

    async def carry_over_unfinished(
        self,
        from_day: date | None = None,
        to: CarryTarget = "tomorrow",
        *,
        task_ids: Collection[uuid.UUID] | None = None,
        scope: CarryScope | None = None,
        regenerate: bool = True,
    ) -> CarryOverResult:
        """Carry the unfinished work of ``from_day`` (default today) forward. The single
        carry-over implementation (API, agent tool and evening check-in).

        ``scope="all"`` (the default without ``task_ids``) carries every unfinished task
        block of the day (open, partial or skipped) whose task is still pending (todo, in
        progress or blocked), plus pending tasks due that day; ``scope="listed"`` (the
        default with ``task_ids``) only the listed pending tasks, with or without a block.
        Open and skipped blocks become ``moved``; partial ones keep their recorded work.
        Each carried task's ``reschedule_count`` grows by one and, for ``to="tomorrow"``,
        its ``not_before`` is raised to tomorrow's local midnight (through TaskService).
        Due dates are never changed. Plans from the day on are marked dirty and, unless
        ``regenerate=False``, re-planned from tomorrow (or now, for ``next_free``). Never
        commits."""
        resolved: CarryScope = scope or ("listed" if task_ids is not None else "all")
        if resolved == "listed" and task_ids is None:
            raise PlanningError("A listed carry-over needs the task ids.")
        wanted = set(task_ids) if resolved == "listed" and task_ids is not None else None
        _, zone = await self.zone()
        now = self.now()
        today = local_date(now, zone)
        day = from_day or today
        carried: list[uuid.UUID] = []
        tasks: dict[uuid.UUID, Task] = {}
        plan = await self._plan_for(day, lock=True)
        if plan is not None:
            rows = await self.session.execute(
                select(PlanBlock, Task)
                .join(Task, Task.id == PlanBlock.task_id)
                .where(
                    PlanBlock.plan_id == plan.id,
                    PlanBlock.user_id == self.user_id,
                    PlanBlock.kind == PlanBlockKind.TASK,
                    PlanBlock.status.in_(CARRY_BLOCK_STATUSES),
                    Task.user_id == self.user_id,
                    Task.status.in_(PENDING_TASK_STATUSES),
                )
                .order_by(PlanBlock.starts_at, PlanBlock.position, PlanBlock.id)
                .execution_options(populate_existing=True)
            )
            for row, task in rows.all():
                if wanted is not None and task.id not in wanted:
                    continue
                tasks.setdefault(task.id, task)
                if row.status in CARRY_MOVED_STATUSES:
                    row.status = PlanBlockStatus.MOVED
                    row.move_count = (row.move_count or 0) + 1
                    carried.append(row.id)
        extra = select(Task).where(
            Task.user_id == self.user_id,
            Task.status.in_(PENDING_TASK_STATUSES),
            Task.is_template.is_(False),
        )
        if wanted is not None:
            extra = extra.where(Task.id.in_(wanted))
        else:
            start, end = day_bounds(day, zone)
            extra = extra.where(Task.due_at >= start, Task.due_at < end)
        for task in await self.session.scalars(
            extra.order_by(Task.due_at, Task.created_at, Task.id)
        ):
            tasks.setdefault(task.id, task)
        if not tasks:
            return CarryOverResult(from_date=day, carried_block_ids=(), task_ids=(), plan=None)
        floor = day_bounds(max(day, today) + timedelta(days=1), zone)[0]
        task_service = TaskService(self.session, self.settings, self.user_id, now=self._clock)
        for task_id, task in tasks.items():
            if to == "tomorrow" and (task.not_before is None or aware(task.not_before) < floor):
                task = await task_service.update(task_id, not_before=floor)
            task.reschedule_count = (task.reschedule_count or 0) + 1
        await self.session.flush()
        if plan is not None:
            await self._refresh_snapshot(plan, None, zone)
        await mark_plans_dirty(self.session, self.user_id, from_day=min(day, today), now=now)
        await self.session.flush()
        outcome: PlanOutcome | None = None
        if regenerate:
            start_day = max(day + timedelta(days=1), today) if to == "tomorrow" else max(day, today)
            prefs = await load_prefs(self.session, self.settings, self.user_id)
            outcome = await self.generate(
                start_day, max(1, prefs.planning_horizon_days), trigger="checkin"
            )
        return CarryOverResult(
            from_date=day,
            carried_block_ids=tuple(carried),
            task_ids=tuple(tasks),
            plan=outcome,
        )

    async def explain_block(self, block_id: uuid.UUID) -> list[tuple[str, str]]:
        """Deterministic reasons for a block, rendered by ``app.planning.explain``."""
        row = await self._block(block_id)
        _, zone = await self.zone()
        codes = list(row.reason_codes or [])
        if row.pinned and "user_pinned" not in codes:
            codes.insert(0, "user_pinned")
        if row.status == PlanBlockStatus.CONFIRMED and "user_confirmed" not in codes:
            codes.insert(0, "user_confirmed")
        params: dict[str, object] = {}
        if row.task_id is not None:
            task = await self.session.scalar(
                select(Task).where(Task.id == row.task_id, Task.user_id == self.user_id)
            )
            if task is not None:
                prefs = await load_prefs(self.session, self.settings, self.user_id)
                params["priority"] = task.priority.value
                params["max_task_minutes_per_day"] = prefs.max_task_minutes_per_day
                if task.due_at is not None:
                    params["due_local"] = _local_label(task.due_at, zone)
                moves = max(row.move_count or 0, task.reschedule_count or 0)
                params["move_count"] = moves
                if moves >= MOVED_OFTEN_THRESHOLD and "moved_often" not in codes:
                    codes.append("moved_often")
                if task.schedule_item_id is not None:
                    from app.models import ScheduleItem

                    exam_at = await self.session.scalar(
                        select(ScheduleItem.starts_at).where(
                            ScheduleItem.id == task.schedule_item_id,
                            ScheduleItem.user_id == self.user_id,
                        )
                    )
                    if exam_at is not None:
                        params["exam_local"] = _local_label(exam_at, zone)
        if not codes:
            codes = ["earliest_free_slot"]
        return explain_codes(codes, params)

    # --- dirty plans ---------------------------------------------------------------------------

    async def regenerate_dirty(self, *, deadline: float) -> int:
        """Regenerate plans marked dirty at least 5 minutes ago (debounce), in one engine
        run over their span. Past dirty plans are only cleared. Returns plans regenerated.
        A background-job path: lock waits are bounded."""
        if self._lock_timeout is None:
            self._lock_timeout = JOB_LOCK_TIMEOUT_SECONDS
        await self._lock_user()
        now = self.now()
        today = await self.today()
        rows = list(
            await self.session.scalars(
                select(Schedule)
                .where(Schedule.user_id == self.user_id, Schedule.needs_regeneration.is_(True))
                .execution_options(populate_existing=True)
            )
        )
        stale = [r for r in rows if r.plan_date < today]
        for row in stale:
            row.needs_regeneration = False
            row.dirty_since = None
        due = [
            r
            for r in rows
            if r.plan_date >= today
            and (r.dirty_since is None or aware(r.dirty_since) <= now - DIRTY_DEBOUNCE)
        ]
        if stale:
            await self.session.flush()
        if not due or self._monotonic() >= deadline:
            return 0
        first = min(r.plan_date for r in due)
        last = max(r.plan_date for r in due)
        span = min(MAX_DAYS, (last - first).days + 1)
        await self.generate(first, span, trigger="dirty")
        return len(due)

    async def has_plan(self, day: date) -> bool:
        plan = await self._plan_for(day)
        return plan is not None and plan.generated_at is not None


def outcome_summary(outcome: PlanOutcome) -> dict[str, Any]:
    """Counts and codes of a generation (safe to log)."""
    result = outcome.result
    return {
        "changed": outcome.changed,
        "blocks": sum(1 for b in result.blocks if b.kind == PlanBlockKind.TASK),
        "moved": len(outcome.moved_block_ids),
        "unscheduled": len(result.unscheduled),
        "warnings": sorted({w.code for w in result.warnings}),
    }


__all__ = [
    "BlockConflictError",
    "BlockNotFoundError",
    "CarryOverResult",
    "DailyPlanView",
    "InvalidBlockOperationError",
    "PlanningError",
    "PlanningService",
    "outcome_summary",
]

"""The evening check-in (PLAN6 F.2) and recording what happened (F.3).

``build_checkin`` lists today's open task blocks (proposed, confirmed, in progress,
partial) plus pending tasks due today that have no block, at most 8, numbered.

``record_checkin`` applies outcomes reported by the user, by button or in natural language
(through the ``record_checkin`` tool):

* references ("1", "the first two") are resolved server-side against the latest check-in of
  the day, else the day's morning briefing (their ``payload.refs``), else explicit ids;
* ``done`` completes the task (and today's blocks); ``partial`` records progress and marks
  the block partial; ``not_done`` marks the block skipped and leaves the task pending;
* ``carry_over`` (tomorrow | next_free) moves the remaining work: open blocks become
  ``moved``, ``reschedule_count`` increases and, for "tomorrow", ``not_before`` is set to
  tomorrow's start. Due dates (and ``original_due_at``) are never changed;
* the plan is marked dirty and regenerated when planning is available.

Task updates go through WS5's ``TaskService`` when it is available; until then a direct,
equivalent update is used (status, completed_at, progress, not_before only).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.briefings.common import (
    PLANNING_SERVICE,
    TASK_SERVICE,
    aware,
    build_service,
    clean_text,
    day_bounds,
    parse_date_key,
    user_zone,
)
from app.briefings.proactive import refs_of
from app.core.config import Settings
from app.core.errors import AppError
from app.core.logging import get_logger
from app.domain.contracts import CheckinItem, CheckinResult, PlanOutcome, ProactiveRef
from app.models import (
    Notification,
    NotificationType,
    PlanBlock,
    PlanBlockKind,
    PlanBlockStatus,
    Schedule,
    Task,
    TaskStatus,
)
from app.models.enums import PENDING_TASK_STATUSES
from app.planning.dirty import mark_plans_dirty
from app.planning.service import PlanningService

if TYPE_CHECKING:  # app.telegram imports this module: no runtime import cycle
    from app.agent.policy import PermissionPolicy
    from app.agent.tools.registry import ToolRegistry
    from app.telegram.commands import TaskActionResult

logger = get_logger(__name__)

OPEN_BLOCK_STATUSES = (
    PlanBlockStatus.PROPOSED,
    PlanBlockStatus.CONFIRMED,
    PlanBlockStatus.IN_PROGRESS,
    PlanBlockStatus.PARTIAL,
)
MAX_CHECKIN_ITEMS = 8
MAX_TITLE = 80
CarryOver = Literal["none", "tomorrow", "next_free"]
CarryScope = Literal["all", "listed"]

# Callback data (PLAN6 I.4).
CHECKIN_PREFIX = "ci:"
ACTION_DONE = "d"
ACTION_PARTIAL = "p"
ACTION_TOMORROW = "t"
ACTION_ALL = "a"


class CheckinError(Exception):
    """A user-facing failure (unknown id, nothing to record). Message is safe to show."""


@dataclass(frozen=True, slots=True)
class CheckinEntry:
    n: int
    ref_kind: Literal["plan_block", "task"]
    id: uuid.UUID
    task_id: uuid.UUID
    title: str
    starts_at: datetime | None
    ends_at: datetime | None
    status: str  # plan block status, or the task status for task-only items
    due_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class CheckinMessage:
    day: date
    timezone: str
    items: tuple[CheckinEntry, ...]

    @property
    def refs(self) -> tuple[ProactiveRef, ...]:
        return tuple(ProactiveRef(n=i.n, kind=i.ref_kind, id=i.id) for i in self.items)

    def ref_titles(self) -> dict[str, str]:
        return {str(i.n): i.title[:60] for i in self.items}


# --- build -----------------------------------------------------------------------------------


async def _plan_row(session: AsyncSession, user_id: uuid.UUID, day: date) -> Schedule | None:
    return await session.scalar(
        select(Schedule).where(Schedule.user_id == user_id, Schedule.plan_date == day)
    )


async def _day_blocks(
    session: AsyncSession,
    user_id: uuid.UUID,
    day: date,
    statuses: Iterable[PlanBlockStatus],
) -> list[tuple[PlanBlock, Task]]:
    plan = await _plan_row(session, user_id, day)
    if plan is None:
        return []
    rows = await session.execute(
        select(PlanBlock, Task)
        .join(Task, Task.id == PlanBlock.task_id)
        .where(
            PlanBlock.plan_id == plan.id,
            PlanBlock.user_id == user_id,
            PlanBlock.kind == PlanBlockKind.TASK,
            PlanBlock.status.in_(tuple(statuses)),
        )
        .order_by(PlanBlock.starts_at, PlanBlock.position, PlanBlock.id)
        .execution_options(populate_existing=True)
    )
    return [(block, task) for block, task in rows.all()]


async def _due_today(
    session: AsyncSession, user_id: uuid.UUID, start: datetime, end: datetime
) -> list[Task]:
    rows = await session.scalars(
        select(Task)
        .where(
            Task.user_id == user_id,
            Task.status.in_(PENDING_TASK_STATUSES),
            Task.is_template.is_(False),
            Task.due_at >= start,
            Task.due_at < end,
        )
        .order_by(Task.due_at, Task.created_at, Task.id)
        .limit(MAX_CHECKIN_ITEMS * 2)
    )
    return list(rows.all())


async def build_checkin(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    day: date | None,
    *,
    now: datetime,
) -> CheckinMessage:
    """The day's open items, numbered (at most 8)."""
    tz, zone = await user_zone(session, settings, user_id)
    day = day or now.astimezone(zone).date()
    start, end = day_bounds(day, zone)
    items: list[CheckinEntry] = []
    seen_tasks: set[uuid.UUID] = set()
    for block, task in await _day_blocks(session, user_id, day, OPEN_BLOCK_STATUSES):
        if task.status not in PENDING_TASK_STATUSES or len(items) >= MAX_CHECKIN_ITEMS:
            continue
        if task.id in seen_tasks:
            continue  # one line per task: its first open block
        seen_tasks.add(task.id)
        items.append(
            CheckinEntry(
                n=len(items) + 1,
                ref_kind="plan_block",
                id=block.id,
                task_id=task.id,
                title=clean_text(task.title, MAX_TITLE),
                starts_at=aware(block.starts_at),
                ends_at=aware(block.ends_at),
                status=block.status.value,
                due_at=aware(task.due_at) if task.due_at else None,
            )
        )
    for task in await _due_today(session, user_id, start, end):
        if task.id in seen_tasks or len(items) >= MAX_CHECKIN_ITEMS:
            continue
        seen_tasks.add(task.id)
        items.append(
            CheckinEntry(
                n=len(items) + 1,
                ref_kind="task",
                id=task.id,
                task_id=task.id,
                title=clean_text(task.title, MAX_TITLE),
                starts_at=None,
                ends_at=None,
                status=task.status.value,
                due_at=aware(task.due_at) if task.due_at else None,
            )
        )
    return CheckinMessage(day=day, timezone=tz, items=tuple(items))


async def checkin_state(
    session: AsyncSession, settings: Settings, user_id: uuid.UUID, notification: Notification
) -> CheckinMessage:
    """The items of a sent check-in (its refs, same numbering) with their current states, for
    editing the message after a button press."""
    tz, _zone = await user_zone(session, settings, user_id)
    payload = notification.payload or {}
    try:
        day = date.fromisoformat(str(payload.get("date")))
    except ValueError:
        day = aware(notification.created_at).date()
    items: list[CheckinEntry] = []
    for ref in refs_of(notification):
        if ref.kind == "plan_block":
            row = (
                await session.execute(
                    select(PlanBlock, Task)
                    .join(Task, Task.id == PlanBlock.task_id)
                    .where(PlanBlock.id == ref.id, PlanBlock.user_id == user_id)
                )
            ).first()
            if row is None:
                continue
            block, task = row
            status = "done" if task.status is TaskStatus.DONE else block.status.value
            items.append(
                CheckinEntry(
                    n=ref.n,
                    ref_kind="plan_block",
                    id=block.id,
                    task_id=task.id,
                    title=clean_text(task.title, MAX_TITLE),
                    starts_at=aware(block.starts_at),
                    ends_at=aware(block.ends_at),
                    status=status,
                )
            )
        elif ref.kind == "task":
            task_row = await session.scalar(
                select(Task).where(Task.id == ref.id, Task.user_id == user_id)
            )
            if task_row is None:
                continue
            items.append(
                CheckinEntry(
                    n=ref.n,
                    ref_kind="task",
                    id=task_row.id,
                    task_id=task_row.id,
                    title=clean_text(task_row.title, MAX_TITLE),
                    starts_at=None,
                    ends_at=None,
                    status=task_row.status.value,
                )
            )
    return CheckinMessage(day=day, timezone=tz, items=tuple(items))


# --- reference resolution --------------------------------------------------------------------


async def latest_proactive(
    session: AsyncSession, user_id: uuid.UUID, day: date
) -> Notification | None:
    """The notification whose numbering "item 2" refers to on ``day``: the check-in, else
    the morning briefing, else the latest manual briefing of that day."""
    for key in (f"checkin:{day.isoformat()}", f"briefing:morning:{day.isoformat()}"):
        row = await session.scalar(
            select(Notification).where(
                Notification.user_id == user_id, Notification.dedupe_key == key
            )
        )
        if row is not None:
            return row
    rows = await session.scalars(
        select(Notification)
        .where(
            Notification.user_id == user_id,
            Notification.notification_type.in_(
                (NotificationType.BRIEFING, NotificationType.CHECK_IN)
            ),
        )
        .order_by(Notification.created_at.desc(), Notification.id.desc())
        .limit(10)
    )
    for row in rows.all():
        payload = row.payload or {}
        if payload.get("proactive") and payload.get("date") == day.isoformat():
            return row
    return None


@dataclass
class _Target:
    task: Task
    block: PlanBlock | None
    item: CheckinItem


async def _resolve(
    session: AsyncSession,
    user_id: uuid.UUID,
    day: date,
    items: Sequence[CheckinItem],
) -> tuple[list[_Target], list[int]]:
    refs: dict[int, ProactiveRef] = {}
    if any(i.ref is not None and i.task_id is None and i.block_id is None for i in items):
        notification = await latest_proactive(session, user_id, day)
        if notification is not None:
            refs = {r.n: r for r in refs_of(notification)}
    targets: list[_Target] = []
    unresolved: list[int] = []
    for item in items:
        block_id, task_id = item.block_id, item.task_id
        if block_id is None and task_id is None and item.ref is not None:
            ref = refs.get(item.ref)
            if ref is None or ref.kind not in ("plan_block", "task"):
                unresolved.append(item.ref)
                continue
            if ref.kind == "plan_block":
                block_id = ref.id
            else:
                task_id = ref.id
        block: PlanBlock | None = None
        if block_id is not None:
            block = await session.scalar(
                select(PlanBlock).where(PlanBlock.id == block_id, PlanBlock.user_id == user_id)
            )
            if block is None or block.task_id is None:
                if item.ref is not None and item.block_id is None:
                    unresolved.append(item.ref)
                    continue
                raise CheckinError("Plan block not found.")
            task_id = block.task_id
        task = await session.scalar(select(Task).where(Task.id == task_id, Task.user_id == user_id))
        if task is None:
            if item.ref is not None and item.task_id is None and item.block_id is None:
                unresolved.append(item.ref)
                continue
            raise CheckinError("Task not found.")
        targets.append(_Target(task=task, block=block, item=item))
    return targets, unresolved


# --- task updates (always TaskService: its hooks mark plans dirty and update reminders) --


class _Tasks:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        user_id: uuid.UUID,
        now: datetime,
    ) -> None:
        self.session = session
        self.service = build_service(TASK_SERVICE, session, settings, user_id, lambda: now)

    async def complete(self, task: Task) -> None:
        try:
            await self.service.set_status(task.id, TaskStatus.DONE)
        except AppError as exc:  # TaskServiceError: a refused change, safe to show
            raise CheckinError(exc.message) from None
        await self.session.flush()
        await self.session.refresh(task)

    async def progress(
        self, task: Task, *, progress_percent: int | None, spent_delta: int | None
    ) -> None:
        try:
            if progress_percent is not None or spent_delta:
                await self.service.record_progress(
                    task.id,
                    progress_percent=progress_percent,
                    spent_minutes_delta=spent_delta or None,
                )
            if task.status is TaskStatus.TODO:
                await self.service.set_status(task.id, TaskStatus.IN_PROGRESS)
        except AppError as exc:
            raise CheckinError(exc.message) from None
        await self.session.flush()
        await self.session.refresh(task)


# --- record ------------------------------------------------------------------------------------


def _block_minutes(block: PlanBlock) -> int:
    return block.planned_minutes or int(
        (aware(block.ends_at) - aware(block.starts_at)).total_seconds() // 60
    )


async def _regenerate(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    today: date,
    now: datetime,
) -> PlanOutcome | None:
    service = build_service(PLANNING_SERVICE, session, settings, user_id, lambda: now)
    if service is None:
        return None
    try:
        async with session.begin_nested():
            outcome = await service.generate(start=today, days=2, trigger="checkin", commit=False)
    except NotImplementedError:
        return None
    except Exception as exc:  # the plan stays dirty; the plan_generation job retries
        logger.warning("checkin_regenerate_failed", error_type=type(exc).__name__)
        return None
    return outcome if isinstance(outcome, PlanOutcome) else None


async def record_checkin(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    items: Sequence[CheckinItem],
    *,
    carry_over: CarryOver,
    day: date | None,
    now: datetime,
    carry_scope: CarryScope = "all",
) -> CheckinResult:
    """Apply check-in outcomes (no commit: the caller's transaction). Raises
    ``CheckinError`` for an explicit id that is not the user's, or when nothing applies.

    ``carry_scope="all"`` carries every open item of the day; ``"listed"`` only the listed
    items reported partial or not done (the per-item "Tomorrow" button)."""
    _tz, zone = await user_zone(session, settings, user_id)
    today = now.astimezone(zone).date()
    day = day or today
    targets, unresolved = await _resolve(session, user_id, day, items)
    if not targets and carry_over == "none":
        raise CheckinError(
            "None of the items could be matched. Use the numbers from the latest check-in or "
            "briefing, or pass a task_id."
        )
    tasks = _Tasks(session, settings, user_id, now)
    updated: list[uuid.UUID] = []
    day_blocks = await _day_blocks(session, user_id, day, OPEN_BLOCK_STATUSES)

    for target in targets:
        task, block, item = target.task, target.block, target.item
        if item.outcome == "done":
            await tasks.complete(task)
            for other, other_task in day_blocks:
                if other_task.id == task.id and other.status in OPEN_BLOCK_STATUSES:
                    other.status = PlanBlockStatus.DONE
                    other.completed_at = other.completed_at or now
            if block is not None:
                block.status = PlanBlockStatus.DONE
                block.completed_at = block.completed_at or now
                block.actual_minutes = (
                    item.minutes_spent if item.minutes_spent is not None else _block_minutes(block)
                )
        elif item.outcome == "partial":
            await tasks.progress(
                task, progress_percent=item.progress_percent, spent_delta=item.minutes_spent
            )
            if block is not None:
                block.status = PlanBlockStatus.PARTIAL
                if item.minutes_spent is not None:
                    block.actual_minutes = item.minutes_spent
        else:  # not_done
            if block is not None and block.status in OPEN_BLOCK_STATUSES:
                block.status = PlanBlockStatus.SKIPPED
        if task.id not in updated:
            updated.append(task.id)

    carried: tuple[uuid.UUID, ...] = ()
    if carry_over != "none":
        carried = await _carry_over(
            session,
            settings,
            user_id,
            day,
            carry_over,
            [t.task.id for t in targets if t.item.outcome != "done"]
            if carry_scope == "listed"
            else None,
            now,
            updated,
        )
    await session.flush()
    await mark_plans_dirty(session, user_id, from_day=min(day, today), now=now)
    plan = await _regenerate(session, settings, user_id, today, now)
    return CheckinResult(
        updated_task_ids=tuple(updated),
        carried_block_ids=carried,
        plan=plan,
        unresolved_refs=tuple(unresolved),
    )


async def _carry_over(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    day: date,
    to: Literal["tomorrow", "next_free"],
    listed: list[uuid.UUID] | None,
    now: datetime,
    updated: list[uuid.UUID],
) -> tuple[uuid.UUID, ...]:
    """Move the remaining work of ``day`` through ``PlanningService.carry_over_unfinished``
    (the single carry-over implementation). Never touches due dates. The plan is regenerated
    by the caller (savepoint), so a planner failure never loses the check-in."""
    planning = PlanningService(session, settings, user_id, now=lambda: now)
    try:
        result = await planning.carry_over_unfinished(
            day,
            to,
            task_ids=listed,
            scope="listed" if listed is not None else "all",
            regenerate=False,
        )
    except AppError as exc:
        raise CheckinError(exc.message) from None
    for task_id in result.task_ids:
        if task_id not in updated:
            updated.append(task_id)
    return result.carried_block_ids


# --- buttons -----------------------------------------------------------------------------------


def parse_checkin_callback(data: str) -> tuple[str, uuid.UUID | date] | None:
    """``ci:d|p|t:<32 hex>`` or ``ci:a:<yyyymmdd>`` -> (action, id or date)."""
    if not data.startswith(CHECKIN_PREFIX):
        return None
    parts = data.split(":")
    if len(parts) != 3:
        return None
    action, value = parts[1], parts[2]
    if action == ACTION_ALL:
        parsed_day = parse_date_key(value)
        return (action, parsed_day) if parsed_day is not None else None
    if action in (ACTION_DONE, ACTION_PARTIAL, ACTION_TOMORROW) and len(value) == 32:
        try:
            return action, uuid.UUID(hex=value)
        except ValueError:
            return None
    return None


async def button_arguments(
    action: str,
    ref_id: uuid.UUID | date | str,
    *,
    session: AsyncSession,
    user_id: uuid.UUID,
) -> dict[str, Any] | None:
    """The ``record_checkin`` tool arguments for a pressed check-in button."""
    if action == ACTION_ALL:
        day = ref_id if isinstance(ref_id, date) else parse_date_key(str(ref_id))
        if day is None:
            return None
        notification = await latest_proactive(session, user_id, day)
        refs = refs_of(notification) if notification is not None else []
        items = [
            {"ref": r.n, "outcome": "done"}
            for r in refs
            if r.kind in ("plan_block", "task") and r.n <= 20
        ]
        if not items:
            return None
        return {"date": day.isoformat(), "items": items[:20], "carry_over": "none"}
    try:
        target = ref_id if isinstance(ref_id, uuid.UUID) else uuid.UUID(str(ref_id))
    except ValueError:
        return None
    is_block = await session.scalar(
        select(PlanBlock.id).where(PlanBlock.id == target, PlanBlock.user_id == user_id)
    )
    key = "block_id" if is_block is not None else "task_id"
    outcome = {ACTION_DONE: "done", ACTION_PARTIAL: "partial", ACTION_TOMORROW: "not_done"}.get(
        action
    )
    if outcome is None:
        return None
    args: dict[str, Any] = {"items": [{key: str(target), "outcome": outcome}]}
    if action == ACTION_TOMORROW:
        args["carry_over"] = "tomorrow"
        args["carry_over_scope"] = "listed"
    return args


BUTTON_TOASTS = {
    ACTION_DONE: "✅ Marked as done",
    ACTION_PARTIAL: "½ Marked as partly done",
    ACTION_TOMORROW: "➡ Moved to tomorrow",
    ACTION_ALL: "✅ All done — nice work",
}


async def apply_button(
    action: str,
    ref_id: uuid.UUID | date | str,
    *,
    session: AsyncSession,
    settings: Settings,
    registry: ToolRegistry,
    policy: PermissionPolicy,
    user_id: uuid.UUID,
    now: Callable[[], datetime],
) -> TaskActionResult:
    """Run a check-in button through the registered ``record_checkin`` tool, the permission
    policy and the audited executor (same pattern as ``run_task_action``). Returns a
    ``TaskActionResult``. The caller commits."""
    from app.agent.activity import ActivityLogger
    from app.agent.executor import execute_tool
    from app.agent.policy import Decision
    from app.agent.tools.base import ToolContext
    from app.agent.tools.registry import ArgumentValidationError
    from app.telegram.commands import TaskActionResult, user_prefs

    prefs = await user_prefs(session, user_id, settings)
    raw_args = await button_arguments(action, ref_id, session=session, user_id=user_id)
    if raw_args is None:
        return TaskActionResult(False, "That check-in item is no longer available.")
    tool = registry.get("record_checkin")
    if tool is None:
        return TaskActionResult(False, "That action is not available right now.")
    decision = policy.evaluate(tool, prefs.autonomy).decision
    if decision is Decision.DENY:
        return TaskActionResult(False, "That action is not allowed.")
    if decision is not Decision.ALLOW:
        return TaskActionResult(
            False, "Your autonomy setting requires approval for changes. Ask me in chat."
        )
    try:
        args = registry.validate_arguments(tool, raw_args)
    except ArgumentValidationError:
        return TaskActionResult(False, "That action is not available right now.")
    ctx = ToolContext(
        session=session, user_id=user_id, settings=settings, timezone=prefs.timezone, now=now
    )
    outcome = await execute_tool(
        tool,
        args,
        ctx,
        ActivityLogger(session, user_id),
        default_timeout=settings.agent_default_tool_timeout_seconds,
    )
    if outcome.status != "succeeded":
        return TaskActionResult(False, "That item no longer exists or couldn't be updated.")
    return TaskActionResult(True, BUTTON_TOASTS.get(action, "Saved"))

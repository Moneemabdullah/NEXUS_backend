"""Planning tools: read and (re)generate plans, move/pin/confirm blocks, explain them,
workload, per-day capacity, carry-over and planning preferences (PLAN6 H.1).

The planner is deterministic (``app.planning``). The model never writes plan JSON: it asks
for a plan, may pass priority ``hints`` that only break ties inside a deadline band, and
explains blocks only from ``explain_plan_block``. Every query is scoped to ``ctx.user_id``.
Due dates are never changed here: overload answers come back as ``requires_confirmation``
suggestions for the user to decide.
"""

import datetime as dt
import uuid
from collections.abc import Mapping, Sequence
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from app.agent.tools.base import PermissionLevel, ToolContext, ToolError, ToolSpec
from app.core.errors import AppError
from app.domain.contracts import PlanOutcome, PlanWarning, PriorityHint, Unscheduled
from app.models import Task
from app.models.planning import PlanBlock
from app.planning.engine import aware, local_date, zone_of
from app.planning.preferences import load_prefs, prefs_payload, update_prefs
from app.planning.service import (
    BlockConflictError,
    DailyPlanView,
    PlanningService,
)
from app.schemas.planning import MAX_HINTS, PlanningPreferencesPatch, PriorityHintIn

MAX_GET_DAYS = 7
MAX_GENERATE_DAYS = 14
MAX_TITLE = 120


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _service(ctx: ToolContext) -> PlanningService:
    return PlanningService(ctx.session, ctx.settings, ctx.user_id, now=ctx.now)


def _zone(ctx: ToolContext) -> ZoneInfo:
    return zone_of(ctx.timezone)


def _today(ctx: ToolContext) -> dt.date:
    return local_date(ctx.now(), _zone(ctx))


def _tool_error(exc: AppError) -> ToolError:
    message = exc.message
    if isinstance(exc, BlockConflictError) and isinstance(exc.details, list) and exc.details:
        kinds = sorted({str(d.get("kind")) for d in exc.details if isinstance(d, Mapping)})
        message = f"{message} In the way: {len(exc.details)} item(s) ({', '.join(kinds)})."
    return ToolError(message)


def _hhmm(value: dt.datetime, zone: ZoneInfo) -> str:
    return aware(value).astimezone(zone).strftime("%H:%M")


def _block(b: PlanBlock, titles: Mapping[uuid.UUID, str], zone: ZoneInfo) -> dict[str, Any]:
    return {
        "id": str(b.id),
        "kind": b.kind.value,
        "task_id": str(b.task_id) if b.task_id else None,
        "title": (titles.get(b.task_id) or "")[:MAX_TITLE] if b.task_id else "Break",
        "date": local_date(aware(b.starts_at), zone).isoformat(),
        "start_local": _hhmm(b.starts_at, zone),
        "end_local": _hhmm(b.ends_at, zone),
        "starts_at": aware(b.starts_at).isoformat(),
        "ends_at": aware(b.ends_at).isoformat(),
        "minutes": b.planned_minutes,
        "status": b.status.value,
        "pinned": b.pinned,
        "reason_codes": list(b.reason_codes or []),
    }


def _day(view: DailyPlanView, zone: ZoneInfo) -> dict[str, Any]:
    plan = view.plan
    return {
        "date": view.date.isoformat(),
        "weekday": view.date.strftime("%A"),
        "generated": plan is not None and plan.generated_at is not None,
        "needs_regeneration": bool(plan.needs_regeneration) if plan is not None else False,
        "capacity_minutes": plan.capacity_minutes if plan is not None else None,
        "planned_minutes": plan.planned_minutes if plan is not None else None,
        "overload_minutes": plan.overload_minutes if plan is not None else 0,
        "capacity_override_minutes": plan.capacity_override_minutes if plan is not None else None,
        "blocks": [_block(b, view.titles, zone) for b in view.blocks],
        "commitments": [
            {
                "kind": iv.kind,
                "start_local": _hhmm(iv.start, zone),
                "end_local": _hhmm(iv.end, zone),
                "ref_id": str(iv.ref_id) if iv.ref_id else None,
            }
            for iv in view.commitments
        ],
        "warnings": list(view.warnings),
        "unscheduled": [
            {**u, "title": _title(view.titles, _uuid(u.get("task_id")))} for u in view.unscheduled
        ],
    }


def _title(titles: Mapping[uuid.UUID, str], task_id: uuid.UUID | None) -> str:
    return (titles.get(task_id) or "")[:MAX_TITLE] if task_id is not None else ""


def _uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


async def _titles(ctx: ToolContext, ids: Sequence[uuid.UUID | None]) -> dict[uuid.UUID, str]:
    wanted = [i for i in dict.fromkeys(ids) if i is not None]
    if not wanted:
        return {}
    rows = await ctx.session.execute(
        select(Task.id, Task.title).where(Task.user_id == ctx.user_id, Task.id.in_(wanted))
    )
    return {tid: title for tid, title in rows.all()}


def _warning(w: PlanWarning, titles: Mapping[uuid.UUID, str]) -> dict[str, Any]:
    return {
        "code": w.code,
        "date": w.date.isoformat() if w.date else None,
        "task_id": str(w.task_id) if w.task_id else None,
        "title": (titles.get(w.task_id) or "")[:MAX_TITLE] if w.task_id else None,
        "detail": dict(w.detail),
    }


def _unscheduled(u: Unscheduled, titles: Mapping[uuid.UUID, str]) -> dict[str, Any]:
    return {
        "task_id": str(u.task_id),
        "title": (titles.get(u.task_id) or "")[:MAX_TITLE],
        "minutes": u.minutes,
        "reason": u.reason,
    }


async def _outcome(
    ctx: ToolContext, service: PlanningService, outcome: PlanOutcome, days: Sequence[dt.date]
) -> dict[str, Any]:
    zone = _zone(ctx)
    result = outcome.result
    titles = await _titles(
        ctx,
        [w.task_id for w in (*result.warnings, *result.requires_confirmation)]
        + [u.task_id for u in result.unscheduled],
    )
    views = [await service.get_day(d) for d in days]
    return {
        "changed": outcome.changed,
        "timezone": ctx.timezone,
        "days": [_day(v, zone) for v in views],
        "warnings": [_warning(w, titles) for w in result.warnings],
        "unscheduled": [_unscheduled(u, titles) for u in result.unscheduled],
        "requires_confirmation": [_warning(w, titles) for w in result.requires_confirmation],
        "note": (
            "Plans are proposals: explain blocks only with explain_plan_block. Due dates are "
            "never changed automatically; ask the user about requires_confirmation items."
        ),
    }


# --- get_plan ------------------------------------------------------------------------------


class GetPlanArgs(_Args):
    date: dt.date | None = Field(default=None, description="Local date (YYYY-MM-DD); today")
    days: int = Field(default=1, ge=1, le=MAX_GET_DAYS)


async def get_plan(ctx: ToolContext, args: GetPlanArgs) -> dict[str, Any]:
    zone = _zone(ctx)
    start = args.date or _today(ctx)
    views = await _service(ctx).get_range(start, args.days)
    days = [_day(v, zone) for v in views]
    result: dict[str, Any] = {"timezone": ctx.timezone, "days": days}
    if not any(d["generated"] for d in days):
        result["note"] = "No plan has been generated for these days yet; call generate_plan."
    return result


# --- generate_plan -------------------------------------------------------------------------


class GeneratePlanArgs(_Args):
    date: dt.date | None = Field(default=None, description="First local day; today")
    days: int = Field(default=1, ge=1, le=MAX_GENERATE_DAYS)
    force_reshuffle: bool = Field(
        default=False,
        description="Re-place every unconfirmed block instead of keeping stable ones. Only "
        "when the user asks to reshuffle.",
    )
    hints: list[PriorityHintIn] | None = Field(
        default=None,
        max_length=MAX_HINTS,
        description="Optional tie-breakers (boost -1/0/1) for tasks the user said matter more "
        "or less. They never override deadlines, commitments or limits. Omit to keep the "
        "previous hints; [] clears them.",
    )


async def generate_plan(ctx: ToolContext, args: GeneratePlanArgs) -> dict[str, Any]:
    service = _service(ctx)
    hints = (
        None
        if args.hints is None
        else [PriorityHint(task_id=h.task_id, boost=h.boost, reason=h.reason) for h in args.hints]
    )
    start = max(args.date or _today(ctx), _today(ctx))
    try:
        outcome = await service.generate(
            start,
            args.days,
            force_reshuffle=args.force_reshuffle,
            hints=hints,
            trigger="agent",
        )
    except AppError as exc:
        raise _tool_error(exc) from None
    days = [start + dt.timedelta(days=i) for i in range(args.days)]
    return await _outcome(ctx, service, outcome, days)


# --- move / pin / confirm ------------------------------------------------------------------


class MovePlanBlockArgs(_Args):
    block_id: uuid.UUID
    to: Literal["next_free", "tomorrow", "exact"]
    starts_at_local: str | None = Field(
        default=None,
        max_length=25,
        description="For to='exact': local start 'YYYY-MM-DDTHH:MM' in the user's timezone.",
    )

    @field_validator("starts_at_local")
    @classmethod
    def _parse(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            dt.datetime.fromisoformat(value.strip())
        except ValueError:
            raise ValueError("use 'YYYY-MM-DDTHH:MM'") from None
        return value.strip()


def _local_to_utc(value: str, tz_name: str) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone_of(tz_name))
    return parsed.astimezone(dt.UTC)


async def move_plan_block(ctx: ToolContext, args: MovePlanBlockArgs) -> dict[str, Any]:
    if args.to == "exact" and args.starts_at_local is None:
        raise ToolError("starts_at_local is required when to='exact'.")
    starts_at = (
        _local_to_utc(args.starts_at_local, ctx.timezone)
        if args.starts_at_local is not None and args.to == "exact"
        else None
    )
    service = _service(ctx)
    try:
        row = await service.move_block(args.block_id, to=args.to, starts_at=starts_at)
    except AppError as exc:
        raise _tool_error(exc) from None
    titles = await _titles(ctx, [row.task_id])
    return {
        "moved": True,
        "block": _block(row, titles, _zone(ctx)),
        "pinned": row.pinned,
        "note": "An exact move pins the block; the planner will not move it again."
        if args.to == "exact"
        else None,
    }


class PinPlanBlockArgs(_Args):
    block_id: uuid.UUID
    pinned: bool


async def pin_plan_block(ctx: ToolContext, args: PinPlanBlockArgs) -> dict[str, Any]:
    try:
        row = await _service(ctx).pin_block(args.block_id, args.pinned)
    except AppError as exc:
        raise _tool_error(exc) from None
    titles = await _titles(ctx, [row.task_id])
    return {"block": _block(row, titles, _zone(ctx))}


class DateArgs(_Args):
    date: dt.date | None = Field(default=None, description="Local date (YYYY-MM-DD); today")


async def confirm_plan(ctx: ToolContext, args: DateArgs) -> dict[str, Any]:
    day = args.date or _today(ctx)
    count = await _service(ctx).confirm_day(day)
    return {
        "date": day.isoformat(),
        "confirmed_blocks": count,
        "note": None if count else "Nothing to confirm (no proposed blocks that day).",
    }


# --- explain ---------------------------------------------------------------------------------


class BlockArgs(_Args):
    block_id: uuid.UUID


async def explain_plan_block(ctx: ToolContext, args: BlockArgs) -> dict[str, Any]:
    try:
        reasons = await _service(ctx).explain_block(args.block_id)
    except AppError as exc:
        raise _tool_error(exc) from None
    return {
        "block_id": str(args.block_id),
        "reasons": [{"code": code, "text": text} for code, text in reasons],
    }


# --- workload / capacity -----------------------------------------------------------------------


class WorkloadArgs(_Args):
    start_date: dt.date | None = Field(default=None, description="First local day; today")
    days: int = Field(default=7, ge=1, le=MAX_GENERATE_DAYS)


async def get_workload(ctx: ToolContext, args: WorkloadArgs) -> dict[str, Any]:
    start = max(args.start_date or _today(ctx), _today(ctx))
    loads = await _service(ctx).workload(start, args.days)
    return {
        "timezone": ctx.timezone,
        "days": [
            {
                "date": load.date.isoformat(),
                "weekday": load.date.strftime("%A"),
                "free_minutes": load.free_minutes,
                "capacity_minutes": load.capacity_minutes,
                "fixed_minutes": load.fixed_minutes,
                "planned_minutes": load.planned_minutes,
                "demand_due_minutes": load.demand_due_minutes,
                "overload_minutes": load.overload_minutes,
            }
            for load in loads
        ],
    }


class SetDayCapacityArgs(_Args):
    date: dt.date = Field(description="Local date (YYYY-MM-DD)")
    minutes: int | None = Field(
        ge=0, le=720, description="Minutes available for tasks that day; null removes the limit."
    )


async def set_day_capacity(ctx: ToolContext, args: SetDayCapacityArgs) -> dict[str, Any]:
    service = _service(ctx)
    try:
        await service.set_capacity(args.date, args.minutes)
        prefs = await load_prefs(ctx.session, ctx.settings, ctx.user_id)
        outcome = await service.generate(args.date, prefs.planning_horizon_days, trigger="agent")
    except AppError as exc:
        raise _tool_error(exc) from None
    result = await _outcome(ctx, service, outcome, [args.date])
    result["capacity_override_minutes"] = args.minutes
    return result


# --- carry over --------------------------------------------------------------------------------


class CarryOverArgs(_Args):
    from_date: dt.date | None = Field(default=None, description="Local date; today")
    to: Literal["tomorrow", "next_free"] = "tomorrow"


async def carry_over_unfinished(ctx: ToolContext, args: CarryOverArgs) -> dict[str, Any]:
    service = _service(ctx)
    try:
        result = await service.carry_over_unfinished(args.from_date, args.to)
    except AppError as exc:
        raise _tool_error(exc) from None
    titles = await _titles(ctx, list(result.task_ids))
    payload: dict[str, Any] = {
        "from_date": result.from_date.isoformat(),
        "carried_blocks": len(result.carried_block_ids),
        "tasks": [
            {"task_id": str(t), "title": (titles.get(t) or "")[:MAX_TITLE]} for t in result.task_ids
        ],
        "note": "Due dates were not changed.",
    }
    if result.plan is not None:
        shown = list(result.plan.result.days[:1])
        payload["plan"] = await _outcome(ctx, service, result.plan, shown)
    return payload


# --- preferences -----------------------------------------------------------------------------


class NoArgs(_Args):
    pass


async def get_planning_preferences(ctx: ToolContext, args: NoArgs) -> dict[str, Any]:
    prefs = await load_prefs(ctx.session, ctx.settings, ctx.user_id)
    return {"timezone": ctx.timezone, "preferences": prefs_payload(prefs)}


async def update_planning_preferences(
    ctx: ToolContext, args: PlanningPreferencesPatch
) -> dict[str, Any]:
    if not args.model_fields_set:
        raise ToolError("Pass at least one preference to change.")
    try:
        await update_prefs(ctx.session, ctx.user_id, args, None, now=ctx.now())
    except AppError as exc:
        raise _tool_error(exc) from None
    prefs = await load_prefs(ctx.session, ctx.settings, ctx.user_id)
    return {
        "updated": sorted(args.model_fields_set),
        "preferences": prefs_payload(prefs),
        "note": "Plans from today are marked for regeneration.",
    }


TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="get_plan",
        description=(
            "Read the stored day plan(s): task blocks and breaks with local times, the "
            "commitments they work around, warnings and unscheduled work. Read-only; call "
            "generate_plan when no plan exists or the user wants it updated."
        ),
        args_model=GetPlanArgs,
        handler=get_plan,
        permission=PermissionLevel.READ,
        access="read",
        returns_untrusted=True,
        action_label="Read the plan",
    ),
    ToolSpec(
        name="generate_plan",
        description=(
            "Build or update the plan for one or more days with the deterministic planner "
            "(free time, deadlines, priorities, exam prep, breaks, caps). Stable: blocks only "
            "move when something changed. Returns blocks, warnings (overloaded, "
            "deadline_risk, ...), unscheduled work and requires_confirmation suggestions."
        ),
        args_model=GeneratePlanArgs,
        handler=generate_plan,
        permission=PermissionLevel.WRITE,
        access="write",
        returns_untrusted=True,
        action_label="Generate the plan",
    ),
    ToolSpec(
        name="move_plan_block",
        description=(
            "Move one task block: to='next_free' (next free slot), 'tomorrow' (first free "
            "slot tomorrow) or 'exact' with starts_at_local (pins it). Never overlaps "
            "commitments or other blocks."
        ),
        args_model=MovePlanBlockArgs,
        handler=move_plan_block,
        permission=PermissionLevel.WRITE,
        access="write",
        returns_untrusted=True,
        action_label="Move a plan block",
    ),
    ToolSpec(
        name="pin_plan_block",
        description="Pin (the planner never moves it) or unpin a plan block.",
        args_model=PinPlanBlockArgs,
        handler=pin_plan_block,
        permission=PermissionLevel.WRITE,
        access="write",
        returns_untrusted=True,
        action_label="Pin a plan block",
    ),
    ToolSpec(
        name="confirm_plan",
        description="Confirm all proposed blocks of a day (the user accepted the plan).",
        args_model=DateArgs,
        handler=confirm_plan,
        permission=PermissionLevel.WRITE,
        access="write",
        action_label="Confirm the day's plan",
    ),
    ToolSpec(
        name="explain_plan_block",
        description=(
            "Why a block is where it is, as fixed sentences from the planner. Use this "
            "instead of guessing reasons."
        ),
        args_model=BlockArgs,
        handler=explain_plan_block,
        permission=PermissionLevel.READ,
        access="read",
        returns_untrusted=True,
        action_label="Explain a plan block",
    ),
    ToolSpec(
        name="get_workload",
        description=(
            "Per-day load: free minutes, task capacity, fixed commitments, planned minutes, "
            "work due and overload (minutes that do not fit before their deadlines)."
        ),
        args_model=WorkloadArgs,
        handler=get_workload,
        permission=PermissionLevel.READ,
        access="read",
        returns_untrusted=True,
        action_label="Read the workload",
    ),
    ToolSpec(
        name="set_day_capacity",
        description=(
            "Limit task time on one day ('I only have 2 hours tomorrow': minutes=120; null "
            "removes the limit), then re-plan from that day."
        ),
        args_model=SetDayCapacityArgs,
        handler=set_day_capacity,
        permission=PermissionLevel.WRITE,
        access="write",
        returns_untrusted=True,
        action_label="Set a day's capacity",
    ),
    ToolSpec(
        name="carry_over_unfinished",
        description=(
            "Move a day's unfinished planned blocks to tomorrow or the next free time and "
            "re-plan those tasks. Due dates are not changed."
        ),
        args_model=CarryOverArgs,
        handler=carry_over_unfinished,
        permission=PermissionLevel.WRITE,
        access="write",
        returns_untrusted=True,
        action_label="Carry over unfinished work",
    ),
    ToolSpec(
        name="get_planning_preferences",
        description=(
            "Planning preferences: focus window, weekday overrides, breaks, personal time, "
            "buffers, block sizes, daily limits, exam prep defaults, briefing/check-in times."
        ),
        args_model=NoArgs,
        handler=get_planning_preferences,
        permission=PermissionLevel.READ,
        access="read",
        action_label="Read planning preferences",
    ),
    ToolSpec(
        name="update_planning_preferences",
        description=(
            "Change planning preferences; only the fields passed change (times 'HH:MM', "
            "weekday keys '0'=Monday..'6'=Sunday; breaks and personal_time take a "
            "'weekdays' list with the same numbering, 0=Monday..6=Sunday). Plans are then "
            "re-planned."
        ),
        args_model=PlanningPreferencesPatch,
        handler=update_planning_preferences,
        permission=PermissionLevel.WRITE,
        access="write",
        action_label="Update planning preferences",
    ),
)

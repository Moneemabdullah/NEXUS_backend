"""Check-in and report tools (record_checkin, get_daily_report).

``record_checkin`` interprets what the user reports about today's plan ("finished all",
"only the first two", "couldn't finish the assignment", "move the rest to tomorrow").
Numbered refs are resolved on the server against the latest check-in (else morning
briefing) of that day, so the model never has to guess ids; explicit ``task_id`` /
``block_id`` work too. Due dates are never changed. ``build_default_registry`` registers
``TOOLS``.
"""

from __future__ import annotations

import datetime as dt
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select

from app.agent.tools.base import PermissionLevel, ToolContext, ToolError, ToolSpec
from app.briefings.checkin import CheckinError, record_checkin
from app.briefings.common import aware, clean_text, safe_today
from app.briefings.report import compute_report, get_report
from app.domain.contracts import CheckinItem
from app.models import PlanBlock, PlanBlockKind, PlanBlockStatus, Schedule, Task

MAX_ITEMS = 20
MAX_REF = 20
PLAN_PREVIEW = 10
LIVE = (PlanBlockStatus.PROPOSED, PlanBlockStatus.CONFIRMED, PlanBlockStatus.IN_PROGRESS)


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CheckinItemArgs(_Args):
    ref: int | None = Field(
        default=None,
        ge=1,
        le=MAX_REF,
        description="Item number as shown in the latest check-in or briefing (see NEXUS refs).",
    )
    task_id: uuid.UUID | None = None
    block_id: uuid.UUID | None = None
    outcome: Literal["done", "partial", "not_done"]
    progress_percent: int | None = Field(default=None, ge=0, le=100)
    minutes_spent: int | None = Field(default=None, ge=0, le=1440)

    @model_validator(mode="after")
    def _one_target(self) -> CheckinItemArgs:
        given = sum(v is not None for v in (self.ref, self.task_id, self.block_id))
        if given != 1:
            raise ValueError("give exactly one of ref, task_id or block_id")
        return self


class RecordCheckinArgs(_Args):
    date: dt.date | None = Field(
        default=None, description="Local date of the plan (YYYY-MM-DD); default today."
    )
    items: list[CheckinItemArgs] = Field(default_factory=list, max_length=MAX_ITEMS)
    carry_over: Literal["none", "tomorrow", "next_free"] = Field(
        default="none",
        description=(
            "Move the remaining (not done) work of that day: 'tomorrow' or the 'next_free' "
            "slot. Due dates never change."
        ),
    )
    carry_over_scope: Literal["all", "listed"] = Field(
        default="all",
        description="'all' open items of the day, or only the 'listed' partial/not_done ones.",
    )

    @model_validator(mode="after")
    def _something(self) -> RecordCheckinArgs:
        if not self.items and self.carry_over == "none":
            raise ValueError("give items, or a carry_over")
        return self


def _iso(value: datetime | None) -> str | None:
    return aware(value).isoformat() if value is not None else None


async def _plan_preview(ctx: ToolContext, today: date) -> list[dict[str, Any]]:
    rows = await ctx.session.execute(
        select(PlanBlock, Task.title)
        .join(Schedule, Schedule.id == PlanBlock.plan_id)
        .join(Task, Task.id == PlanBlock.task_id)
        .where(
            PlanBlock.user_id == ctx.user_id,
            PlanBlock.kind == PlanBlockKind.TASK,
            PlanBlock.status.in_(LIVE),
            Schedule.plan_date >= today,
            Schedule.plan_date <= today + timedelta(days=1),
            PlanBlock.ends_at > ctx.now(),
        )
        .order_by(PlanBlock.starts_at, PlanBlock.id)
        .limit(PLAN_PREVIEW)
    )
    zone = ZoneInfo(ctx.timezone)
    return [
        {
            "block_id": str(block.id),
            "task_id": str(block.task_id),
            "title": clean_text(title, 80),
            "starts_at": aware(block.starts_at).astimezone(zone).isoformat(),
            "ends_at": aware(block.ends_at).astimezone(zone).isoformat(),
        }
        for block, title in rows.all()
    ]


async def record_checkin_tool(ctx: ToolContext, args: RecordCheckinArgs) -> dict[str, Any]:
    now = ctx.now()
    items = [
        CheckinItem(
            outcome=i.outcome,
            ref=i.ref,
            task_id=i.task_id,
            block_id=i.block_id,
            progress_percent=i.progress_percent,
            minutes_spent=i.minutes_spent,
        )
        for i in args.items
    ]
    try:
        result = await record_checkin(
            ctx.session,
            ctx.settings,
            ctx.user_id,
            items,
            carry_over=args.carry_over,
            day=args.date,
            now=now,
            carry_scope=args.carry_over_scope,
        )
    except CheckinError as exc:
        raise ToolError(str(exc)) from None
    tasks = (
        await ctx.session.scalars(
            select(Task).where(Task.user_id == ctx.user_id, Task.id.in_(result.updated_task_ids))
        )
    ).all()
    by_id = {t.id: t for t in tasks}
    today = safe_today(now, ctx.timezone)
    updated = [
        {
            "task_id": str(t.id),
            "title": clean_text(t.title, 80),
            "status": t.status.value,
            "progress_percent": t.progress_percent,
            "due_at": _iso(t.due_at),
            "original_due_at": _iso(t.original_due_at),
            "not_before": _iso(t.not_before),
        }
        for task_id in result.updated_task_ids
        if (t := by_id.get(task_id)) is not None
    ]
    plan_info: dict[str, Any] = {"regenerated": result.plan is not None}
    if result.plan is not None:
        plan_info["warnings"] = sorted({w.code for w in result.plan.result.warnings})
        plan_info["unscheduled"] = len(result.plan.result.unscheduled)
    plan_info["upcoming_blocks"] = await _plan_preview(ctx, today)
    return {
        "date": (args.date or today).isoformat(),
        "updated_tasks": updated,
        "carried_block_ids": [str(b) for b in result.carried_block_ids],
        "carry_over": args.carry_over,
        "unresolved_refs": list(result.unresolved_refs),
        "due_dates_changed": False,
        "plan": plan_info,
    }


class GetDailyReportArgs(_Args):
    date: dt.date | None = Field(
        default=None, description="Local date (YYYY-MM-DD); default today."
    )


async def get_daily_report(ctx: ToolContext, args: GetDailyReportArgs) -> dict[str, Any]:
    """Read-only: computed live (never stored by this tool), plus the stored row's status."""
    now = ctx.now()
    day = args.date or safe_today(now, ctx.timezone)
    data = await compute_report(ctx.session, ctx.settings, ctx.user_id, day, now=now)
    stored = await get_report(ctx.session, ctx.user_id, day)
    return {
        "date": day.isoformat(),
        "planned_minutes": data.planned_minutes,
        "completed_minutes": data.completed_minutes,
        "counts": {
            "planned": data.planned_count,
            "completed": data.completed_count,
            "partial": data.partial_count,
            "incomplete": data.incomplete_count,
        },
        "content": data.content.model_dump(mode="json"),
        "stored": None
        if stored is None
        else {"status": stored.status.value, "revision": stored.revision},
    }


TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="record_checkin",
        description=(
            "Record what the user did with today's plan, from a check-in reply or a button. "
            "Use the item numbers of the latest NEXUS check-in/briefing as `ref` (resolved on "
            "the server), or explicit task_id/block_id. outcome: done (task finished), "
            "partial (some progress; optional progress_percent/minutes_spent), not_done. "
            "carry_over moves the remaining work to tomorrow or the next free slot; due dates "
            "never change. Report back exactly what the result says changed."
        ),
        args_model=RecordCheckinArgs,
        handler=record_checkin_tool,
        permission=PermissionLevel.WRITE,
        access="write",
        returns_untrusted=True,
        allowed_after_notices=True,
        action_label="Record a check-in",
    ),
    ToolSpec(
        name="get_daily_report",
        description=(
            "Today's (or a given day's) report: planned vs completed vs partial vs not done, "
            "time by category, deadlines in the next 7 days, significant changes and "
            "recommendation codes."
        ),
        args_model=GetDailyReportArgs,
        handler=get_daily_report,
        permission=PermissionLevel.READ,
        access="read",
        returns_untrusted=True,
        action_label="Read the daily report",
    ),
)

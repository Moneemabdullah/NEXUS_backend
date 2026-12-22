"""Automation handler of the ``plan_generation`` job (PLAN6 E.1, C.3 trigger (e)).

* The daily occurrence (05:00 local, ``run_key`` set), a forced manual run, or a day with no
  plan yet: generate today plus the planning horizon. Unchanged inputs write nothing.
* Every run: regenerate plans marked dirty more than 5 minutes ago (debounce).

The handler commits its own work. It never touches commitments, task status or due dates.
"""

from __future__ import annotations

from app.domain.contracts import JobContext, JobResult
from app.planning.preferences import load_prefs
from app.planning.service import PlanningService

# Seconds kept in reserve before the job's deadline.
RESERVE_SECONDS = 2.0


async def run(ctx: JobContext) -> JobResult:
    """Daily 05:00: generate today plus the horizon; every tick: regenerate plans marked
    dirty more than 5 minutes ago. Never writes when the inputs hash is unchanged."""
    service = PlanningService(
        ctx.session, ctx.settings, ctx.user_id, now=ctx.now, monotonic=ctx.monotonic
    )
    prefs = await load_prefs(ctx.session, ctx.settings, ctx.user_id)
    today = await service.today()
    details: dict[str, int | str | bool] = {}
    items = 0
    daily = ctx.run_key is not None or ctx.force or not await service.has_plan(today)
    if daily:
        outcome = await service.generate(
            today, prefs.planning_horizon_days, trigger="dirty", commit=True
        )
        details["daily_changed"] = outcome.changed
        details["blocks"] = sum(1 for b in outcome.result.blocks if b.kind.value == "task")
        details["unscheduled"] = len(outcome.result.unscheduled)
        details["warnings"] = len(outcome.result.warnings)
        if outcome.changed:
            items += len(outcome.plan_ids)
    if ctx.remaining() > RESERVE_SECONDS:
        regenerated = await service.regenerate_dirty(deadline=ctx.deadline - RESERVE_SECONDS)
        await ctx.session.commit()
        details["dirty_regenerated"] = regenerated
        items += regenerated
    else:
        details["dirty_skipped"] = True
    return JobResult("succeeded", items=items, details=details)

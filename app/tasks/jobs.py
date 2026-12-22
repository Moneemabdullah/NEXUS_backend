"""Automation handler of the ``task_maintenance`` job (daily 04:00, section E.1).

Materializes repeating task instances through the planning horizon, tracks Classroom
coursework as assignment tasks and counts overdue tasks. Every step is idempotent and commits
its own work, so a run cut short by the budget is simply finished by the next one. It never
changes due dates chosen by the user and never moves commitments.
"""

from datetime import timedelta

from app.domain.contracts import JobContext, JobResult
from app.tasks.service import TaskService

# Seconds a step needs to be worth starting.
MIN_STEP_SECONDS = 1.0


async def run(ctx: JobContext) -> JobResult:
    """Materialize recurring task instances, create Classroom assignment tasks and flag
    overdue tasks. Idempotent; commits its own work."""
    service = TaskService(ctx.session, ctx.settings, ctx.user_id, now=ctx.now)
    prefs = await service.prefs()
    until = await service.today() + timedelta(days=prefs.planning_horizon_days)

    materialized = await service.materialize_recurrences(until, commit=True)
    if ctx.remaining() < MIN_STEP_SECONDS:
        return JobResult(
            "partial",
            items=materialized,
            error_code="budget_exhausted",
            details={"materialized": materialized},
        )
    assignments = await service.ensure_assignment_tasks(commit=True)
    overdue = await service.count_overdue()
    return JobResult(
        "succeeded",
        items=materialized + len(assignments),
        details={
            "materialized": materialized,
            "assignment_tasks_created": len(assignments),
            "overdue": overdue,
        },
    )

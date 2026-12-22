"""Automation handler of the ``reminder_dispatch`` job (every tick).

1. ``ReminderService.dispatch_due``: due reminders become REMINDER notifications and are
   delivered; then ``NotificationService.deliver_due`` retries pending deliveries and
   notification states are mirrored onto reminders.
2. Proactive notifications SENT in the last 24 h that are not yet in the conversation
   history (no ``payload.conversation_message_id``) are injected again through
   ``app.briefings.proactive.inject_pending`` (F.3): injection is skipped when the
   conversation lock is busy, so this job retries it. Best effort: a failure never fails
   the job.
"""

from app.briefings.proactive import inject_pending as proactive_inject_pending
from app.core.logging import get_logger
from app.domain.contracts import JobContext, JobResult
from app.reminders.service import ReminderService

logger = get_logger(__name__)

INJECT_BATCH = 10
# Seconds of budget needed before starting proactive injection.
INJECT_MIN_BUDGET_SECONDS = 3.0


async def inject_pending(ctx: JobContext) -> int:
    """Inject SENT proactive notifications missing from the history through
    ``app.briefings.proactive.inject_pending``; returns how many. Best effort: errors are
    logged by class name and the next tick retries."""
    try:
        return await proactive_inject_pending(
            ctx.session, ctx.settings, ctx.user_id, now=ctx.now(), limit=INJECT_BATCH
        )
    except Exception as exc:  # best effort: the next tick retries
        await ctx.session.rollback()
        logger.warning("proactive_inject_failed", error_class=type(exc).__name__)
        return 0


async def run(ctx: JobContext) -> JobResult:
    """Dispatch due reminders, retry pending deliveries, mirror statuses, inject history."""
    service = ReminderService(
        ctx.session, ctx.settings, ctx.user_id, now=ctx.now, monotonic=ctx.monotonic
    )
    result = await service.dispatch_due(
        ctx.bot, deadline=ctx.deadline, limit=ctx.settings.reminder_dispatch_batch
    )
    injected = 0
    if ctx.remaining() >= INJECT_MIN_BUDGET_SECONDS:
        injected = await inject_pending(ctx)
    handled = result.materialized + result.expired + result.skipped
    # A full batch means more reminders may be due: report partial so the runner knows.
    full = handled >= ctx.settings.reminder_dispatch_batch
    return JobResult(
        "partial" if full else "succeeded",
        items=result.materialized,
        details={
            "materialized": result.materialized,
            "sent": result.sent,
            "failed": result.failed,
            "expired": result.expired,
            "skipped": result.skipped,
            "retried": result.retried,
            "injected": injected,
        },
    )

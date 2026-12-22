"""Automation handlers of ``google_sync``, ``monitor`` and ``weather_refresh`` (PLAN6 E.1, G).

Each handler uses the job's own session, commits its own work and never raises for expected
conditions (not connected, reauthorization needed, no weather location): those return a
``skipped``/``failed`` JobResult with a code. Details carry counts and codes only.

- ``run_google_sync``: ``SyncCoordinator(bot=None).sync(notify=False, budget=min(remaining - 10,
  GOOGLE_SYNC_BUDGET_SECONDS))``, then ``MonitoringService.observe_sync`` and
  ``notify_pending``. Messages are only sent by monitoring, with SyncCoordinator's dedupe keys,
  so a manual ``/sync?notify`` never repeats them.
- ``run_scan``: hourly ``scan`` (tasks, commitment conflicts, pinned blocks) + ``notify_pending``
  (which also delivers changes held during quiet hours).
- ``run_weather``: ``observe_weather`` + ``notify_pending``; skipped without a location.
"""

from sqlalchemy import select

from app.domain.contracts import JobContext, JobResult, JobStatus
from app.integrations.errors import IntegrationError, IntegrationNotConnectedError
from app.integrations.sync import REAUTH_CODE, SyncCoordinator, needs_reauthorization, usable
from app.models import Integration, IntegrationProvider, IntegrationStatus
from app.monitoring.service import MonitoringService

SYNC_RESERVE_SECONDS = 10.0
MIN_SYNC_BUDGET_SECONDS = 5.0


def _service(ctx: JobContext) -> MonitoringService:
    return MonitoringService(
        ctx.session, ctx.settings, ctx.user_id, now=ctx.now, monotonic=ctx.monotonic
    )


async def _awaiting_reauthorization(ctx: JobContext) -> bool | None:
    """None: no Google integration; True: the stored refresh token is known to be dead."""
    integration = await ctx.session.scalar(
        select(Integration).where(
            Integration.user_id == ctx.user_id,
            Integration.provider == IntegrationProvider.GOOGLE,
        )
    )
    if integration is None or integration.status in (
        IntegrationStatus.NOT_CONNECTED,
        IntegrationStatus.REVOKED,
    ):
        return None
    return (
        integration.status == IntegrationStatus.ERROR
        and (integration.last_error or "").split(":", 1)[0].strip() == REAUTH_CODE
    )


async def run_google_sync(ctx: JobContext) -> JobResult:
    """Sync Google sources (``notify=False``) then record and notify observed changes."""
    state = await _awaiting_reauthorization(ctx)
    if state is None:
        return JobResult("skipped", error_code="not_connected")
    if state:
        return JobResult("skipped", error_code=REAUTH_CODE)
    budget = min(ctx.remaining() - SYNC_RESERVE_SECONDS, ctx.settings.google_sync_budget_seconds)
    if budget < MIN_SYNC_BUDGET_SECONDS:
        return JobResult("skipped", error_code="budget_exhausted")
    coordinator = SyncCoordinator(ctx.session, ctx.settings, ctx.user_id, now=ctx.now, bot=None)
    coordinator.monotonic = ctx.monotonic
    try:
        report = await coordinator.sync(notify=False, budget_seconds=budget)
    except IntegrationNotConnectedError:
        await ctx.session.rollback()
        return JobResult("skipped", error_code="not_connected")
    except IntegrationError as exc:
        await ctx.session.rollback()
        return JobResult("failed", error_code=exc.code)

    service = _service(ctx)
    changes = await service.observe_sync(report)
    sent = await service.notify_pending(ctx.bot, deadline=ctx.deadline)

    outcomes = [r.outcome for r in report.results]
    failed = [r for r in report.results if r.outcome == "failed"]
    retry_after = max(
        (r.retry_after_seconds for r in report.results if r.retry_after_seconds), default=None
    )
    details: dict[str, int | str | bool] = {
        "services": len(report.results),
        "failed_services": len(failed),
        "changes": len(changes),
        "notifications_sent": sent,
        "new_deadlines": len(report.new_deadline_ids),
    }
    if not usable(report.results):
        code = (
            REAUTH_CODE
            if needs_reauthorization(report.results)
            else next((r.error_code for r in report.results if r.error_code), "sync_failed")
        )
        status: JobStatus = "failed" if failed else "skipped"
        return JobResult(
            status,
            items=len(changes),
            error_code=code,
            details=details,
            retry_after_seconds=retry_after,
        )
    partial = bool(failed) or any(o == "partial" for o in outcomes)
    return JobResult(
        "partial" if partial else "succeeded",
        items=len(changes),
        error_code=failed[0].error_code if failed else None,
        details=details,
    )


async def run_scan(ctx: JobContext) -> JobResult:
    """Hourly scan: overdue and due-soon tasks, commitment conflicts, pinned conflicts."""
    service = _service(ctx)
    changes = await service.scan(ctx.now())
    sent = await service.notify_pending(ctx.bot, deadline=ctx.deadline)
    return JobResult(
        "succeeded",
        items=len(changes),
        details={"changes": len(changes), "notifications_sent": sent},
    )


async def run_weather(ctx: JobContext) -> JobResult:
    """Refresh the forecast and record weather changes that affect outdoor plans."""
    if not ctx.settings.weather_default_location:
        return JobResult("skipped", error_code="no_location")
    service = _service(ctx)
    changes = await service.observe_weather()
    sent = await service.notify_pending(ctx.bot, deadline=ctx.deadline)
    return JobResult(
        "succeeded",
        items=len(changes),
        details={"changes": len(changes), "notifications_sent": sent},
    )

"""Automation handler of the ``housekeeping`` job (daily 03:30 local).

Bounded, idempotent clean-up; every statement is a single UPDATE/DELETE:
- ``running`` runs older than the maximum request duration become ``abandoned``;
- runs and ticks older than AUTOMATION_RUN_RETENTION_DAYS are deleted (ticks are a system
  ledger, so they are pruned globally; runs only for this user);
- this user's ``external_changes`` older than 60 days are deleted;
- this user's document imports past ``expires_at`` that are not imported, discarded or
  already expired become ``expired`` (they are otherwise expired lazily when read);
- this user's pending approvals past their TTL become ``expired``.
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import delete, update

from app.agent.approvals import expire_stale
from app.automation.repository import STALLED_RUN_SECONDS
from app.domain.contracts import JobContext, JobResult
from app.models import AutomationRun, AutomationTick, DocumentImport, ExternalChange
from app.models.enums import AutomationRunStatus, DocumentImportStatus

EXTERNAL_CHANGE_RETENTION_DAYS = 60
# Imports in these states are never expired by the sweep.
_FINAL_IMPORT_STATUSES = (
    DocumentImportStatus.IMPORTED,
    DocumentImportStatus.DISCARDED,
    DocumentImportStatus.EXPIRED,
)


def _count(result: object) -> int:
    return int(getattr(result, "rowcount", 0) or 0)


async def run(ctx: JobContext) -> JobResult:
    """Prune old runs/ticks/changes, mark stalled runs abandoned, expire document imports
    and stale approvals. Commits once at the end."""
    session, now = ctx.session, ctx.now()
    retention = timedelta(days=ctx.settings.automation_run_retention_days)

    abandoned = await session.execute(
        update(AutomationRun)
        .where(
            AutomationRun.status == AutomationRunStatus.RUNNING,
            AutomationRun.started_at < now - timedelta(seconds=STALLED_RUN_SECONDS),
        )
        .values(status=AutomationRunStatus.ABANDONED, finished_at=now, error_code="abandoned")
        .execution_options(synchronize_session=False)
    )
    runs = await session.execute(
        delete(AutomationRun)
        .where(
            AutomationRun.user_id == ctx.user_id,
            AutomationRun.started_at < now - retention,
            AutomationRun.status != AutomationRunStatus.RUNNING,
        )
        .execution_options(synchronize_session=False)
    )
    ticks = await session.execute(
        delete(AutomationTick)
        .where(AutomationTick.started_at < now - retention)
        .execution_options(synchronize_session=False)
    )
    changes = await session.execute(
        delete(ExternalChange)
        .where(
            ExternalChange.user_id == ctx.user_id,
            ExternalChange.observed_at < now - timedelta(days=EXTERNAL_CHANGE_RETENTION_DAYS),
        )
        .execution_options(synchronize_session=False)
    )
    imports = await session.execute(
        update(DocumentImport)
        .where(
            DocumentImport.user_id == ctx.user_id,
            DocumentImport.expires_at < now,
            DocumentImport.status.not_in(_FINAL_IMPORT_STATUSES),
        )
        .values(status=DocumentImportStatus.EXPIRED)
        .execution_options(synchronize_session=False)
    )
    await expire_stale(session, ctx.user_id, now)
    await session.commit()
    details: dict[str, int | str | bool] = {
        "runs_abandoned": _count(abandoned),
        "runs_pruned": _count(runs),
        "ticks_pruned": _count(ticks),
        "changes_pruned": _count(changes),
        "imports_expired": _count(imports),
    }
    return JobResult("succeeded", items=sum(int(v) for v in details.values()), details=details)

"""Automation API.

``GET|POST /automation/tick`` is called by Vercel Schedules (every 15 min), the daily Vercel
Cron safety net and an optional external pinger. It is not behind CurrentUser: it is
authenticated by ``Authorization: Bearer <CRON_SECRET | AUTOMATION_PINGER_SECRET>`` in a
route dependency that runs before any other dependency (``app.automation.auth``). The body is
ignored. 400 for a secret in the query string, 503 when no secret is configured, 401 for a
missing or wrong token, 429 when more than AUTOMATION_MAX_TICKS_PER_MINUTE ticks started in
the last minute, 200 ``{duplicate: true}`` for a repeated Vercel ``ce-id``.

The owner endpoints (status, run history, failures, manual run, enable/disable) use the
normal CurrentUser authentication and never return secrets: configuration is reported as
booleans only.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.database.session as session_module
from app.api.v1.google_sync import NO_STORE, AppSettings, Clock, UserId, no_store
from app.automation.auth import TickRateLimitedError, execution_id, verify_tick_request
from app.automation.repository import AutomationHealth, AutomationRepository, aware
from app.automation.runner import MANUAL_BUDGET_SECONDS, run_job_now, run_tick
from app.core.errors import NotFoundError
from app.database.session import DbSession
from app.models import AutomationJob, AutomationRun
from app.models.enums import AutomationJobType, AutomationRunStatus, AutomationTrigger
from app.schemas.automation import (
    AutomationFailuresRead,
    AutomationHealthRead,
    AutomationStatusRead,
    FailingJobRead,
    JobRead,
    JobUpdate,
    RunRead,
    TickResponse,
    TickRunRead,
)
from app.schemas.pagination import Page, PageParams, page_params
from app.telegram.dependencies import TelegramBot

FAILURE_LOOKBACK = timedelta(days=7)

router = APIRouter(prefix="/automation", tags=["automation"])


# --- dependencies ----------------------------------------------------------------------------


def get_automation_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    """Ticks and manual runs open one session per job; tests override this."""
    return session_module.get_session_factory(request.app.state.settings)  # type: ignore[attr-defined]


def get_monotonic() -> Callable[[], float]:
    return time.monotonic


SessionFactory = Annotated[
    async_sessionmaker[AsyncSession], Depends(get_automation_session_factory)
]
Monotonic = Annotated[Callable[[], float], Depends(get_monotonic)]


async def _authenticate_tick(request: Request, settings: AppSettings) -> None:
    """Runs before every other dependency and before the body is read."""
    request.state.automation_trigger = verify_tick_request(settings, request)


# --- tick ------------------------------------------------------------------------------------


_TICK_ROUTE: dict[str, Any] = {
    "response_model": TickResponse,
    "response_model_exclude_none": True,
    "dependencies": [Depends(_authenticate_tick), Depends(no_store)],
    "summary": "Run due automation jobs (Vercel Schedules / Cron / pinger only)",
}


# GET (Vercel Cron) and POST (Vercel Schedules, pinger) as two routes so each has its own
# OpenAPI operation id.
@router.get("/tick", operation_id="automation_tick_get", **_TICK_ROUTE)
@router.post("/tick", operation_id="automation_tick", **_TICK_ROUTE)
async def automation_tick(
    request: Request,
    settings: AppSettings,
    factory: SessionFactory,
    bot: TelegramBot,
    clock: Clock,
    monotonic: Monotonic,
) -> TickResponse:
    """Claim and run due jobs within AUTOMATION_TICK_BUDGET_SECONDS (default 25 s)."""
    trigger: AutomationTrigger = request.state.automation_trigger
    if not settings.automation_enabled:
        return TickResponse(disabled=True)
    report = await run_tick(
        factory,
        settings,
        bot,
        trigger=trigger,
        external_execution_id=(
            execution_id(request) if trigger is AutomationTrigger.VERCEL_SCHEDULE else None
        ),
        now=clock,
        monotonic=monotonic,
    )
    if report.status == "throttled":
        raise TickRateLimitedError("Too many automation ticks in the last minute.")
    if report.status == "duplicate":
        return TickResponse(duplicate=True)
    return TickResponse(
        tick_id=report.tick_id,
        trigger=report.trigger,
        jobs_claimed=report.jobs_claimed,
        jobs_succeeded=report.jobs_succeeded,
        jobs_failed=report.jobs_failed,
        jobs_skipped=report.jobs_skipped,
        budget_exhausted=report.budget_exhausted,
        runs=[
            TickRunRead(job_type=r.job_type, status=r.status, error_code=r.error_code)
            for r in report.runs
        ],
    )


# --- owner API -------------------------------------------------------------------------------


def _job_read(job: AutomationJob, now: datetime) -> JobRead:
    read = JobRead.model_validate(job)
    read.running = job.lease_expires_at is not None and aware(job.lease_expires_at) > now
    return read


def _health_read(health: AutomationHealth) -> AutomationHealthRead:
    return AutomationHealthRead(
        enabled=health.enabled,
        cron_secret_configured=health.cron_secret_configured,
        pinger_secret_configured=health.pinger_secret_configured,
        configured=health.configured,
        last_tick_at=health.last_tick_at,
        last_tick_trigger=health.last_tick_trigger,
        ticks_last_24h=health.ticks_last_24h,
        p90_gap_minutes=health.p90_gap_minutes,
    )


def _run_read(run: AutomationRun) -> RunRead:
    return RunRead.model_validate(run)


@router.get("/status", response_model=AutomationStatusRead, dependencies=NO_STORE)
async def automation_status(
    user_id: UserId, session: DbSession, settings: AppSettings, clock: Clock
) -> AutomationStatusRead:
    """Automation health (configuration as booleans, recent tick cadence) and this user's
    jobs. Creates the user's job rows if they do not exist yet."""
    repo = AutomationRepository(session, settings, now=clock)
    jobs = await repo.ensure_jobs(user_id)
    now = clock()
    return AutomationStatusRead(
        health=_health_read(await repo.health()),
        jobs=[_job_read(job, now) for job in jobs],
    )


@router.get("/runs", response_model=Page[RunRead], dependencies=NO_STORE)
async def automation_runs(
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    page: Annotated[PageParams, Depends(page_params)],
    job_type: Annotated[AutomationJobType | None, Query()] = None,
    status: Annotated[AutomationRunStatus | None, Query()] = None,
) -> Page[RunRead]:
    """This user's run history, newest first."""
    repo = AutomationRepository(session, settings)
    rows, total = await repo.list_runs(
        user_id, job_type=job_type, status=status, limit=page.limit, offset=page.offset
    )
    return Page(
        items=[_run_read(r) for r in rows], total=total, limit=page.limit, offset=page.offset
    )


@router.get("/failures", response_model=AutomationFailuresRead, dependencies=NO_STORE)
async def automation_failures(
    user_id: UserId, session: DbSession, settings: AppSettings, clock: Clock
) -> AutomationFailuresRead:
    """Jobs currently failing (``attempts_exceeded`` once AUTOMATION_MAX_JOB_ATTEMPTS
    consecutive failures are reached) and failed/timed-out/abandoned runs of the last 7
    days."""
    repo = AutomationRepository(session, settings, now=clock)
    now = clock()
    jobs = [job for job in await repo.jobs_for(user_id) if job.consecutive_failures > 0]
    limit = settings.automation_max_job_attempts
    return AutomationFailuresRead(
        jobs=[
            FailingJobRead(
                **_job_read(job, now).model_dump(),
                attempts_exceeded=job.consecutive_failures >= limit,
            )
            for job in jobs
        ],
        recent_runs=[
            _run_read(r) for r in await repo.recent_failures(user_id, since=now - FAILURE_LOOKBACK)
        ],
    )


@router.post("/jobs/{job_type}/run", response_model=RunRead, dependencies=NO_STORE)
async def automation_run_job(
    job_type: AutomationJobType,
    user_id: UserId,
    settings: AppSettings,
    factory: SessionFactory,
    bot: TelegramBot,
    clock: Clock,
    monotonic: Monotonic,
) -> RunRead:
    """Run one job now (synchronously, budget 60 s). 409 ``job_running`` while it is leased.
    Daily jobs run for today with ``force``; notification dedupe still applies, so e.g. the
    morning briefing is never sent twice for the same day. The schedule is not changed."""
    run = await run_job_now(
        factory,
        settings,
        bot,
        user_id,
        job_type,
        budget=MANUAL_BUDGET_SECONDS,
        trigger=AutomationTrigger.MANUAL,
        force=True,
        now=clock,
        monotonic=monotonic,
    )
    return _run_read(run)


@router.patch("/jobs/{job_type}", response_model=JobRead, dependencies=NO_STORE)
async def automation_update_job(
    job_type: AutomationJobType,
    body: JobUpdate,
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    clock: Clock,
) -> JobRead:
    """Enable or disable one job. Jobs tied to a planning preference (morning briefing,
    evening check-in, monitoring) follow that preference again when it next changes."""
    repo = AutomationRepository(session, settings, now=clock)
    await repo.ensure_jobs(user_id)
    job = await repo.set_enabled(user_id, job_type, body.enabled)
    if job is None:  # pragma: no cover - just ensured
        raise NotFoundError("Job not found.")
    return _job_read(job, clock())


__all__ = ["get_automation_session_factory", "get_monotonic", "router"]

"""The automation runner: one authenticated tick claims and runs due jobs within a budget.

Nothing runs in the background. A tick (Vercel Schedules, Vercel Cron or an external pinger)
records itself in ``automation_ticks`` (the ``ce-id`` makes duplicate deliveries no-ops),
creates missing job rows for eligible users, then claims due jobs one at a time through
leases until ``AUTOMATION_TICK_BUDGET_SECONDS`` is nearly used. Each handler runs in its own
session under ``asyncio.timeout``; its failure never stops the tick. Every step commits, so
a request killed mid-way leaves at most one lease behind, which expires after the maximum
request duration and is then taken over (the dead run is marked ``abandoned``).

Handlers come from other packages through ``registry.JOB_SPECS``; a stub that returns
``skipped``/``not_implemented`` is recorded as such and is not a failure.
"""

from __future__ import annotations

import asyncio
import time as time_module
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from app.automation.registry import JOB_SPECS, HandlerUnavailableError, JobSpec, load_handler
from app.automation.repository import (
    FAILURE_STATUSES,
    SUCCESS_STATUSES,
    AutomationRepository,
    Outcome,
    lease_seconds_for,
    outcome_fields,
)
from app.automation.schedule import (
    current_occurrence,
    is_missed,
    local_date,
    occurrence_at,
    run_key_for,
)
from app.core.errors import AppError
from app.core.logging import get_logger
from app.domain.contracts import JobContext, JobResult
from app.models.enums import AutomationJobType, AutomationRunStatus, AutomationTrigger

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.core.config import Settings
    from app.models import AutomationJob, AutomationRun
    from app.telegram.api import BotApi

logger = get_logger(__name__)

# The loop stops claiming when less than this is left of the tick budget.
MIN_REMAINING_SECONDS = 3.0
MANUAL_BUDGET_SECONDS = 60.0

Clock = Callable[[], datetime]
Monotonic = Callable[[], float]


def _utcnow() -> datetime:
    return datetime.now(UTC)


class JobRunningError(AppError):
    status_code = 409
    code = "job_running"


class UnknownJobError(AppError):
    status_code = 404
    code = "not_found"


@dataclass(frozen=True, slots=True)
class RunSummary:
    job_type: AutomationJobType
    status: AutomationRunStatus
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class TickReport:
    tick_id: uuid.UUID | None
    # running work finished ("finished"), "throttled", "duplicate" or "disabled".
    status: str
    trigger: AutomationTrigger
    jobs_claimed: int = 0
    jobs_succeeded: int = 0
    jobs_failed: int = 0
    jobs_skipped: int = 0
    budget_exhausted: bool = False
    runs: tuple[RunSummary, ...] = ()


@dataclass(frozen=True, slots=True)
class _Plan:
    """What a claimed job will do: run (with scheduled_for/run_key) or be recorded missed."""

    scheduled_for: datetime
    run_key: str | None
    missed: bool = False


async def _plan(
    repo: AutomationRepository,
    spec: JobSpec,
    job: AutomationJob,
    now: datetime,
    *,
    force: bool,
) -> _Plan:
    """Decide the occurrence a claimed job works on.

    Daily jobs work on the latest occurrence at or before ``now``. If its key is already
    completed (and this is not a forced run) the run is an extra one (``run_key=None``,
    e.g. a dirty plan pulled forward). An occurrence past its lateness rule is missed.
    Forced (manual) daily runs use today's key and never miss.
    """
    if spec.cadence == "interval":
        scheduled = job.scheduled_for or now
        return _Plan(scheduled_for=_aware(scheduled), run_key=None)
    sched = await repo.user_schedule(job.user_id)
    if force:
        today = local_date(now, sched.tz)
        return _Plan(
            scheduled_for=occurrence_at(spec, sched.prefs, sched.tz, today),
            run_key=run_key_for(today),
        )
    occurrence, key = current_occurrence(spec, sched.prefs, sched.tz, now)
    if key == job.last_completed_key:
        return _Plan(scheduled_for=now, run_key=None)
    if is_missed(spec, sched.tz, occurrence, now):
        return _Plan(scheduled_for=occurrence, run_key=key, missed=True)
    return _Plan(scheduled_for=occurrence, run_key=key)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def _call_handler(
    spec: JobSpec,
    *,
    session: AsyncSession,
    settings: Settings,
    bot: BotApi,
    user_id: uuid.UUID,
    now: Clock,
    monotonic: Monotonic,
    time_limit: float,
    trigger: AutomationTrigger,
    run_id: uuid.UUID,
    plan: _Plan,
    force: bool,
) -> Outcome:
    """Run one handler under ``asyncio.timeout``. Never raises (except cancellation)."""
    try:
        handler = load_handler(spec)
    except HandlerUnavailableError:
        logger.error("automation_handler_unavailable", job_type=str(spec.job_type))
        return JobResult("failed", error_code="handler_unavailable")
    ctx = JobContext(
        session=session,
        settings=settings,
        user_id=user_id,
        bot=bot,
        now=now,
        monotonic=monotonic,
        deadline=monotonic() + time_limit,
        trigger=trigger,
        run_id=run_id,
        scheduled_for=plan.scheduled_for,
        run_key=plan.run_key,
        force=force,
    )
    outcome: Outcome
    try:
        async with asyncio.timeout(max(time_limit, 0.001)):
            outcome = await handler(ctx)
    except TimeoutError as exc:
        outcome = exc
    except Exception as exc:
        outcome = exc
    if not isinstance(outcome, JobResult | BaseException):
        outcome = JobResult("failed", error_code="invalid_result")
    if not isinstance(outcome, JobResult) or outcome.status == "failed":
        try:
            await session.rollback()
        except Exception:  # pragma: no cover - a broken connection; the run is still recorded
            logger.warning("automation_handler_rollback_failed", job_type=str(spec.job_type))
    fields = outcome_fields(outcome)
    logger.info(
        "automation_job_finished",
        job_type=str(spec.job_type),
        status=str(fields.status),
        error_code=fields.error_code,
        error_class=fields.error_summary,
    )
    return outcome


async def _run_claimed(
    repo: AutomationRepository,
    job: AutomationJob,
    *,
    session_factory: async_sessionmaker[AsyncSession] | None,
    handler_session: AsyncSession | None,
    settings: Settings,
    bot: BotApi,
    owner: uuid.UUID,
    tick_id: uuid.UUID | None,
    trigger: AutomationTrigger,
    budget: float,
    now: Clock,
    monotonic: Monotonic,
    force: bool,
    manual: bool,
) -> tuple[AutomationRun | None, Outcome | None]:
    """Run a job this caller has leased: missed handling, preconditions, the run row, the
    handler (in its own session unless ``handler_session`` is given), then ``finish``.

    A failed handler rolls back its session. When that is ``repo``'s own session (inline
    runs) the rollback expires ``job`` and the run row, and touching an expired attribute
    would lazy-load outside the greenlet (MissingGreenlet). So only plain ids are used
    after the handler, and job and run are re-read (``populate_existing``) for ``finish``.
    """
    job_id = job.id
    user_id = job.user_id
    spec = JOB_SPECS[job.job_type]
    started = now()
    plan = await _plan(repo, spec, job, started, force=force)
    if plan.missed and plan.run_key is not None:
        run = await repo.record_missed(
            job,
            owner=owner,
            tick_id=tick_id,
            trigger=trigger,
            occurrence=plan.scheduled_for,
            run_key=plan.run_key,
            now=started,
        )
        return run, JobResult("skipped", error_code="missed")
    if not manual:
        unmet = await repo.precondition_unmet(spec, user_id)
        if unmet is not None:
            await repo.release_unmet(job, owner=owner, reason=unmet, now=started)
            return None, None
    run = await repo.start_run(
        job,
        tick_id=tick_id,
        trigger=trigger,
        scheduled_for=plan.scheduled_for,
        run_key=plan.run_key,
        now=started,
    )
    run_id = run.id
    time_limit = max(0.0, min(budget, spec.max_seconds))

    async def call(handler_db: AsyncSession) -> Outcome:
        return await _call_handler(
            spec,
            session=handler_db,
            settings=settings,
            bot=bot,
            user_id=user_id,
            now=now,
            monotonic=monotonic,
            time_limit=time_limit,
            trigger=trigger,
            run_id=run_id,
            plan=plan,
            force=force,
        )

    if handler_session is not None:
        outcome = await call(handler_session)
    else:
        assert session_factory is not None
        async with session_factory() as own_session:
            outcome = await call(own_session)
    fresh_job = await repo.get_job(job_id)
    fresh_run = await repo.get_run(run_id)
    if fresh_job is None or fresh_run is None:  # pragma: no cover - deleted with its user
        return fresh_run, outcome
    await repo.finish(fresh_job, fresh_run, outcome, now(), owner=owner, manual=manual)
    return fresh_run, outcome


async def _finish_tick_safely(
    session: AsyncSession,
    repo: AutomationRepository,
    tick_id: uuid.UUID,
    *,
    now: datetime,
    claimed: int,
    succeeded: int,
    failed: int,
    budget_exhausted: bool,
) -> None:
    """``finish_tick`` after a rollback of whatever the session still holds. Never raises
    (a failure is logged; the tick row then stays 'running')."""
    try:
        await session.rollback()
        await repo.finish_tick(
            tick_id,
            now=now,
            claimed=claimed,
            succeeded=succeeded,
            failed=failed,
            budget_exhausted=budget_exhausted,
        )
    except Exception as exc:
        logger.warning("automation_finish_tick_failed", error_class=type(exc).__name__)


async def run_tick(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    bot: BotApi,
    *,
    trigger: AutomationTrigger,
    external_execution_id: str | None,
    now: Clock = _utcnow,
    monotonic: Monotonic = time_module.monotonic,
) -> TickReport:
    """One tick: throttle, deduplicate, ensure jobs, then claim and run due jobs until the
    budget (AUTOMATION_TICK_BUDGET_SECONDS) is nearly used."""
    deadline = monotonic() + settings.automation_tick_budget_seconds
    if not settings.automation_enabled:
        return TickReport(tick_id=None, status="disabled", trigger=trigger)
    async with session_factory() as session:
        repo = AutomationRepository(session, settings, now=now)
        tick_id, status = await repo.begin_tick(trigger, external_execution_id, now())
        if status != "running" or tick_id is None:
            logger.info("automation_tick_rejected", status=status, trigger=str(trigger))
            return TickReport(tick_id=tick_id, status=status, trigger=trigger)
        logger.info("automation_tick_started", tick_id=str(tick_id), trigger=str(trigger))
        attempted: set[uuid.UUID] = set()
        runs: list[RunSummary] = []
        claimed = succeeded = failed = skipped = 0
        budget_exhausted = False
        try:
            await repo.abandon_stalled(now())
            for user_id in await repo.eligible_users():
                try:
                    await repo.ensure_jobs(user_id)
                except Exception as exc:  # one user's bad data never stops the tick
                    await session.rollback()
                    logger.warning(
                        "automation_ensure_jobs_failed",
                        user_id=str(user_id),
                        error_class=type(exc).__name__,
                    )

            while True:
                remaining = deadline - monotonic()
                if remaining <= MIN_REMAINING_SECONDS:
                    budget_exhausted = await repo.has_due(now(), attempted)
                    break
                job = await repo.claim_next(now(), tick_id, remaining, attempted)
                if job is None:
                    budget_exhausted = await repo.has_due(now(), attempted)
                    break
                # Plain values only after this point: a rollback below expires ``job``.
                job_id = job.id
                job_type = job.job_type
                attempted.add(job_id)
                claimed += 1
                try:
                    _, outcome = await _run_claimed(
                        repo,
                        job,
                        session_factory=session_factory,
                        handler_session=None,
                        settings=settings,
                        bot=bot,
                        owner=tick_id,
                        tick_id=tick_id,
                        trigger=trigger,
                        budget=deadline - monotonic(),
                        now=now,
                        monotonic=monotonic,
                        force=False,
                        manual=False,
                    )
                except Exception as exc:
                    # Bookkeeping failed (database trouble): the lease expires and the job
                    # is retried by a later tick; the run, if any, is marked abandoned then.
                    await session.rollback()
                    failed += 1
                    logger.warning(
                        "automation_job_bookkeeping_failed",
                        job_type=str(job_type),
                        error_class=type(exc).__name__,
                    )
                    continue
                if outcome is None:  # precondition unmet: no run recorded
                    skipped += 1
                    continue
                fields = outcome_fields(outcome)
                runs.append(RunSummary(job_type, fields.status, fields.error_code))
                if fields.status in SUCCESS_STATUSES:
                    succeeded += 1
                elif fields.status in FAILURE_STATUSES:
                    failed += 1
                else:
                    skipped += 1
        finally:
            # Always close the tick row, even when the loop above raised (or was
            # cancelled): a tick left 'running' would count against the throttle forever.
            await _finish_tick_safely(
                session,
                repo,
                tick_id,
                now=now(),
                claimed=claimed,
                succeeded=succeeded,
                failed=failed,
                budget_exhausted=budget_exhausted,
            )
        logger.info(
            "automation_tick_finished",
            tick_id=str(tick_id),
            claimed=claimed,
            succeeded=succeeded,
            failed=failed,
            budget_exhausted=budget_exhausted,
        )
        return TickReport(
            tick_id=tick_id,
            status="finished",
            trigger=trigger,
            jobs_claimed=claimed,
            jobs_succeeded=succeeded,
            jobs_failed=failed,
            jobs_skipped=skipped,
            budget_exhausted=budget_exhausted,
            runs=tuple(runs),
        )


async def run_job_now(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    bot: BotApi,
    user_id: uuid.UUID,
    job_type: AutomationJobType,
    *,
    budget: float = MANUAL_BUDGET_SECONDS,
    trigger: AutomationTrigger = AutomationTrigger.MANUAL,
    force: bool = True,
    now: Clock = _utcnow,
    monotonic: Monotonic = time_module.monotonic,
) -> AutomationRun:
    """Run one job of one user synchronously (owner API). 409 ``job_running`` while another
    caller holds its lease. Daily jobs run for today's key with ``force`` (bypassing
    ``last_completed_key``; notification dedupe still prevents a second briefing). The
    job's schedule is left unchanged."""
    spec = JOB_SPECS.get(job_type)
    if spec is None:  # pragma: no cover - the API validates the enum
        raise UnknownJobError("Unknown job type.")
    async with session_factory() as session:
        repo = AutomationRepository(session, settings, now=now)
        await repo.ensure_jobs(user_id)
        job = await repo.job_for(user_id, job_type)
        if job is None:  # pragma: no cover - just ensured
            raise UnknownJobError("Unknown job.")
        owner = uuid.uuid4()
        leased = await repo.lease_job(
            job.id, owner, now(), lease_seconds_for(settings, spec, budget), require_due=False
        )
        if leased is None:
            raise JobRunningError("This job is running right now; try again shortly.")
        run, _ = await _run_claimed(
            repo,
            leased,
            session_factory=session_factory,
            handler_session=None,
            settings=settings,
            bot=bot,
            owner=owner,
            tick_id=None,
            trigger=trigger,
            budget=budget,
            now=now,
            monotonic=monotonic,
            force=force,
            manual=True,
        )
        assert run is not None  # manual runs skip preconditions and never miss
        refreshed = await repo.get_run(run.id)
        assert refreshed is not None
        return refreshed


async def run_due_job_inline(
    session: AsyncSession,
    settings: Settings,
    bot: BotApi,
    user_id: uuid.UUID,
    job_type: AutomationJobType,
    *,
    budget_seconds: float,
    now: Clock = _utcnow,
    monotonic: Monotonic = time_module.monotonic,
) -> JobResult | None:
    """Opportunistic run inside another request (e.g. after an owner's Telegram reply):
    only if the job exists, is enabled, due and unleased, and the budget fits its minimum.
    Uses ``session`` for everything (call it with no pending changes). Never raises: any
    problem returns None (or a failed result) so the caller's reply is unaffected."""
    spec = JOB_SPECS.get(job_type)
    if (
        spec is None
        or not settings.automation_enabled
        or budget_seconds <= 0
        or budget_seconds < spec.min_budget_seconds
    ):
        return None
    try:
        repo = AutomationRepository(session, settings, now=now)
        job = await repo.job_for(user_id, job_type)
        if job is None:
            return None
        owner = uuid.uuid4()
        leased = await repo.lease_job(
            job.id,
            owner,
            now(),
            lease_seconds_for(settings, spec, budget_seconds),
            require_due=True,
        )
        if leased is None:
            return None
        _, outcome = await _run_claimed(
            repo,
            leased,
            session_factory=None,
            handler_session=session,
            settings=settings,
            bot=bot,
            owner=owner,
            tick_id=None,
            trigger=AutomationTrigger.OPPORTUNISTIC,
            budget=budget_seconds,
            now=now,
            monotonic=monotonic,
            force=False,
            manual=False,
        )
    except Exception as exc:
        try:
            await session.rollback()
        except Exception:  # pragma: no cover - a broken connection
            logger.warning("automation_inline_rollback_failed", job_type=str(job_type))
        logger.warning(
            "automation_inline_failed", job_type=str(job_type), error_class=type(exc).__name__
        )
        return None
    if outcome is None:
        return None
    if isinstance(outcome, JobResult):
        return outcome
    fields = outcome_fields(outcome)
    return JobResult("failed", error_code=fields.error_code)

"""Database access for automation: jobs, runs, leases and the tick ledger.

Claiming follows the ``integration_sync_states`` lease pattern: a conditional UPDATE that
sets ``lease_owner``/``lease_expires_at`` only while the lease is free or expired, committed
immediately. On PostgreSQL the candidate SELECT also uses ``FOR UPDATE SKIP LOCKED`` so
concurrent ticks never wait on each other's rows; the conditional UPDATE is what makes the
claim correct on every database. A run is finished with ``WHERE lease_owner = :owner``: a
tick whose lease expired and was taken over cannot overwrite the new holder's state.

Every write method commits (progress must survive a later failure in the request).
"""

from __future__ import annotations

import itertools
import math
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError

from app.automation.registry import JOB_SPECS, JobSpec
from app.automation.schedule import next_run, retry_delay_seconds
from app.core.logging import get_logger
from app.domain.contracts import JobResult, PlanningPrefs
from app.integrations.context.deadlines import user_timezone
from app.models import (
    AutomationJob,
    AutomationRun,
    AutomationTick,
    Integration,
    PlanningPreferences,
    Schedule,
    TelegramAccount,
    User,
    UserProfile,
)
from app.models.enums import (
    AutomationJobType,
    AutomationRunStatus,
    AutomationTrigger,
    IntegrationProvider,
    IntegrationStatus,
)
from app.utils.redaction import redact_text

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.core.config import Settings

logger = get_logger(__name__)

# A lease never outlives this: beyond Vercel's maxDuration (300 s), so a lease only expires
# after the request that held it is dead.
MAX_LEASE_SECONDS = 330.0
LEASE_MARGIN_SECONDS = 30.0
# A ``running`` run older than this belongs to a dead request.
STALLED_RUN_SECONDS = 330
MAX_ELIGIBLE_USERS = 10
CLAIM_CANDIDATES = 5
THROTTLE_WINDOW = timedelta(seconds=60)
# pg_advisory_xact_lock key serializing the tick throttle (ASCII "NXTIK001").
TICK_THROTTLE_LOCK_KEY = 0x4E5854494B303031
# Tick statuses that count as real work (throttle window, health statistics).
WORKING_TICK_STATUSES = ("running", "finished")
FAILURE_STATUSES = frozenset({AutomationRunStatus.FAILED, AutomationRunStatus.TIMED_OUT})
SUCCESS_STATUSES = frozenset({AutomationRunStatus.SUCCEEDED, AutomationRunStatus.PARTIAL})
ERROR_SUMMARY_LIMIT = 300
ERROR_CODE_LIMIT = 64
DETAIL_KEY_LIMIT = 64
DETAIL_VALUE_LIMIT = 120

Outcome = JobResult | BaseException


def aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def lease_seconds_for(settings: Settings, spec: JobSpec, remaining: float) -> float:
    """``min(remaining, max_seconds) + 2 * GOOGLE_API_TIMEOUT + 30``, capped at 330 s."""
    budget = max(0.0, min(remaining, spec.max_seconds))
    seconds = budget + 2 * settings.google_api_timeout_seconds + LEASE_MARGIN_SECONDS
    return min(seconds, MAX_LEASE_SECONDS)


@dataclass(frozen=True, slots=True)
class UserSchedule:
    """What a user's job schedule is computed from."""

    prefs: PlanningPrefs
    tz: ZoneInfo
    # planning_preferences.revision + 1 when a row exists, 0 for the code defaults, so the
    # creation of a row (revision 0) also counts as a change.
    revision: int


@dataclass(frozen=True, slots=True)
class OutcomeFields:
    status: AutomationRunStatus
    items: int = 0
    error_code: str | None = None
    error_summary: str | None = None
    details: dict[str, int | str | bool] = field(default_factory=dict)
    retry_after_seconds: float | None = None


def _clean_details(details: Any) -> dict[str, int | str | bool]:
    clean: dict[str, int | str | bool] = {}
    for key, value in dict(details).items():
        if isinstance(value, bool | int):
            clean[str(key)[:DETAIL_KEY_LIMIT]] = value
        elif isinstance(value, str):
            clean[str(key)[:DETAIL_KEY_LIMIT]] = value[:DETAIL_VALUE_LIMIT]
    return clean


def outcome_fields(outcome: Outcome) -> OutcomeFields:
    """Map a handler result or exception to run columns. Exceptions record their class name
    only (their messages may contain data). A non-``JobResult`` return is a failure."""
    if isinstance(outcome, JobResult):
        try:
            status = AutomationRunStatus(outcome.status)
        except ValueError:
            return OutcomeFields(status=AutomationRunStatus.FAILED, error_code="invalid_result")
        if status not in (*SUCCESS_STATUSES, *FAILURE_STATUSES, AutomationRunStatus.SKIPPED):
            return OutcomeFields(status=AutomationRunStatus.FAILED, error_code="invalid_result")
        code = outcome.error_code[:ERROR_CODE_LIMIT] if outcome.error_code else None
        return OutcomeFields(
            status=status,
            items=max(0, int(outcome.items)),
            error_code=code,
            details=_clean_details(outcome.details),
            retry_after_seconds=outcome.retry_after_seconds,
        )
    if isinstance(outcome, TimeoutError):
        return OutcomeFields(status=AutomationRunStatus.TIMED_OUT, error_code="timeout")
    if isinstance(outcome, BaseException):
        return OutcomeFields(
            status=AutomationRunStatus.FAILED,
            error_code="exception",
            error_summary=type(outcome).__name__[:ERROR_SUMMARY_LIMIT],
        )
    return OutcomeFields(status=AutomationRunStatus.FAILED, error_code="invalid_result")


@dataclass(frozen=True, slots=True)
class AutomationHealth:
    enabled: bool
    cron_secret_configured: bool
    pinger_secret_configured: bool
    last_tick_at: datetime | None
    last_tick_trigger: AutomationTrigger | None
    ticks_last_24h: int
    # p90 of the gaps between ticks over the last 24 h (None with fewer than 3 ticks).
    p90_gap_minutes: int | None

    @property
    def configured(self) -> bool:
        return self.cron_secret_configured or self.pinger_secret_configured


def p90_gap_minutes(starts: Sequence[datetime]) -> int | None:
    """Nearest-rank p90 of the gaps between consecutive times, in whole minutes (rounded up).
    None with fewer than 3 times."""
    if len(starts) < 3:
        return None
    ordered = sorted(aware(s) for s in starts)
    gaps = sorted((b - a).total_seconds() for a, b in itertools.pairwise(ordered))
    rank = max(1, math.ceil(0.9 * len(gaps)))
    return math.ceil(gaps[rank - 1] / 60)


async def tick_gap_p90_minutes(session: AsyncSession, now: datetime) -> int | None:
    """p90 gap between ticks over the last 24 h (reminder delivery estimates, PLAN6 D.3)."""
    rows = await session.scalars(
        select(AutomationTick.started_at).where(
            AutomationTick.started_at >= now - timedelta(hours=24),
            AutomationTick.status.in_(WORKING_TICK_STATUSES),
        )
    )
    return p90_gap_minutes(list(rows.all()))


class AutomationRepository:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.session = session
        self.settings = settings
        self.now = now

    # --- helpers --------------------------------------------------------------------------

    @property
    def is_postgres(self) -> bool:
        return self.session.get_bind().dialect.name == "postgresql"

    def _insert(self, table: Any) -> Any:
        if self.is_postgres:
            return postgresql.insert(table)
        return sqlite.insert(table)

    async def get_job(self, job_id: uuid.UUID) -> AutomationJob | None:
        return await self.session.get(AutomationJob, job_id, populate_existing=True)

    async def job_for(
        self, user_id: uuid.UUID, job_type: AutomationJobType
    ) -> AutomationJob | None:
        return await self.session.scalar(
            select(AutomationJob)
            .where(AutomationJob.user_id == user_id, AutomationJob.job_type == job_type)
            .execution_options(populate_existing=True)
        )

    async def jobs_for(self, user_id: uuid.UUID) -> list[AutomationJob]:
        rows = await self.session.scalars(
            select(AutomationJob)
            .where(AutomationJob.user_id == user_id)
            .order_by(AutomationJob.priority, AutomationJob.job_type)
            .execution_options(populate_existing=True)
        )
        return list(rows.all())

    async def user_schedule(self, user_id: uuid.UUID) -> UserSchedule:
        tz = ZoneInfo(await user_timezone(self.session, self.settings, user_id))
        row = await self.session.scalar(
            select(PlanningPreferences).where(PlanningPreferences.user_id == user_id)
        )
        if row is not None:
            try:
                return UserSchedule(PlanningPrefs.from_row(row), tz, row.revision + 1)
            except ValueError:
                logger.warning("automation_prefs_invalid", user_id=str(user_id))
                return UserSchedule(PlanningPrefs.defaults(), tz, row.revision + 1)
        profile = await self.session.scalar(
            select(UserProfile).where(UserProfile.user_id == user_id)
        )
        prefs = (
            PlanningPrefs.defaults(profile.workday_start, profile.workday_end)
            if profile is not None
            else PlanningPrefs.defaults()
        )
        return UserSchedule(prefs, tz, 0)

    # --- users and jobs -------------------------------------------------------------------

    async def eligible_users(self, limit: int = MAX_ELIGIBLE_USERS) -> list[uuid.UUID]:
        """Active users with an active Telegram account, a Google integration or planning
        preferences (at most ``limit``)."""
        telegram = exists().where(
            TelegramAccount.user_id == User.id, TelegramAccount.is_active.is_(True)
        )
        google = exists().where(
            Integration.user_id == User.id, Integration.provider == IntegrationProvider.GOOGLE
        )
        prefs = exists().where(PlanningPreferences.user_id == User.id)
        rows = await self.session.scalars(
            select(User.id)
            .where(User.is_active.is_(True), or_(telegram, google, prefs))
            .order_by(User.created_at, User.id)
            .limit(limit)
        )
        return list(rows.all())

    async def ensure_jobs(self, user_id: uuid.UUID) -> list[AutomationJob]:
        """Create missing job rows (ON CONFLICT DO NOTHING), re-derive daily schedules and
        pref-linked ``enabled`` flags when the planning preferences changed, and pull
        ``plan_generation`` forward when a plan has been dirty long enough. Commits."""
        now = self.now()
        sched = await self.user_schedule(user_id)
        existing = {job.job_type: job for job in await self.jobs_for(user_id)}
        missing = [spec for job_type, spec in JOB_SPECS.items() if job_type not in existing]
        if missing:
            rows = []
            for spec in missing:
                first = (
                    now  # interval jobs are due at once
                    if spec.cadence == "interval"
                    else next_run(
                        spec,
                        sched.prefs,
                        sched.tz,
                        after=now,
                        last_completed_key=None,
                        settings=self.settings,
                    )[0]
                )
                rows.append(
                    {
                        "id": uuid.uuid4(),
                        "user_id": user_id,
                        "job_type": spec.job_type,
                        "enabled": spec.enabled_for(sched.prefs),
                        "next_run_at": first,
                        "prefs_revision": sched.revision,
                        "priority": spec.priority,
                        "consecutive_failures": 0,
                    }
                )
            stmt = (
                self._insert(AutomationJob)
                .values(rows)
                .on_conflict_do_nothing(index_elements=["user_id", "job_type"])
            )
            await self.session.execute(stmt)
        for job_type, job in existing.items():
            spec = JOB_SPECS[job_type]
            values: dict[str, Any] = {}
            if job.priority != spec.priority:
                values["priority"] = spec.priority
            if job.prefs_revision != sched.revision:
                values["prefs_revision"] = sched.revision
                if spec.enabled_pref is not None:
                    values["enabled"] = spec.enabled_for(sched.prefs)
                if spec.cadence == "daily":
                    values["next_run_at"] = next_run(
                        spec,
                        sched.prefs,
                        sched.tz,
                        after=now,
                        last_completed_key=job.last_completed_key,
                        settings=self.settings,
                    )[0]
            if values:
                # Only while unleased: a running job recomputes its schedule when it finishes.
                await self.session.execute(
                    update(AutomationJob)
                    .where(
                        AutomationJob.id == job.id,
                        or_(
                            AutomationJob.lease_expires_at.is_(None),
                            AutomationJob.lease_expires_at <= now,
                        ),
                    )
                    .values(**values)
                    .execution_options(synchronize_session=False)
                )
        await self._pull_forward_dirty_plans(user_id, now)
        await self.session.commit()
        return await self.jobs_for(user_id)

    async def _pull_forward_dirty_plans(self, user_id: uuid.UUID, now: datetime) -> None:
        spec = JOB_SPECS[AutomationJobType.PLAN_GENERATION]
        if spec.dirty_after_minutes is None:  # pragma: no cover - catalogue constant
            return
        dirty_since = await self.session.scalar(
            select(func.min(Schedule.dirty_since)).where(
                Schedule.user_id == user_id, Schedule.needs_regeneration.is_(True)
            )
        )
        if dirty_since is None:
            return
        dirty_since = aware(dirty_since)
        if now - dirty_since < timedelta(minutes=spec.dirty_after_minutes):
            return
        # Once per dirty episode: a run that finished after the plan became dirty and left it
        # dirty is not repeated every tick (the daily occurrence still runs).
        await self.session.execute(
            update(AutomationJob)
            .where(
                AutomationJob.user_id == user_id,
                AutomationJob.job_type == AutomationJobType.PLAN_GENERATION,
                AutomationJob.enabled.is_(True),
                AutomationJob.next_run_at > now,
                or_(
                    AutomationJob.last_finished_at.is_(None),
                    AutomationJob.last_finished_at < dirty_since,
                ),
                or_(
                    AutomationJob.lease_expires_at.is_(None),
                    AutomationJob.lease_expires_at <= now,
                ),
            )
            .values(next_run_at=now)
            .execution_options(synchronize_session=False)
        )

    async def set_enabled(
        self, user_id: uuid.UUID, job_type: AutomationJobType, enabled: bool
    ) -> AutomationJob | None:
        """Owner override. Pref-linked jobs are re-derived from the preferences the next
        time they change. Commits."""
        job = await self.job_for(user_id, job_type)
        if job is None:
            return None
        await self.session.execute(
            update(AutomationJob)
            .where(AutomationJob.id == job.id)
            .values(enabled=enabled)
            .execution_options(synchronize_session=False)
        )
        await self.session.commit()
        return await self.get_job(job.id)

    # --- claiming -------------------------------------------------------------------------

    async def claim_next(
        self,
        now: datetime,
        tick_id: uuid.UUID,
        remaining: float,
        exclude: Iterable[uuid.UUID] = (),
    ) -> AutomationJob | None:
        """Lease the most urgent due job whose minimum budget fits ``remaining``. Commits."""
        fitting = [t for t, s in JOB_SPECS.items() if s.min_budget_seconds <= remaining]
        if not fitting:
            return None
        query = select(AutomationJob.id, AutomationJob.job_type).where(
            AutomationJob.enabled.is_(True),
            AutomationJob.next_run_at <= now,
            or_(AutomationJob.lease_expires_at.is_(None), AutomationJob.lease_expires_at <= now),
            AutomationJob.job_type.in_(fitting),
        )
        excluded = list(exclude)
        if excluded:
            query = query.where(AutomationJob.id.not_in(excluded))
        query = query.order_by(
            AutomationJob.priority, AutomationJob.next_run_at, AutomationJob.id
        ).limit(CLAIM_CANDIDATES)
        if self.is_postgres:
            query = query.with_for_update(skip_locked=True)
        candidates = (await self.session.execute(query)).all()
        for job_id, job_type in candidates:
            spec = JOB_SPECS[AutomationJobType(job_type)]
            lease = lease_seconds_for(self.settings, spec, remaining)
            if await self._lease(job_id, tick_id, now, lease, require_due=True):
                await self.session.commit()
                await self._abandon_runs_of(job_id, now)
                return await self.get_job(job_id)
        await self.session.commit()  # releases the candidate row locks
        return None

    async def has_due(self, now: datetime, exclude: Iterable[uuid.UUID] = ()) -> bool:
        """Any due, unleased, enabled job (whatever its budget) not in ``exclude``."""
        query = select(AutomationJob.id).where(
            AutomationJob.enabled.is_(True),
            AutomationJob.next_run_at <= now,
            or_(AutomationJob.lease_expires_at.is_(None), AutomationJob.lease_expires_at <= now),
        )
        excluded = list(exclude)
        if excluded:
            query = query.where(AutomationJob.id.not_in(excluded))
        return (await self.session.scalar(query.limit(1))) is not None

    async def lease_job(
        self,
        job_id: uuid.UUID,
        owner: uuid.UUID,
        now: datetime,
        lease_seconds: float,
        *,
        require_due: bool,
    ) -> AutomationJob | None:
        """Lease one specific job (manual and opportunistic runs). None when it is leased by
        someone else (or, with ``require_due``, not due or disabled). Commits."""
        won = await self._lease(job_id, owner, now, lease_seconds, require_due=require_due)
        await self.session.commit()
        if not won:
            return None
        await self._abandon_runs_of(job_id, now)
        return await self.get_job(job_id)

    async def _lease(
        self,
        job_id: uuid.UUID,
        owner: uuid.UUID,
        now: datetime,
        lease_seconds: float,
        *,
        require_due: bool,
    ) -> bool:
        conditions = [
            AutomationJob.id == job_id,
            or_(AutomationJob.lease_expires_at.is_(None), AutomationJob.lease_expires_at <= now),
        ]
        if require_due:
            conditions += [AutomationJob.enabled.is_(True), AutomationJob.next_run_at <= now]
        result = await self.session.execute(
            update(AutomationJob)
            .where(*conditions)
            .values(
                lease_owner=owner,
                lease_expires_at=now + timedelta(seconds=lease_seconds),
                scheduled_for=AutomationJob.next_run_at,
                last_started_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        return bool(result.rowcount == 1)  # type: ignore[attr-defined]

    async def _abandon_runs_of(self, job_id: uuid.UUID, now: datetime) -> int:
        """The lease is ours now: any run still ``running`` belongs to a dead holder."""
        result = await self.session.execute(
            update(AutomationRun)
            .where(
                AutomationRun.job_id == job_id,
                AutomationRun.status == AutomationRunStatus.RUNNING,
            )
            .values(status=AutomationRunStatus.ABANDONED, finished_at=now, error_code="abandoned")
            .execution_options(synchronize_session=False)
        )
        await self.session.commit()
        count = int(result.rowcount or 0)  # type: ignore[attr-defined]
        if count:
            logger.info("automation_runs_abandoned", job_id=str(job_id), count=count)
        return count

    async def abandon_stalled(self, now: datetime) -> int:
        """Mark ``running`` runs older than the maximum request duration ``abandoned``.
        Commits."""
        result = await self.session.execute(
            update(AutomationRun)
            .where(
                AutomationRun.status == AutomationRunStatus.RUNNING,
                AutomationRun.started_at < now - timedelta(seconds=STALLED_RUN_SECONDS),
            )
            .values(status=AutomationRunStatus.ABANDONED, finished_at=now, error_code="abandoned")
            .execution_options(synchronize_session=False)
        )
        await self.session.commit()
        return int(result.rowcount or 0)  # type: ignore[attr-defined]

    # --- runs -----------------------------------------------------------------------------

    async def start_run(
        self,
        job: AutomationJob,
        *,
        tick_id: uuid.UUID | None,
        trigger: AutomationTrigger,
        scheduled_for: datetime | None,
        run_key: str | None,
        now: datetime,
    ) -> AutomationRun:
        run = AutomationRun(
            job_id=job.id,
            user_id=job.user_id,
            job_type=job.job_type,
            tick_id=tick_id,
            trigger=trigger,
            scheduled_for=scheduled_for,
            run_key=run_key,
            attempt=(job.consecutive_failures or 0) + 1,
            started_at=now,
            status=AutomationRunStatus.RUNNING,
            details={},
        )
        self.session.add(run)
        await self.session.commit()
        return run

    async def finish(
        self,
        job: AutomationJob,
        run: AutomationRun,
        outcome: Outcome,
        now: datetime,
        *,
        owner: uuid.UUID,
        manual: bool = False,
    ) -> bool:
        """Record the run's result, compute the next run and release the lease. The job
        update is conditional on still holding the lease; False when it was lost. Manual
        runs never move the schedule, the failure count or ``last_completed_key``.
        Commits."""
        fields = outcome_fields(outcome)
        await self.session.execute(
            update(AutomationRun)
            .where(AutomationRun.id == run.id, AutomationRun.status == AutomationRunStatus.RUNNING)
            .values(
                finished_at=now,
                status=fields.status,
                items=fields.items,
                error_code=fields.error_code,
                error_summary=fields.error_summary,
                details=fields.details,
            )
            .execution_options(synchronize_session=False)
        )
        values: dict[str, Any] = {
            "last_finished_at": now,
            "last_status": fields.status,
            "last_error": _last_error(fields),
            "lease_owner": None,
            "lease_expires_at": None,
            "scheduled_for": None,
        }
        if fields.status in SUCCESS_STATUSES:
            values["last_success_at"] = now
        if not manual:
            values.update(await self._schedule_after(job, run, fields, now))
        result = await self.session.execute(
            update(AutomationJob)
            .where(AutomationJob.id == job.id, AutomationJob.lease_owner == owner)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        await self.session.commit()
        written = bool(result.rowcount == 1)  # type: ignore[attr-defined]
        if not written:
            logger.info("automation_lease_lost", job_type=str(job.job_type), job_id=str(job.id))
        return written

    async def _schedule_after(
        self, job: AutomationJob, run: AutomationRun, fields: OutcomeFields, now: datetime
    ) -> dict[str, Any]:
        spec = JOB_SPECS[job.job_type]
        if fields.status in FAILURE_STATUSES:
            failures = (job.consecutive_failures or 0) + 1
            delay = retry_delay_seconds(self.settings, failures, fields.retry_after_seconds)
            # A daily job retried past its lateness window is recorded missed when claimed.
            return {"consecutive_failures": failures, "next_run_at": now + timedelta(seconds=delay)}
        values: dict[str, Any] = {"consecutive_failures": 0}
        if (
            spec.cadence == "daily"
            and run.run_key is not None
            and fields.retry_after_seconds is not None
        ):
            # Deferred, not done (e.g. ``skipped/quiet_hours``): keep the day's key open and
            # come back when the handler says, but never later than the next occurrence. If
            # the occurrence is then past its lateness/hard-stop rules, the claim records it
            # missed (``_plan``).
            sched = await self.user_schedule(job.user_id)
            regular = next_run(
                spec,
                sched.prefs,
                sched.tz,
                after=now,
                last_completed_key=run.run_key,
                settings=self.settings,
            )[0]
            retry_at = now + timedelta(seconds=max(fields.retry_after_seconds, 1.0))
            values["next_run_at"] = min(retry_at, regular)
            values["prefs_revision"] = sched.revision
            return values
        completed = job.last_completed_key
        if spec.cadence == "daily" and run.run_key is not None:
            completed = run.run_key
            values["last_completed_key"] = completed
        if spec.cadence == "interval" and fields.retry_after_seconds is not None:
            delay = retry_delay_seconds(self.settings, 1, fields.retry_after_seconds)
            values["next_run_at"] = now + timedelta(seconds=delay)
            return values
        sched = await self.user_schedule(job.user_id)
        values["next_run_at"] = next_run(
            spec,
            sched.prefs,
            sched.tz,
            after=now,
            last_completed_key=completed,
            settings=self.settings,
        )[0]
        values["prefs_revision"] = sched.revision
        return values

    async def record_missed(
        self,
        job: AutomationJob,
        *,
        owner: uuid.UUID,
        tick_id: uuid.UUID | None,
        trigger: AutomationTrigger,
        occurrence: datetime,
        run_key: str,
        now: datetime,
    ) -> AutomationRun:
        """A daily occurrence too late to run: a ``skipped``/``missed`` run, the key marked
        handled and the job moved to its next occurrence. Commits."""
        run = AutomationRun(
            job_id=job.id,
            user_id=job.user_id,
            job_type=job.job_type,
            tick_id=tick_id,
            trigger=trigger,
            scheduled_for=occurrence,
            run_key=run_key,
            attempt=(job.consecutive_failures or 0) + 1,
            started_at=now,
            finished_at=now,
            status=AutomationRunStatus.SKIPPED,
            error_code="missed",
            details={},
        )
        self.session.add(run)
        sched = await self.user_schedule(job.user_id)
        upcoming = next_run(
            JOB_SPECS[job.job_type],
            sched.prefs,
            sched.tz,
            after=now,
            last_completed_key=run_key,
            settings=self.settings,
        )[0]
        await self.session.execute(
            update(AutomationJob)
            .where(AutomationJob.id == job.id, AutomationJob.lease_owner == owner)
            .values(
                last_finished_at=now,
                last_status=AutomationRunStatus.SKIPPED,
                last_error="missed",
                last_completed_key=run_key,
                next_run_at=upcoming,
                prefs_revision=sched.revision,
                lease_owner=None,
                lease_expires_at=None,
                scheduled_for=None,
            )
            .execution_options(synchronize_session=False)
        )
        await self.session.commit()
        return run

    async def release_unmet(
        self, job: AutomationJob, *, owner: uuid.UUID, reason: str, now: datetime
    ) -> None:
        """A precondition does not hold (e.g. Google not connected): push the job to its next
        interval without a history row. Commits."""
        sched = await self.user_schedule(job.user_id)
        upcoming = next_run(
            JOB_SPECS[job.job_type],
            sched.prefs,
            sched.tz,
            after=now,
            last_completed_key=job.last_completed_key,
            settings=self.settings,
        )[0]
        await self.session.execute(
            update(AutomationJob)
            .where(AutomationJob.id == job.id, AutomationJob.lease_owner == owner)
            .values(
                last_status=AutomationRunStatus.SKIPPED,
                last_error=f"precondition:{reason}"[:ERROR_SUMMARY_LIMIT],
                next_run_at=upcoming,
                lease_owner=None,
                lease_expires_at=None,
                scheduled_for=None,
            )
            .execution_options(synchronize_session=False)
        )
        await self.session.commit()

    async def precondition_unmet(self, spec: JobSpec, user_id: uuid.UUID) -> str | None:
        """The name of the unmet precondition, or None."""
        if spec.precondition == "weather_location":
            return None if self.settings.weather_default_location else "weather_location"
        if spec.precondition == "google_connected":
            connected = await self.session.scalar(
                select(Integration.id)
                .where(
                    Integration.user_id == user_id,
                    Integration.provider == IntegrationProvider.GOOGLE,
                    Integration.status == IntegrationStatus.CONNECTED,
                )
                .limit(1)
            )
            return None if connected is not None else "google_connected"
        return None

    async def get_run(self, run_id: uuid.UUID) -> AutomationRun | None:
        return await self.session.get(AutomationRun, run_id, populate_existing=True)

    async def list_runs(
        self,
        user_id: uuid.UUID,
        *,
        job_type: AutomationJobType | None = None,
        status: AutomationRunStatus | None = None,
        limit: int,
        offset: int,
    ) -> tuple[list[AutomationRun], int]:
        conditions = [AutomationRun.user_id == user_id]
        if job_type is not None:
            conditions.append(AutomationRun.job_type == job_type)
        if status is not None:
            conditions.append(AutomationRun.status == status)
        total = await self.session.scalar(
            select(func.count()).select_from(AutomationRun).where(*conditions)
        )
        rows = await self.session.scalars(
            select(AutomationRun)
            .where(*conditions)
            .order_by(AutomationRun.started_at.desc(), AutomationRun.id)
            .limit(limit)
            .offset(offset)
        )
        return list(rows.all()), int(total or 0)

    async def recent_failures(
        self, user_id: uuid.UUID, *, since: datetime, limit: int = 20
    ) -> list[AutomationRun]:
        rows = await self.session.scalars(
            select(AutomationRun)
            .where(
                AutomationRun.user_id == user_id,
                AutomationRun.status.in_([*FAILURE_STATUSES, AutomationRunStatus.ABANDONED]),
                AutomationRun.started_at >= since,
            )
            .order_by(AutomationRun.started_at.desc(), AutomationRun.id)
            .limit(limit)
        )
        return list(rows.all())

    # --- tick ledger ----------------------------------------------------------------------

    async def ticks_started_since(self, since: datetime) -> int:
        count = await self.session.scalar(
            select(func.count())
            .select_from(AutomationTick)
            .where(
                AutomationTick.started_at > since,
                AutomationTick.status.in_(WORKING_TICK_STATUSES),
            )
        )
        return int(count or 0)

    async def begin_tick(
        self,
        trigger: AutomationTrigger,
        external_execution_id: str | None,
        now: datetime,
    ) -> tuple[uuid.UUID | None, str]:
        """Throttle, then record the tick. Returns ``(tick_id, "running")``,
        ``(tick_id, "throttled")`` or ``(None, "duplicate")``. Commits.

        On PostgreSQL the count and the insert run under a transaction-scoped advisory lock,
        so concurrent deliveries cannot all pass the throttle (the lock is released by the
        commit or rollback below). SQLite (tests) serializes writers itself."""
        limit = self.settings.automation_max_ticks_per_minute
        if self.is_postgres:
            await self.session.execute(select(func.pg_advisory_xact_lock(TICK_THROTTLE_LOCK_KEY)))
        if await self.ticks_started_since(now - THROTTLE_WINDOW) >= limit:
            # The ce-id is not stored: a throttled delivery must not block a later one.
            throttled = AutomationTick(
                id=uuid.uuid4(),
                trigger=trigger,
                started_at=now,
                finished_at=now,
                status="throttled",
            )
            self.session.add(throttled)
            await self.session.commit()
            return throttled.id, "throttled"
        tick = AutomationTick(
            id=uuid.uuid4(),
            trigger=trigger,
            external_execution_id=external_execution_id,
            started_at=now,
            status="running",
        )
        self.session.add(tick)
        try:
            await self.session.commit()
        except IntegrityError:
            await self.session.rollback()
            return None, "duplicate"
        return tick.id, "running"

    async def finish_tick(
        self,
        tick_id: uuid.UUID,
        *,
        now: datetime,
        claimed: int,
        succeeded: int,
        failed: int,
        budget_exhausted: bool,
    ) -> None:
        await self.session.execute(
            update(AutomationTick)
            .where(AutomationTick.id == tick_id)
            .values(
                status="finished",
                finished_at=now,
                jobs_claimed=claimed,
                jobs_succeeded=succeeded,
                jobs_failed=failed,
                budget_exhausted=budget_exhausted,
            )
            .execution_options(synchronize_session=False)
        )
        await self.session.commit()

    async def health(self) -> AutomationHealth:
        now = self.now()
        last = (
            await self.session.execute(
                select(AutomationTick.started_at, AutomationTick.trigger)
                .where(AutomationTick.status.in_(WORKING_TICK_STATUSES))
                .order_by(AutomationTick.started_at.desc())
                .limit(1)
            )
        ).first()
        starts = list(
            (
                await self.session.scalars(
                    select(AutomationTick.started_at).where(
                        AutomationTick.started_at >= now - timedelta(hours=24),
                        AutomationTick.status.in_(WORKING_TICK_STATUSES),
                    )
                )
            ).all()
        )
        return AutomationHealth(
            enabled=self.settings.automation_enabled,
            cron_secret_configured=self.settings.cron_secret_ok,
            pinger_secret_configured=self.settings.pinger_secret_ok,
            last_tick_at=aware(last[0]) if last is not None else None,
            last_tick_trigger=AutomationTrigger(last[1]) if last is not None else None,
            ticks_last_24h=len(starts),
            p90_gap_minutes=p90_gap_minutes(starts),
        )


def _last_error(fields: OutcomeFields) -> str | None:
    if fields.error_code is None and fields.error_summary is None:
        return None
    text = fields.error_code or ""
    if fields.error_summary:
        text = f"{text}: {fields.error_summary}" if text else fields.error_summary
    return redact_text(text, max_length=ERROR_SUMMARY_LIMIT)

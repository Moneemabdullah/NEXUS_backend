"""Pure scheduling arithmetic for automation jobs (no I/O).

Daily jobs run at a local wall time in the user's timezone; their ``run_key`` is the local
ISO date of the occurrence. A late tick runs the latest due occurrence once (never two
occurrences); an occurrence later than the job's lateness rule is recorded as missed.
Interval jobs run ``interval`` minutes after the previous run and never backfill.

Local times that do not exist (a DST gap) are normalised with a UTC round trip; ambiguous
local times use the first occurrence (``fold=0``).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from app.automation.registry import JobSpec
    from app.core.config import Settings
    from app.domain.contracts import PlanningPrefs


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def run_key_for(local_day: date) -> str:
    return local_day.isoformat()


def local_date(moment: datetime, tz: ZoneInfo) -> date:
    return _aware(moment).astimezone(tz).date()


def occurrence_at(spec: JobSpec, prefs: PlanningPrefs, tz: ZoneInfo, local_day: date) -> datetime:
    """UTC instant of a daily job's occurrence on ``local_day``."""
    wall = datetime.combine(local_day, spec.local_time(prefs), tzinfo=tz)
    return wall.astimezone(UTC)


def next_run(
    spec: JobSpec,
    prefs: PlanningPrefs,
    tz: ZoneInfo,
    *,
    after: datetime,
    last_completed_key: str | None,
    settings: Settings | None = None,
) -> tuple[datetime, str | None]:
    """The next run strictly after ``after`` and its ``run_key``.

    Daily: the first occurrence later than ``after`` whose key is not ``last_completed_key``
    (a job already completed today moves to tomorrow). Interval: ``after + interval``.
    """
    after = _aware(after)
    if spec.cadence == "interval":
        return after + timedelta(minutes=spec.interval(settings)), None
    start = local_date(after, tz) - timedelta(days=1)
    for offset in range(4):
        day = start + timedelta(days=offset)
        moment = occurrence_at(spec, prefs, tz, day)
        if moment > after and run_key_for(day) != last_completed_key:
            return moment, run_key_for(day)
    raise AssertionError("unreachable: an occurrence exists within three days")  # pragma: no cover


def current_occurrence(
    spec: JobSpec, prefs: PlanningPrefs, tz: ZoneInfo, now: datetime
) -> tuple[datetime, str]:
    """The latest occurrence of a daily job at or before ``now`` and its key."""
    now = _aware(now)
    today = local_date(now, tz)
    for day in (today + timedelta(days=1), today, today - timedelta(days=1)):
        moment = occurrence_at(spec, prefs, tz, day)
        if moment <= now:
            return moment, run_key_for(day)
    day = today - timedelta(days=2)  # pragma: no cover - only for extreme DST edge cases
    return occurrence_at(spec, prefs, tz, day), run_key_for(day)  # pragma: no cover


def is_missed(spec: JobSpec, tz: ZoneInfo, occurrence: datetime, now: datetime) -> bool:
    """True when a daily occurrence is too late to run (PLAN6 E.1 lateness rules)."""
    occurrence, now = _aware(occurrence), _aware(now)
    if spec.max_lateness_minutes is not None and now - occurrence > timedelta(
        minutes=spec.max_lateness_minutes
    ):
        return True
    if spec.hard_stop_next_day is not None:
        next_day = local_date(occurrence, tz) + timedelta(days=1)
        stop = datetime.combine(next_day, spec.hard_stop_next_day, tzinfo=tz).astimezone(UTC)
        if now >= stop:
            return True
    return False


def retry_delay_seconds(
    settings: Settings, consecutive_failures: int, retry_after_seconds: float | None = None
) -> float:
    """Exponential backoff: ``base * 2^(n-1)`` capped at the maximum. A handler-provided
    ``retry_after_seconds`` wins (bounded to [1 s, the maximum])."""
    cap = settings.automation_retry_max_seconds
    if retry_after_seconds is not None:
        return min(max(retry_after_seconds, 1.0), cap)
    exponent = max(consecutive_failures - 1, 0)
    base = settings.automation_retry_base_seconds
    # Avoid overflow for large exponents.
    if exponent > 30:
        return cap
    return float(min(base * 2**exponent, cap))

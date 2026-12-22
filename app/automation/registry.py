"""The automation job catalogue (PLAN6 E.1).

Each job type has one ``JobSpec``: its cadence, priority (lower runs first), the minimum
tick budget it needs, its lateness rule and the dotted path of its handler. Handlers live in
the packages that own the feature and are imported lazily, so a tick only imports what it
runs (cold starts stay small) and an unfinished handler (a stub returning ``skipped`` /
``not_implemented``) never breaks the runner.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import time
from typing import TYPE_CHECKING, Literal, cast

from app.models.enums import AutomationJobType

if TYPE_CHECKING:
    from app.core.config import Settings
    from app.domain.contracts import JobHandler, PlanningPrefs

Cadence = Literal["interval", "daily"]
# A precondition checked by the runner before calling the handler: when it does not hold,
# the job is pushed to its next run without a history row (no noise for unused features).
Precondition = Literal["google_connected", "weather_location"]


@dataclass(frozen=True, slots=True)
class JobSpec:
    job_type: AutomationJobType
    handler: str  # "package.module:function"
    priority: int
    min_budget_seconds: float
    # Upper bound of one run (the tick budget bounds it further).
    max_seconds: float
    cadence: Cadence
    # interval jobs: minutes between runs (``interval_from_settings`` wins when set).
    interval_minutes: int | None = None
    interval_from_settings: Callable[[Settings], int] | None = None
    # daily jobs: the local wall time, fixed or read from the planning preferences.
    daily_time: time | None = None
    daily_time_pref: str | None = None
    # daily jobs: an occurrence later than this is recorded ``skipped``/``missed``.
    max_lateness_minutes: int | None = None
    # daily jobs: also missed once local time passes this on the following day.
    hard_stop_next_day: time | None = None
    # PlanningPrefs boolean that enables the job (re-applied when the prefs revision changes).
    enabled_pref: str | None = None
    precondition: Precondition | None = None
    # plan_generation: also due when a plan has been dirty for this long.
    dirty_after_minutes: int | None = None

    def local_time(self, prefs: PlanningPrefs) -> time:
        if self.daily_time_pref is not None:
            return cast(time, getattr(prefs, self.daily_time_pref))
        if self.daily_time is None:  # pragma: no cover - guarded by the catalogue test
            raise ValueError(f"{self.job_type} has no daily time")
        return self.daily_time

    def interval(self, settings: Settings | None) -> int:
        if self.interval_from_settings is not None and settings is not None:
            return self.interval_from_settings(settings)
        if self.interval_minutes is None:  # pragma: no cover - guarded by the catalogue test
            raise ValueError(f"{self.job_type} has no interval")
        return self.interval_minutes

    def enabled_for(self, prefs: PlanningPrefs) -> bool:
        if self.enabled_pref is None:
            return True
        return bool(getattr(prefs, self.enabled_pref))


J = AutomationJobType

JOB_SPECS: Mapping[AutomationJobType, JobSpec] = {
    J.REMINDER_DISPATCH: JobSpec(
        J.REMINDER_DISPATCH,
        "app.reminders.jobs:run",
        priority=10,
        min_budget_seconds=5,
        max_seconds=20,
        cadence="interval",
        interval_minutes=1,  # every tick
    ),
    J.GOOGLE_SYNC: JobSpec(
        J.GOOGLE_SYNC,
        "app.monitoring.jobs:run_google_sync",
        priority=20,
        min_budget_seconds=20,
        max_seconds=120,
        cadence="interval",
        interval_minutes=30,
        interval_from_settings=lambda s: s.google_sync_stale_minutes,
        precondition="google_connected",
    ),
    J.MORNING_BRIEFING: JobSpec(
        J.MORNING_BRIEFING,
        "app.briefings.jobs:run_morning",
        priority=30,
        min_budget_seconds=15,
        max_seconds=60,
        cadence="daily",
        daily_time_pref="morning_briefing_time",
        max_lateness_minutes=180,
        enabled_pref="morning_briefing_enabled",
    ),
    J.EVENING_CHECKIN: JobSpec(
        J.EVENING_CHECKIN,
        "app.briefings.jobs:run_checkin",
        priority=30,
        min_budget_seconds=10,
        max_seconds=30,
        cadence="daily",
        daily_time_pref="evening_checkin_time",
        max_lateness_minutes=180,
        hard_stop_next_day=time(2, 0),
        enabled_pref="evening_checkin_enabled",
    ),
    J.PLAN_GENERATION: JobSpec(
        J.PLAN_GENERATION,
        "app.planning.jobs:run",
        priority=40,
        min_budget_seconds=8,
        max_seconds=30,
        cadence="daily",
        daily_time=time(5, 0),
        max_lateness_minutes=24 * 60,
        dirty_after_minutes=5,
    ),
    J.MONITOR: JobSpec(
        J.MONITOR,
        "app.monitoring.jobs:run_scan",
        priority=50,
        min_budget_seconds=8,
        max_seconds=30,
        cadence="interval",
        interval_minutes=60,
        enabled_pref="monitoring_enabled",
    ),
    J.WEATHER_REFRESH: JobSpec(
        J.WEATHER_REFRESH,
        "app.monitoring.jobs:run_weather",
        priority=60,
        min_budget_seconds=10,
        max_seconds=30,
        cadence="interval",
        interval_minutes=180,
        precondition="weather_location",
    ),
    J.DAILY_REPORT: JobSpec(
        J.DAILY_REPORT,
        "app.briefings.jobs:run_report",
        priority=70,
        min_budget_seconds=8,
        max_seconds=30,
        cadence="daily",
        daily_time_pref="daily_report_time",
        max_lateness_minutes=18 * 60,
    ),
    J.TASK_MAINTENANCE: JobSpec(
        J.TASK_MAINTENANCE,
        "app.tasks.jobs:run",
        priority=80,
        min_budget_seconds=8,
        max_seconds=30,
        cadence="daily",
        daily_time=time(4, 0),
        max_lateness_minutes=24 * 60,
    ),
    J.HOUSEKEEPING: JobSpec(
        J.HOUSEKEEPING,
        "app.automation.housekeeping:run",
        priority=90,
        min_budget_seconds=5,
        max_seconds=30,
        cadence="daily",
        daily_time=time(3, 30),
        max_lateness_minutes=24 * 60,
    ),
}


class HandlerUnavailableError(Exception):
    """The handler path does not resolve to a callable (a wiring bug, not a job failure)."""


def load_handler(spec: JobSpec) -> JobHandler:
    """Import ``module:function`` lazily. Raises ``HandlerUnavailableError``."""
    module_name, _, attr = spec.handler.partition(":")
    try:
        module = importlib.import_module(module_name)
        handler = getattr(module, attr)
    except (ImportError, AttributeError) as exc:
        raise HandlerUnavailableError(spec.handler) from exc
    if not callable(handler):
        raise HandlerUnavailableError(spec.handler)
    return cast("JobHandler", handler)

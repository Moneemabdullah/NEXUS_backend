"""Phase 6 contracts shared across packages.

Plain frozen dataclasses (``slots=True``) carry data between services; Pydantic models are
used only for the shapes stored in JSON columns (planning preference windows, the daily
report content), so those are validated on the way in and out.

Nothing here does I/O. Times: ``datetime`` values are timezone-aware UTC unless a name says
``local``; ``time`` values are local wall times in the user's timezone.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from app.models.enums import (
    AutomationTrigger,
    ChangeImportance,
    ChangeKind,
    ChangeSource,
    DataSource,
    PlanBlockKind,
    PlanBlockStatus,
    Priority,
    ReminderKind,
    ReminderOrigin,
    ReminderTargetType,
    TaskCategory,
    TaskKind,
    TaskStatus,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.core.config import Settings
    from app.models.planning import PlanningPreferences
    from app.models.reminders import Reminder
    from app.models.task import Task
    from app.telegram.api import BotApi

ALL_WEEKDAYS: tuple[int, ...] = (0, 1, 2, 3, 4, 5, 6)  # 0 = Monday (Python weekday())
MAX_WINDOW_LABEL = 60

# --- JSON column shapes (planning_preferences) -------------------------------------------------


class TimeWindowJSON(BaseModel):
    """A recurring local window: a break or personal time, e.g. lunch 13:00-14:00."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    start: time
    end: time
    label: str | None = Field(default=None, max_length=MAX_WINDOW_LABEL)
    weekdays: list[int] = Field(
        default_factory=lambda: list(ALL_WEEKDAYS),
        max_length=7,
        description="Days the window applies: 0=Monday … 6=Sunday (default: every day).",
    )

    @field_validator("weekdays")
    @classmethod
    def _valid_weekdays(cls, value: list[int]) -> list[int]:
        if any(d < 0 or d > 6 for d in value):
            raise ValueError("weekdays must be 0 (Monday) .. 6 (Sunday)")
        return sorted(set(value))

    @model_validator(mode="after")
    def _ordered(self) -> TimeWindowJSON:
        if self.end <= self.start:
            raise ValueError("end must be after start (windows cannot cross midnight)")
        return self


class DayOverrideJSON(BaseModel):
    """The focus window of one weekday, replacing focus_start/focus_end."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    start: time
    end: time

    @model_validator(mode="after")
    def _ordered(self) -> DayOverrideJSON:
        if self.end <= self.start:
            raise ValueError("end must be after start")
        return self


def parse_weekday_overrides(raw: Mapping[str, Any] | None) -> dict[int, DayOverrideJSON | None]:
    """``{"<0-6>": {"start": "HH:MM", "end": "HH:MM"} | null}`` -> ``{weekday: override}``.
    ``None`` for a weekday means "no planning that day". Raises ``ValueError``."""
    result: dict[int, DayOverrideJSON | None] = {}
    for key, value in (raw or {}).items():
        if key not in {str(d) for d in ALL_WEEKDAYS}:
            raise ValueError(f"weekday override key must be '0'..'6', got {key!r}")
        try:
            result[int(key)] = None if value is None else DayOverrideJSON.model_validate(value)
        except ValidationError as exc:
            raise ValueError(
                f"invalid override for weekday {key}: {exc.errors()[0]['msg']}"
            ) from None
    return result


def weekday_overrides_json(overrides: Mapping[int, DayOverrideJSON | None]) -> dict[str, Any]:
    """Inverse of ``parse_weekday_overrides`` (times as "HH:MM")."""
    return {
        str(day): None
        if value is None
        else {"start": value.start.strftime("%H:%M"), "end": value.end.strftime("%H:%M")}
        for day, value in sorted(overrides.items())
    }


def windows_json(windows: tuple[TimeWindowJSON, ...]) -> list[dict[str, Any]]:
    """Breaks / personal time as stored in JSON (times as "HH:MM")."""
    return [
        {
            "start": w.start.strftime("%H:%M"),
            "end": w.end.strftime("%H:%M"),
            "label": w.label,
            "weekdays": list(w.weekdays),
        }
        for w in windows
    ]


DEFAULT_LUNCH = TimeWindowJSON(start=time(13, 0), end=time(14, 0), label="Lunch")

# --- planning ------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PlanningPrefs:
    """Typed view of a ``planning_preferences`` row (or the defaults when there is none)."""

    focus_start: time = time(9, 0)
    focus_end: time = time(21, 0)
    weekday_overrides: Mapping[int, DayOverrideJSON | None] = field(default_factory=dict)
    wake_time: time = time(7, 0)
    sleep_time: time = time(23, 30)
    breaks: tuple[TimeWindowJSON, ...] = (DEFAULT_LUNCH,)
    personal_time: tuple[TimeWindowJSON, ...] = ()
    buffer_minutes: int = 10
    break_minutes: int = 15
    max_continuous_focus_minutes: int = 90
    min_block_minutes: int = 30
    max_block_minutes: int = 90
    max_focus_minutes_per_day: int = 360
    max_task_minutes_per_day: int = 180
    max_utilization_percent: int = 75
    planning_horizon_days: int = 7
    default_task_minutes: int = 60
    exam_prep_default_minutes: int = 360
    exam_prep_lead_days: int = 5
    exam_prep_exclude_exam_day: bool = True
    morning_briefing_enabled: bool = True
    morning_briefing_time: time = time(7, 30)
    evening_checkin_enabled: bool = True
    evening_checkin_time: time = time(21, 0)
    checkin_only_when_items: bool = True
    daily_report_time: time = time(23, 30)
    daily_report_telegram: bool = False
    monitoring_enabled: bool = True
    monitoring_min_importance: ChangeImportance = ChangeImportance.NORMAL
    quiet_hours_start: time = time(23, 0)
    quiet_hours_end: time = time(7, 0)
    max_proactive_per_day: int = 12
    auto_track_classroom_assignments: bool = True
    revision: int = 0

    @classmethod
    def defaults(
        cls, workday_start: time | None = None, workday_end: time | None = None
    ) -> PlanningPrefs:
        """Code defaults. The profile's workday seeds the focus window when it is valid."""
        prefs = cls()
        if workday_start is not None and workday_end is not None and workday_end > workday_start:
            prefs = replace(prefs, focus_start=workday_start, focus_end=workday_end)
        return prefs

    @classmethod
    def from_row(cls, row: PlanningPreferences) -> PlanningPrefs:
        """Typed copy of a stored row; JSON columns are validated (``ValueError`` if bad)."""
        return cls(
            focus_start=row.focus_start,
            focus_end=row.focus_end,
            weekday_overrides=parse_weekday_overrides(row.weekday_overrides),
            wake_time=row.wake_time,
            sleep_time=row.sleep_time,
            breaks=tuple(TimeWindowJSON.model_validate(w) for w in row.breaks or []),
            personal_time=tuple(TimeWindowJSON.model_validate(w) for w in row.personal_time or []),
            buffer_minutes=row.buffer_minutes,
            break_minutes=row.break_minutes,
            max_continuous_focus_minutes=row.max_continuous_focus_minutes,
            min_block_minutes=row.min_block_minutes,
            max_block_minutes=row.max_block_minutes,
            max_focus_minutes_per_day=row.max_focus_minutes_per_day,
            max_task_minutes_per_day=row.max_task_minutes_per_day,
            max_utilization_percent=row.max_utilization_percent,
            planning_horizon_days=row.planning_horizon_days,
            default_task_minutes=row.default_task_minutes,
            exam_prep_default_minutes=row.exam_prep_default_minutes,
            exam_prep_lead_days=row.exam_prep_lead_days,
            exam_prep_exclude_exam_day=row.exam_prep_exclude_exam_day,
            morning_briefing_enabled=row.morning_briefing_enabled,
            morning_briefing_time=row.morning_briefing_time,
            evening_checkin_enabled=row.evening_checkin_enabled,
            evening_checkin_time=row.evening_checkin_time,
            checkin_only_when_items=row.checkin_only_when_items,
            daily_report_time=row.daily_report_time,
            daily_report_telegram=row.daily_report_telegram,
            monitoring_enabled=row.monitoring_enabled,
            monitoring_min_importance=ChangeImportance(row.monitoring_min_importance),
            quiet_hours_start=row.quiet_hours_start,
            quiet_hours_end=row.quiet_hours_end,
            max_proactive_per_day=row.max_proactive_per_day,
            auto_track_classroom_assignments=row.auto_track_classroom_assignments,
            revision=row.revision,
        )


BusyKind = Literal[
    "calendar_event", "class_slot", "schedule_item", "personal_time", "break", "plan_block"
]


@dataclass(frozen=True, slots=True)
class Interval:
    """A busy span. ``fixed`` intervals are commitments the planner never moves."""

    start: datetime
    end: datetime
    kind: BusyKind
    fixed: bool
    ref_type: str | None = None
    ref_id: uuid.UUID | None = None
    label: str | None = None

    def padded(self, minutes: int) -> Interval:
        """The same interval widened by ``minutes`` on both sides (planning buffers)."""
        delta = timedelta(minutes=minutes)
        return replace(self, start=self.start - delta, end=self.end + delta)

    def overlaps(self, start: datetime, end: datetime) -> bool:
        """True when [self.start, self.end) and [start, end) intersect (touching is not)."""
        return self.start < end and start < self.end


@dataclass(frozen=True, slots=True)
class TaskCandidate:
    """A pending, non-template task as the planner sees it."""

    id: uuid.UUID
    title: str
    kind: TaskKind
    category: TaskCategory | None
    priority: Priority
    status: TaskStatus
    due_at: datetime | None
    due_has_time: bool
    not_before: datetime | None
    remaining_minutes: int
    estimate_assumed: bool
    depends_on: tuple[uuid.UUID, ...]
    schedule_item_id: uuid.UUID | None
    exam_at: datetime | None
    reschedule_count: int
    created_at: datetime


@dataclass(frozen=True, slots=True)
class ExistingBlock:
    id: uuid.UUID
    task_id: uuid.UUID | None
    kind: PlanBlockKind
    status: PlanBlockStatus
    starts_at: datetime
    ends_at: datetime
    pinned: bool


@dataclass(frozen=True, slots=True)
class PriorityHint:
    """A model-suggested tie-breaker inside a deadline band; never overrides constraints."""

    task_id: uuid.UUID
    boost: Literal[-1, 0, 1]
    reason: str


@dataclass(frozen=True, slots=True)
class PlanningInputs:
    user_id: uuid.UUID
    timezone: str
    now: datetime
    start_date: date
    days: int
    prefs: PlanningPrefs
    busy: tuple[Interval, ...]
    tasks: tuple[TaskCandidate, ...]
    existing_blocks: tuple[ExistingBlock, ...]
    capacity_overrides: Mapping[date, int]
    hints: tuple[PriorityHint, ...]
    force_reshuffle: bool = False


@dataclass(frozen=True, slots=True)
class PlannedBlock:
    kind: PlanBlockKind
    task_id: uuid.UUID | None
    starts_at: datetime
    ends_at: datetime
    minutes: int
    reason_codes: tuple[str, ...]
    kept_block_id: uuid.UUID | None = None
    moved_from: datetime | None = None


@dataclass(frozen=True, slots=True)
class DayLoad:
    date: date
    free_minutes: int
    capacity_minutes: int
    fixed_minutes: int
    planned_minutes: int
    demand_due_minutes: int
    overload_minutes: int


UnscheduledReason = Literal[
    "dependency_unmet",
    "dependency_cycle",
    "no_capacity_before_due",
    "no_free_window",
    "past_due",
    "blocked",
    "beyond_horizon",
]


@dataclass(frozen=True, slots=True)
class Unscheduled:
    task_id: uuid.UUID
    minutes: int
    reason: UnscheduledReason


@dataclass(frozen=True, slots=True)
class PlanWarning:
    """A code such as overloaded, deadline_risk, pinned_conflict, too_many_tasks, blocked."""

    code: str
    date: date | None = None
    task_id: uuid.UUID | None = None
    detail: Mapping[str, int | str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PlanResult:
    days: tuple[date, ...]
    blocks: tuple[PlannedBlock, ...]
    loads: tuple[DayLoad, ...]
    unscheduled: tuple[Unscheduled, ...]
    warnings: tuple[PlanWarning, ...]
    # Suggestions the user must confirm (extend a due date, unpin, drop a low-priority task).
    requires_confirmation: tuple[PlanWarning, ...]
    inputs_hash: str


PlanTrigger = Literal["manual", "agent", "morning", "checkin", "dirty", "api"]


@dataclass(frozen=True, slots=True)
class PlanOutcome:
    plan_ids: tuple[uuid.UUID, ...]
    result: PlanResult
    changed: bool
    moved_block_ids: tuple[uuid.UUID, ...]


# --- reminders -----------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TargetRef:
    """What a reminder is about. ``id`` is None only for custom reminders;
    ``occurrence_date`` is the local date of a class_slot meeting."""

    type: ReminderTargetType
    id: uuid.UUID | None
    occurrence_date: date | None = None


@dataclass(frozen=True, slots=True)
class ReminderSpec:
    """Either ``offsets_minutes`` (before the target) or an absolute ``remind_at``."""

    target: TargetRef
    kind: ReminderKind
    offsets_minutes: tuple[int, ...] = ()
    remind_at: datetime | None = None
    title: str | None = None
    recurrence_rule: str | None = None
    origin: ReminderOrigin = ReminderOrigin.USER


DeliveryLabel = Literal[
    "telegram_scheduled", "google_popup", "in_app_only", "automation_not_configured"
]


@dataclass(frozen=True, slots=True)
class ReminderOutcome:
    reminders: tuple[Reminder, ...]
    # Ids of reminders that already existed (same dedupe key).
    duplicates: tuple[uuid.UUID, ...]
    delivery: DeliveryLabel
    expected_delay_minutes: int | None


@dataclass(frozen=True, slots=True)
class DispatchResult:
    materialized: int
    sent: int
    failed: int
    expired: int
    skipped: int
    retried: int


# --- tasks and check-in --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TaskCreate:
    title: str
    description: str | None = None
    kind: TaskKind = TaskKind.TASK
    category: TaskCategory | None = None
    priority: Priority = Priority.MEDIUM
    due_at: datetime | None = None
    estimated_minutes: int | None = None
    not_before: datetime | None = None
    project_id: uuid.UUID | None = None
    parent_task_id: uuid.UUID | None = None
    schedule_item_id: uuid.UUID | None = None
    external_record_id: uuid.UUID | None = None
    recurrence_rule: str | None = None
    depends_on: tuple[uuid.UUID, ...] = ()
    source: DataSource = DataSource.MANUAL


@dataclass(frozen=True, slots=True)
class TaskCreateResult:
    task: Task
    # False when an existing task with the same dedupe key was returned.
    created: bool


@dataclass(frozen=True, slots=True)
class StepSpec:
    title: str
    estimated_minutes: int | None = None


CheckinOutcome = Literal["done", "partial", "not_done"]


@dataclass(frozen=True, slots=True)
class CheckinItem:
    """One reported outcome: by numbered ``ref`` of the latest check-in/briefing, or by an
    explicit task or block id."""

    outcome: CheckinOutcome
    ref: int | None = None
    task_id: uuid.UUID | None = None
    block_id: uuid.UUID | None = None
    progress_percent: int | None = None
    minutes_spent: int | None = None


@dataclass(frozen=True, slots=True)
class CheckinResult:
    updated_task_ids: tuple[uuid.UUID, ...]
    carried_block_ids: tuple[uuid.UUID, ...]
    plan: PlanOutcome | None
    unresolved_refs: tuple[int, ...]


# --- automation ----------------------------------------------------------------------------------

JobStatus = Literal["succeeded", "partial", "skipped", "failed"]


@dataclass(frozen=True, slots=True)
class JobContext:
    """Everything a job handler may use. ``session`` is the handler's own session; the
    handler commits its own work. ``deadline`` is a ``monotonic()`` value."""

    session: AsyncSession
    settings: Settings
    user_id: uuid.UUID
    bot: BotApi
    now: Callable[[], datetime]
    monotonic: Callable[[], float]
    deadline: float
    trigger: AutomationTrigger
    run_id: uuid.UUID
    scheduled_for: datetime
    run_key: str | None
    force: bool = False

    def remaining(self) -> float:
        """Seconds left before the deadline (never negative)."""
        return max(0.0, self.deadline - self.monotonic())


@dataclass(frozen=True, slots=True)
class JobResult:
    status: JobStatus
    items: int = 0
    error_code: str | None = None
    # Counts, codes and flags only: never titles, bodies or tokens.
    details: Mapping[str, int | str | bool] = field(default_factory=dict)
    retry_after_seconds: float | None = None


JobHandler = Callable[[JobContext], Awaitable[JobResult]]

NOT_IMPLEMENTED_RESULT = JobResult("skipped", error_code="not_implemented")

# --- monitoring and proactive messages -----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ChangeCandidate:
    """A possible ``external_changes`` row before dedupe. ``summary``: title <= 120 chars,
    local times, status, course code; never bodies or descriptions."""

    source: ChangeSource
    entity_type: str
    entity_key: str
    entity_id: uuid.UUID | None
    change_kind: ChangeKind
    fingerprint: str
    importance: ChangeImportance
    summary: Mapping[str, str | int | None]
    occurs_at: datetime | None


ProactiveRefKind = Literal["task", "plan_block", "schedule_item", "event", "reminder"]


@dataclass(frozen=True, slots=True)
class ProactiveRef:
    """Item ``n`` (1-based, as numbered in the message) of a proactive notification."""

    n: int
    kind: ProactiveRefKind
    id: uuid.UUID


# --- daily report content (daily_reports.content) -------------------------------------------------

MAX_REPORT_TITLE = 120


class ReportItemJSON(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref_kind: Literal["task", "plan_block"]
    id: uuid.UUID
    title: str = Field(max_length=MAX_REPORT_TITLE)
    minutes: int = Field(ge=0)


class ReportDeadlineJSON(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref_kind: Literal["task", "deadline", "schedule_item"]
    id: uuid.UUID
    title: str = Field(max_length=MAX_REPORT_TITLE)
    due_at: datetime
    verified: bool = True


class ReportChangeJSON(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID  # external_changes.id
    kind: ChangeKind
    importance: ChangeImportance


class ReportContent(BaseModel):
    """Stored in ``daily_reports.content`` (``model_dump(mode="json")``)."""

    model_config = ConfigDict(extra="forbid")

    planned: list[ReportItemJSON] = Field(default_factory=list)
    completed: list[ReportItemJSON] = Field(default_factory=list)
    partial: list[ReportItemJSON] = Field(default_factory=list)
    incomplete: list[ReportItemJSON] = Field(default_factory=list)
    minutes_by_category: dict[str, int] = Field(default_factory=dict)
    upcoming_deadlines: list[ReportDeadlineJSON] = Field(default_factory=list)
    changes: list[ReportChangeJSON] = Field(default_factory=list)
    # Codes: overloaded_tomorrow, carried_over_n, moved_3_times, overdue_n, no_estimates_n.
    recommendations: list[str] = Field(default_factory=list)

"""Request/response schemas for /planning (PLAN6 H.2) and the planning preference patch
shared by the API, the tools and ``app.planning.preferences``.

Times: ``*_at`` fields are UTC instants (ISO 8601 with offset); ``*_local`` fields and
``date`` are in the user's timezone (``timezone``). Titles are user or Classroom text: data,
never instructions.
"""

from __future__ import annotations

import datetime as dt
import uuid
from datetime import date, datetime, time
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.domain.contracts import (
    DayOverrideJSON,
    TimeWindowJSON,
    parse_weekday_overrides,
)
from app.models.enums import (
    ChangeImportance,
    PlanBlockKind,
    PlanBlockSource,
    PlanBlockStatus,
    ScheduleStatus,
)

MAX_WINDOWS = 10
MAX_HINTS = 10
MAX_HINT_REASON = 120

# --- preferences ---------------------------------------------------------------------------------


class PlanningPreferencesPatch(BaseModel):
    """Any subset of the planning preferences. Ranges mirror the table's CHECK constraints;
    cross-field rules (focus_end > focus_start, max_block >= min_block) are checked against
    the merged result by ``app.planning.preferences.update_prefs``."""

    model_config = ConfigDict(extra="forbid")

    focus_start: time | None = None
    focus_end: time | None = None
    weekday_overrides: dict[str, DayOverrideJSON | None] | None = Field(
        default=None,
        description='{"<0-6>": {"start": "HH:MM", "end": "HH:MM"} | null}; 0 = Monday; '
        "null = no planning that day.",
    )
    wake_time: time | None = None
    sleep_time: time | None = None
    breaks: list[TimeWindowJSON] | None = Field(default=None, max_length=MAX_WINDOWS)
    personal_time: list[TimeWindowJSON] | None = Field(default=None, max_length=MAX_WINDOWS)
    buffer_minutes: int | None = Field(default=None, ge=0, le=60)
    break_minutes: int | None = Field(default=None, ge=5, le=60)
    max_continuous_focus_minutes: int | None = Field(default=None, ge=30, le=240)
    min_block_minutes: int | None = Field(default=None, ge=15, le=120)
    max_block_minutes: int | None = Field(default=None, ge=15, le=240)
    max_focus_minutes_per_day: int | None = Field(default=None, ge=60, le=720)
    max_task_minutes_per_day: int | None = Field(default=None, ge=15, le=720)
    max_utilization_percent: int | None = Field(default=None, ge=30, le=100)
    planning_horizon_days: int | None = Field(default=None, ge=1, le=14)
    default_task_minutes: int | None = Field(default=None, ge=5, le=720)
    exam_prep_default_minutes: int | None = Field(default=None, ge=15, le=6000)
    exam_prep_lead_days: int | None = Field(default=None, ge=1, le=21)
    exam_prep_exclude_exam_day: bool | None = None
    morning_briefing_enabled: bool | None = None
    morning_briefing_time: time | None = None
    evening_checkin_enabled: bool | None = None
    evening_checkin_time: time | None = None
    checkin_only_when_items: bool | None = None
    daily_report_time: time | None = None
    daily_report_telegram: bool | None = None
    monitoring_enabled: bool | None = None
    monitoring_min_importance: ChangeImportance | None = None
    quiet_hours_start: time | None = None
    quiet_hours_end: time | None = None
    max_proactive_per_day: int | None = Field(default=None, ge=0, le=50)
    auto_track_classroom_assignments: bool | None = None

    @field_validator("weekday_overrides")
    @classmethod
    def _valid_overrides(
        cls, value: dict[str, DayOverrideJSON | None] | None
    ) -> dict[str, DayOverrideJSON | None] | None:
        if value is None:
            return None
        raw = {key: (None if v is None else v.model_dump(mode="json")) for key, v in value.items()}
        parse_weekday_overrides(raw)  # raises ValueError on a bad key
        return value

    @field_validator(
        "focus_start",
        "focus_end",
        "wake_time",
        "sleep_time",
        "morning_briefing_time",
        "evening_checkin_time",
        "daily_report_time",
        "quiet_hours_start",
        "quiet_hours_end",
    )
    @classmethod
    def _naive_minutes(cls, value: time | None) -> time | None:
        if value is None:
            return None
        if value.tzinfo is not None:
            raise ValueError("use a local wall time without an offset")
        return value.replace(second=0, microsecond=0)

    def changes(self) -> dict[str, Any]:
        """Only the fields that were set."""
        return {name: getattr(self, name) for name in self.model_fields_set}


class PlanningPreferencesUpdate(PlanningPreferencesPatch):
    """PUT body: the fields to change plus the ``revision`` that was read (optimistic
    concurrency; a stale revision gives 409 ``revision_conflict``)."""

    revision: int = Field(ge=0)

    def changes(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in self.model_fields_set if name != "revision"}


class PlanningPreferencesRead(BaseModel):
    """The effective preferences. ``stored`` is false when the code defaults apply."""

    stored: bool
    revision: int
    timezone: str
    focus_start: time
    focus_end: time
    weekday_overrides: dict[str, DayOverrideJSON | None]
    wake_time: time
    sleep_time: time
    breaks: list[TimeWindowJSON]
    personal_time: list[TimeWindowJSON]
    buffer_minutes: int
    break_minutes: int
    max_continuous_focus_minutes: int
    min_block_minutes: int
    max_block_minutes: int
    max_focus_minutes_per_day: int
    max_task_minutes_per_day: int
    max_utilization_percent: int
    planning_horizon_days: int
    default_task_minutes: int
    exam_prep_default_minutes: int
    exam_prep_lead_days: int
    exam_prep_exclude_exam_day: bool
    morning_briefing_enabled: bool
    morning_briefing_time: time
    evening_checkin_enabled: bool
    evening_checkin_time: time
    checkin_only_when_items: bool
    daily_report_time: time
    daily_report_telegram: bool
    monitoring_enabled: bool
    monitoring_min_importance: ChangeImportance
    quiet_hours_start: time
    quiet_hours_end: time
    max_proactive_per_day: int
    auto_track_classroom_assignments: bool


# --- plans ---------------------------------------------------------------------------------------


class PriorityHintIn(BaseModel):
    """A tie-breaker suggested by the assistant. It only reorders tasks inside the same
    deadline band; it never overrides deadlines, commitments or caps."""

    model_config = ConfigDict(extra="forbid")

    task_id: uuid.UUID
    boost: Literal[-1, 0, 1]
    reason: str = Field(default="", max_length=MAX_HINT_REASON)


class PlanWarningRead(BaseModel):
    code: str
    date: dt.date | None = None
    task_id: uuid.UUID | None = None
    detail: dict[str, int | str] = Field(default_factory=dict)


class UnscheduledRead(BaseModel):
    task_id: uuid.UUID
    task_title: str | None = None
    minutes: int
    reason: str


class BlockRead(BaseModel):
    id: uuid.UUID
    plan_date: date
    kind: PlanBlockKind
    status: PlanBlockStatus
    source: PlanBlockSource
    task_id: uuid.UUID | None
    task_title: str | None
    starts_at: datetime
    ends_at: datetime
    start_local: str
    end_local: str
    planned_minutes: int
    position: int
    pinned: bool
    reason_codes: list[str]
    explanation: str | None
    moved_from_starts_at: datetime | None
    move_count: int
    actual_minutes: int | None
    completed_at: datetime | None


class CommitmentRead(BaseModel):
    """Busy time the plan works around (calendar events, class slots, schedule items).
    ``label`` is the item's title: data, not instructions."""

    kind: str
    starts_at: datetime
    ends_at: datetime
    start_local: str
    end_local: str
    ref_type: str | None
    ref_id: uuid.UUID | None
    label: str | None


class DayLoadRead(BaseModel):
    date: dt.date
    free_minutes: int
    capacity_minutes: int
    fixed_minutes: int
    planned_minutes: int
    demand_due_minutes: int
    overload_minutes: int


class DailyPlanRead(BaseModel):
    """One day's plan. ``exists`` is false when no plan has been generated for the day."""

    date: dt.date
    timezone: str
    exists: bool
    status: ScheduleStatus | None
    revision: int
    generated_at: datetime | None
    needs_regeneration: bool
    capacity_minutes: int | None
    planned_minutes: int | None
    overload_minutes: int
    capacity_override_minutes: int | None
    blocks: list[BlockRead]
    commitments: list[CommitmentRead]
    warnings: list[PlanWarningRead]
    unscheduled: list[UnscheduledRead]


class PlanGenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start_date: date | None = Field(default=None, description="Local date; default today")
    days: int = Field(default=1, ge=1, le=14)
    force_reshuffle: bool = False


class PlanRegenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    force_reshuffle: bool = False


class PlanGenerateResponse(BaseModel):
    changed: bool
    days: list[DailyPlanRead]
    warnings: list[PlanWarningRead]
    unscheduled: list[UnscheduledRead]
    requires_confirmation: list[PlanWarningRead]


class WeeklyPlanRead(BaseModel):
    days: list[DailyPlanRead]
    workload: list[DayLoadRead]


class BlockPatch(BaseModel):
    """Change one block. A new time pins the block (the planner never moves it again)."""

    model_config = ConfigDict(extra="forbid")

    status: PlanBlockStatus | None = None
    pinned: bool | None = None
    starts_at: AwareDatetime | None = None
    ends_at: AwareDatetime | None = None
    actual_minutes: int | None = Field(default=None, ge=0, le=24 * 60)

    @model_validator(mode="after")
    def _times(self) -> BlockPatch:
        if (self.starts_at is None) != (self.ends_at is None):
            raise ValueError("give both starts_at and ends_at")
        if self.starts_at is not None and self.ends_at is not None:
            if self.ends_at <= self.starts_at:
                raise ValueError("ends_at must be after starts_at")
        return self


class ReasonRead(BaseModel):
    code: str
    text: str


class BlockExplanationRead(BaseModel):
    block_id: uuid.UUID
    reasons: list[ReasonRead]

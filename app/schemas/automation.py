"""Automation API shapes. No secret, token or header value ever appears in a response:
configuration is reported as booleans only."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import AutomationJobType, AutomationRunStatus, AutomationTrigger


class TickRunRead(BaseModel):
    job_type: AutomationJobType
    status: AutomationRunStatus
    error_code: str | None = None


class TickResponse(BaseModel):
    ok: bool = True
    # Present (true) for a duplicate delivery (same ce-id) or when AUTOMATION_ENABLED=false.
    duplicate: bool | None = None
    disabled: bool | None = None
    tick_id: uuid.UUID | None = None
    trigger: AutomationTrigger | None = None
    jobs_claimed: int | None = None
    jobs_succeeded: int | None = None
    jobs_failed: int | None = None
    jobs_skipped: int | None = None
    budget_exhausted: bool | None = None
    runs: list[TickRunRead] | None = None


class JobRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    job_type: AutomationJobType
    enabled: bool
    priority: int
    next_run_at: datetime
    running: bool = False
    last_started_at: datetime | None
    last_finished_at: datetime | None
    last_success_at: datetime | None
    last_status: AutomationRunStatus | None
    last_error: str | None
    consecutive_failures: int
    last_completed_key: str | None


class RunRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    job_type: AutomationJobType
    trigger: AutomationTrigger
    status: AutomationRunStatus
    scheduled_for: datetime | None
    run_key: str | None
    attempt: int
    started_at: datetime
    finished_at: datetime | None
    items: int
    error_code: str | None
    error_summary: str | None
    details: dict[str, Any] = Field(default_factory=dict)


class AutomationHealthRead(BaseModel):
    enabled: bool
    # True when CRON_SECRET / AUTOMATION_PINGER_SECRET is set and strong enough.
    cron_secret_configured: bool
    pinger_secret_configured: bool
    configured: bool
    last_tick_at: datetime | None
    last_tick_trigger: AutomationTrigger | None
    ticks_last_24h: int
    p90_gap_minutes: int | None


class AutomationStatusRead(BaseModel):
    health: AutomationHealthRead
    jobs: list[JobRead]


class FailingJobRead(JobRead):
    # consecutive_failures >= AUTOMATION_MAX_JOB_ATTEMPTS
    attempts_exceeded: bool


class AutomationFailuresRead(BaseModel):
    jobs: list[FailingJobRead]
    recent_runs: list[RunRead]


class JobUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool

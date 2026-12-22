"""Response schemas for daily reports (``/api/v1/reports``)."""

import uuid
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict

from app.domain.contracts import ReportContent
from app.models import DailyReportStatus


class DailyReportRead(BaseModel):
    """One day's deterministic report. ``status`` is ``final`` once generated after the
    local day ended; ``revision`` increases whenever the content changed."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    report_date: date
    status: DailyReportStatus
    timezone: str
    generated_at: datetime
    revision: int
    plan_id: uuid.UUID | None
    planned_minutes: int
    completed_minutes: int
    planned_count: int
    completed_count: int
    partial_count: int
    incomplete_count: int
    content: ReportContent
    summary: str | None
    notification_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime

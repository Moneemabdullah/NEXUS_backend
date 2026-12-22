"""Daily reports: read the stored reports and (re)generate one day's report on demand.

``POST /reports/daily/{date}/generate`` is an idempotent upsert (one row per day; unchanged
data writes nothing). Generating never sends Telegram messages: only the ``daily_report``
automation job does, when the user enabled it.
"""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, status

from app.api.v1.google_sync import NO_STORE, AppSettings, Clock, UserId
from app.briefings.report import generate_report, get_report, list_reports
from app.core.errors import NotFoundError
from app.database.session import DbSession
from app.schemas.pagination import Page, PageParams, page_params
from app.schemas.reports import DailyReportRead

router = APIRouter(prefix="/reports", tags=["reports"], dependencies=NO_STORE)


@router.get(
    "/daily",
    response_model=Page[DailyReportRead],
    status_code=status.HTTP_200_OK,
    summary="List daily reports, newest day first",
)
async def get_daily_reports(
    user_id: UserId,
    session: DbSession,
    page: Annotated[PageParams, Depends(page_params)],
) -> Page[DailyReportRead]:
    rows, total = await list_reports(session, user_id, limit=page.limit, offset=page.offset)
    return Page[DailyReportRead](
        items=[DailyReportRead.model_validate(row) for row in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get(
    "/daily/{report_date}",
    response_model=DailyReportRead,
    status_code=status.HTTP_200_OK,
    summary="Get the stored report of one local day",
)
async def get_daily_report(
    report_date: date, user_id: UserId, session: DbSession
) -> DailyReportRead:
    row = await get_report(session, user_id, report_date)
    if row is None:
        raise NotFoundError("No report for that day yet.")
    return DailyReportRead.model_validate(row)


@router.post(
    "/daily/{report_date}/generate",
    response_model=DailyReportRead,
    status_code=status.HTTP_200_OK,
    summary="Generate (upsert) the report of one local day",
)
async def generate_daily_report(
    report_date: date,
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    clock: Clock,
) -> DailyReportRead:
    row = await generate_report(session, settings, user_id, report_date, now=clock(), commit=True)
    await session.refresh(row)
    return DailyReportRead.model_validate(row)

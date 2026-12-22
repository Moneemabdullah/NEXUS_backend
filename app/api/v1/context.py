"""Unified personal context: the daily overview, deadlines and source freshness."""

import uuid
from collections.abc import Callable
from datetime import date, datetime
from typing import Annotated

from fastapi import APIRouter, Body, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.google_sync import NO_STORE, AppSettings, Clock, RefreshFlag, UserId
from app.core.config import Settings
from app.core.logging import get_logger
from app.database.session import DbSession
from app.integrations.context.daily import DailyContextService, service_status, source_statuses
from app.integrations.context.deadlines import DeadlineService
from app.integrations.errors import IntegrationError
from app.integrations.google.scopes import ALL_SERVICES, GoogleService
from app.integrations.sync import SyncCoordinator
from app.integrations.types import DailyContext, DeadlineItem, SourceStatus
from app.integrations.weather.service import WeatherService
from app.schemas.integrations import DeadlineStatusUpdate, ItemList

router = APIRouter(prefix="/context", tags=["context"], dependencies=NO_STORE)
logger = get_logger(__name__)

# Per-service budget when ``refresh=true`` on the daily context (three services at most).
DAILY_REFRESH_BUDGET_SECONDS = 10.0
# Freshness states a refresh cannot (or need not) improve; mirrors ``ensure_fresh``.
_NO_SYNC_NEEDED = frozenset({"fresh", "not_connected", "missing_scope"})


async def refresh_stale_sources(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    now: Callable[[], datetime],
) -> list[GoogleService]:
    """Sync every stale Google service in ONE coordinator run (one deadline refresh), with
    the per-service budgets pooled. Never fails the surrounding read. Returns the services
    that were synced."""
    stale: list[GoogleService] = []
    for service in ALL_SERVICES:
        status = await service_status(session, settings, user_id, now(), service)
        if status.freshness not in _NO_SYNC_NEEDED:
            stale.append(service)
    if not stale:
        return []
    coordinator = SyncCoordinator(session, settings, user_id, now=now)
    try:
        await coordinator.sync(stale, budget_seconds=DAILY_REFRESH_BUDGET_SECONDS * len(stale))
    except IntegrationError as exc:
        # Freshness (and the error) is reported per source by the daily context itself.
        await session.rollback()
        logger.info("daily_refresh_failed", error_code=exc.code)
    return stale


@router.get(
    "/daily",
    response_model=DailyContext,
    summary="Everything relevant for one day across all sources",
    description=(
        "Events, conflicts, deadlines due today/tomorrow, overdue coursework, new "
        "announcements, important emails, weather and cross-source relations. Day boundaries "
        "use the user's timezone. `sources` reports each source's freshness."
    ),
)
async def daily(
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
    day: Annotated[date | None, Query(alias="date", description="YYYY-MM-DD; today")] = None,
    refresh: RefreshFlag = False,
) -> DailyContext:
    if refresh:
        await refresh_stale_sources(session, settings, user_id, now)
    weather = WeatherService(session, settings, now=now)
    return await DailyContextService(session, settings, user_id, now=now, weather=weather).build(
        day
    )


@router.get(
    "/deadlines",
    response_model=ItemList[DeadlineItem],
    summary="Open and confirmed deadlines, soonest first",
    description=(
        "`verification: verified` deadlines come from explicit source due dates; `inferred` "
        "ones were extracted heuristically and carry a `confidence` below 1."
    ),
)
async def deadlines(
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
    days: Annotated[int, Query(ge=1, le=90)] = 14,
    include_inferred: Annotated[bool, Query()] = True,
    min_confidence: Annotated[float, Query(ge=0.0, le=1.0)] = 0.0,
    include_overdue: Annotated[bool, Query()] = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> ItemList[DeadlineItem]:
    items = await DeadlineService(session, settings, user_id, now=now).upcoming(
        days=days,
        include_inferred=include_inferred,
        min_confidence=min_confidence,
        include_overdue=include_overdue,
        limit=limit,
    )
    return ItemList[DeadlineItem].of(items)


@router.patch(
    "/deadlines/{deadline_id}",
    response_model=DeadlineItem,
    summary="Dismiss, confirm or reopen a deadline",
)
async def update_deadline(
    deadline_id: uuid.UUID,
    body: Annotated[DeadlineStatusUpdate, Body()],
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
) -> DeadlineItem:
    return await DeadlineService(session, settings, user_id, now=now).set_status(
        deadline_id, body.status
    )


@router.get(
    "/sync-status",
    response_model=list[SourceStatus],
    summary="Freshness of every source (Calendar, Classroom, Gmail, Open-Meteo)",
)
async def sync_status(
    user_id: UserId, session: DbSession, settings: AppSettings, now: Clock
) -> list[SourceStatus]:
    return await source_statuses(session, settings, user_id, now())

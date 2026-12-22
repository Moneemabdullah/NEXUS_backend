"""Google Calendar data: calendars (live), per-calendar categories, stored events and
conflicts."""

import uuid
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Body, Path, Query
from fastapi.exceptions import RequestValidationError
from pydantic import AwareDatetime

from app.api.v1.google_sync import NO_STORE, AppSettings, Clock, RefreshFlag, UserId, maybe_refresh
from app.database.session import DbSession
from app.integrations.google.calendar import CalendarService
from app.integrations.google.http import GoogleApiClient
from app.integrations.types import (
    MAX_CALENDAR_WINDOW_DAYS,
    CalendarEventItem,
    CalendarInfo,
    EventConflict,
)
from app.models import EventCategory
from app.schemas.integrations import CalendarCategoryResult, CalendarCategoryUpdate, ItemList

router = APIRouter(prefix="/calendar", tags=["calendar"], dependencies=NO_STORE)

MAX_RANGE_DAYS = MAX_CALENDAR_WINDOW_DAYS

Start = Annotated[AwareDatetime, Query(description="Window start, ISO 8601 with a timezone offset")]
End = Annotated[AwareDatetime, Query(description="Window end (exclusive), ISO 8601 with offset")]
Limit = Annotated[int, Query(ge=1, le=500, description="Maximum number of events")]


def check_window(start: datetime, end: datetime) -> None:
    if end <= start:
        raise RequestValidationError(
            [{"loc": ("query", "end"), "msg": "end must be after start", "type": "value_error"}]
        )
    if end - start > timedelta(days=MAX_RANGE_DAYS):
        raise RequestValidationError(
            [
                {
                    "loc": ("query", "end"),
                    "msg": f"The window may span at most {MAX_RANGE_DAYS} days",
                    "type": "value_error",
                }
            ]
        )


@router.get(
    "/calendars",
    response_model=ItemList[CalendarInfo],
    summary="List the Google calendars of the connected account (live)",
)
async def list_calendars(
    user_id: UserId, session: DbSession, settings: AppSettings, now: Clock
) -> ItemList[CalendarInfo]:
    async with GoogleApiClient(session, settings, user_id, now=now) as client:
        await client.require_service("calendar")
        items = await CalendarService(session, settings, user_id, now=now).list_calendars(client)
    return ItemList[CalendarInfo].of(items)


@router.put(
    "/calendars/{calendar_id}/category",
    response_model=CalendarCategoryResult,
    summary="Set (or clear with null) the category of every event of a calendar",
)
async def set_calendar_category(
    calendar_id: Annotated[str, Path(min_length=1, max_length=255)],
    body: Annotated[CalendarCategoryUpdate, Body()],
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
) -> CalendarCategoryResult:
    service = CalendarService(session, settings, user_id, now=now)
    updated = await service.set_calendar_category(calendar_id, body.category)
    return CalendarCategoryResult(updated_events=updated)


@router.get(
    "/events",
    response_model=ItemList[CalendarEventItem],
    summary="Stored events overlapping a window (at most 93 days)",
)
async def list_events(
    start: Start,
    end: End,
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
    category: Annotated[EventCategory | None, Query()] = None,
    include_cancelled: Annotated[bool, Query()] = False,
    refresh: RefreshFlag = False,
    limit: Limit = 200,
) -> ItemList[CalendarEventItem]:
    check_window(start, end)
    source_status = await maybe_refresh(refresh, session, settings, user_id, now, "calendar")
    items = await CalendarService(session, settings, user_id, now=now).events_between(
        start, end, category=category, include_cancelled=include_cancelled, limit=limit
    )
    return ItemList[CalendarEventItem].of(items, source_status)


@router.get(
    "/events/upcoming",
    response_model=ItemList[CalendarEventItem],
    summary="Stored upcoming events",
)
async def upcoming_events(
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
    days: Annotated[int, Query(ge=1, le=MAX_RANGE_DAYS)] = 7,
    refresh: RefreshFlag = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> ItemList[CalendarEventItem]:
    source_status = await maybe_refresh(refresh, session, settings, user_id, now, "calendar")
    items = await CalendarService(session, settings, user_id, now=now).upcoming(
        days=days, limit=limit
    )
    return ItemList[CalendarEventItem].of(items, source_status)


@router.get(
    "/events/{event_id}",
    response_model=CalendarEventItem,
    summary="One stored event",
)
async def get_event(
    event_id: uuid.UUID, user_id: UserId, session: DbSession, settings: AppSettings, now: Clock
) -> CalendarEventItem:
    return await CalendarService(session, settings, user_id, now=now).get_event(event_id)


@router.get(
    "/conflicts",
    response_model=ItemList[EventConflict],
    summary="Overlapping events in a window (at most 93 days)",
)
async def list_conflicts(
    start: Start,
    end: End,
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
    refresh: RefreshFlag = False,
) -> ItemList[EventConflict]:
    check_window(start, end)
    source_status = await maybe_refresh(refresh, session, settings, user_id, now, "calendar")
    items = await CalendarService(session, settings, user_id, now=now).conflicts(start, end)
    return ItemList[EventConflict].of(items, source_status)

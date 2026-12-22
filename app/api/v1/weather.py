"""Weather from Open-Meteo (no Google connection needed), cached in the database."""

from typing import Annotated

from fastapi import APIRouter, Query

from app.api.v1.google_sync import NO_STORE, AppSettings, Clock, UserId
from app.database.session import DbSession
from app.integrations.types import WeatherReport
from app.integrations.weather.service import WeatherService

router = APIRouter(prefix="/weather", tags=["weather"], dependencies=NO_STORE)

Location = Annotated[
    str | None,
    Query(
        min_length=1,
        max_length=100,
        description="Place name or `lat,lon`; defaults to WEATHER_DEFAULT_LOCATION",
    ),
]


@router.get(
    "/current",
    response_model=WeatherReport,
    summary="Current conditions and today's forecast",
    description="`stale: true` means Open-Meteo was unavailable and a cached report is served.",
)
async def current(
    _user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
    location: Location = None,
) -> WeatherReport:
    return await WeatherService(session, settings, now=now).current(location=location)


@router.get(
    "/forecast",
    response_model=WeatherReport,
    summary="Daily forecast for up to 16 days",
)
async def forecast(
    _user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
    location: Location = None,
    days: Annotated[int, Query(ge=1, le=16)] = 7,
) -> WeatherReport:
    return await WeatherService(session, settings, now=now).forecast(location=location, days=days)

"""Open-Meteo weather: geocoding, current conditions and daily forecast, cached in the
``weather_cache`` table (shared by serverless instances). Independent of Google OAuth.
(Workstream F)

Contract:
- Location: ``location`` argument, else WEATHER_DEFAULT_LOCATION; None -> InvalidLocationError
  ("No weather location configured"). "lat,lon" (decimal, valid ranges) is used directly with
  name "lat,lon"; otherwise geocoded with
  https://geocoding-api.open-meteo.com/v1/search?name=<name>&count=1&language=en&format=json
  (no result -> InvalidLocationError). Geocoding results are cached 30 days
  (cache_key "geocode:<sha256 of the lowercased name>").
- Forecast: https://api.open-meteo.com/v1/forecast with latitude, longitude,
  timezone=<WEATHER_TIMEZONE or DEFAULT_TIMEZONE>, forecast_days (1..16),
  current=temperature_2m,apparent_temperature,precipitation,weather_code,wind_speed_10m,is_day
  daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,
  precipitation_sum,sunrise,sunset. Open-Meteo returns local times without offset in the
  requested timezone: attach that zone. Missing fields/arrays -> None values (never invented),
  never IndexError.
- Cache key "forecast:<sha256 of "<lat 4dp>,<lon 4dp>">:<tz>:<days>", TTL WEATHER_CACHE_MINUTES. On
  upstream failure (timeout, 5xx, malformed) serve the expired cache with stale=True if one
  exists, else raise ExternalServiceError / ExternalTimeoutError. Cache writes commit.
- No API key, no user data sent, nothing logged beyond status codes. Cache keys never hold
  the location in plaintext (place names and coordinates are hashed; see ``geocode_cache_key``
  and ``forecast_cache_key``).
"""

import asyncio
import hashlib
import math
import re
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.logging import get_logger
from app.integrations.errors import (
    ExternalServiceError,
    ExternalTimeoutError,
    IntegrationError,
    InvalidLocationError,
)
from app.integrations.transport import weather_http_client
from app.integrations.types import WeatherCurrent, WeatherDay, WeatherLocation, WeatherReport
from app.models.external import WeatherCache
from app.utils.time import ensure_aware

logger = get_logger(__name__)

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"

CURRENT_FIELDS = (
    "temperature_2m,apparent_temperature,precipitation,weather_code,wind_speed_10m,is_day"
)
DAILY_FIELDS = (
    "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
    "precipitation_sum,sunrise,sunset"
)

MIN_FORECAST_DAYS = 1
MAX_FORECAST_DAYS = 16
MAX_LOCATION_CHARS = 100
GEOCODE_TTL = timedelta(days=30)

_COORDINATES = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*$")

_WMO_CODES: dict[int, str] = {
    0: "Clear sky",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Fog",
    51: "Light drizzle",
    53: "Moderate drizzle",
    55: "Dense drizzle",
    56: "Light freezing drizzle",
    57: "Dense freezing drizzle",
    61: "Slight rain",
    63: "Moderate rain",
    65: "Heavy rain",
    66: "Light freezing rain",
    67: "Heavy freezing rain",
    71: "Slight snowfall",
    73: "Moderate snowfall",
    75: "Heavy snowfall",
    77: "Snow grains",
    80: "Slight rain showers",
    81: "Moderate rain showers",
    82: "Violent rain showers",
    85: "Slight snow showers",
    86: "Heavy snow showers",
    95: "Thunderstorm",
    96: "Thunderstorm with slight hail",
    99: "Thunderstorm with heavy hail",
}


def describe_weather_code(code: int | None) -> str | None:
    """WMO weather interpretation code -> short English description."""
    if code is None:
        return None
    return _WMO_CODES.get(code, "Unknown")


# --- parsing helpers (never raise on missing/odd values) -------------------------------------


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _integer(value: Any) -> int | None:
    number = _number(value)
    return round(number) if number is not None else None


def _local_datetime(value: Any, zone: ZoneInfo) -> datetime | None:
    """Open-Meteo local time ("2026-12-22T14:00", no offset) -> aware datetime in ``zone``."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=zone)
    return parsed.astimezone(zone)


def _local_date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _at(values: Any, index: int) -> Any:
    if isinstance(values, list) and 0 <= index < len(values):
        return values[index]
    return None


def _parse_current(block: Any, zone: ZoneInfo) -> WeatherCurrent | None:
    if not isinstance(block, dict):
        return None
    time = _local_datetime(block.get("time"), zone)
    if time is None:
        return None
    code = _integer(block.get("weather_code"))
    is_day = _integer(block.get("is_day"))
    return WeatherCurrent(
        time=time,
        temperature_c=_number(block.get("temperature_2m")),
        apparent_temperature_c=_number(block.get("apparent_temperature")),
        precipitation_mm=_number(block.get("precipitation")),
        weather_code=code,
        condition=describe_weather_code(code),
        wind_speed_kmh=_number(block.get("wind_speed_10m")),
        is_day=None if is_day is None else is_day == 1,
    )


def _parse_daily(block: Any, zone: ZoneInfo) -> list[WeatherDay]:
    if not isinstance(block, dict) or not isinstance(block.get("time"), list):
        return []
    days: list[WeatherDay] = []
    for index, raw_day in enumerate(block["time"]):
        day = _local_date(raw_day)
        if day is None:
            continue
        code = _integer(_at(block.get("weather_code"), index))
        days.append(
            WeatherDay(
                date=day,
                temperature_max_c=_number(_at(block.get("temperature_2m_max"), index)),
                temperature_min_c=_number(_at(block.get("temperature_2m_min"), index)),
                precipitation_probability_max=_integer(
                    _at(block.get("precipitation_probability_max"), index)
                ),
                precipitation_sum_mm=_number(_at(block.get("precipitation_sum"), index)),
                weather_code=code,
                condition=describe_weather_code(code),
                sunrise=_local_datetime(_at(block.get("sunrise"), index), zone),
                sunset=_local_datetime(_at(block.get("sunset"), index), zone),
            )
        )
    return days


def _location_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def geocode_cache_key(name: str) -> str:
    """Cache key of a geocoding result; the place name is stored only as a SHA-256 digest."""
    return f"geocode:{_location_digest(name.lower())}"


def forecast_cache_key(latitude: float, longitude: float, timezone: str, days: int) -> str:
    """Cache key of a forecast; the coordinates (4 dp) are stored only as a SHA-256 digest."""
    return f"forecast:{_location_digest(f'{latitude:.4f},{longitude:.4f}')}:{timezone}:{days}"


class WeatherService:
    """Open-Meteo client with a database cache. ``days`` outside 1..16 is clamped silently."""

    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.session = session
        self.settings = settings
        self.now = now

    # --- public API ---------------------------------------------------------------------------

    async def resolve_location(self, location: str | None = None) -> WeatherLocation:
        raw = location if location is not None else self.settings.weather_default_location
        if raw is None:
            raise InvalidLocationError("No weather location configured")
        name = raw.strip()
        if not name:
            raise InvalidLocationError("Weather location is empty")
        if len(name) > MAX_LOCATION_CHARS:
            raise InvalidLocationError(
                f"Weather location is longer than {MAX_LOCATION_CHARS} characters"
            )
        timezone = self.settings.effective_weather_timezone
        match = _COORDINATES.match(name)
        if match is not None:
            latitude, longitude = float(match.group(1)), float(match.group(2))
            if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
                raise InvalidLocationError(
                    "Coordinates out of range (latitude -90..90, longitude -180..180)"
                )
            return WeatherLocation(
                name=f"{match.group(1)},{match.group(2)}",
                latitude=latitude,
                longitude=longitude,
                timezone=timezone,
            )
        return await self._geocode(name, timezone)

    async def forecast(self, *, location: str | None = None, days: int = 7) -> WeatherReport:
        days = max(MIN_FORECAST_DAYS, min(MAX_FORECAST_DAYS, days))
        place = await self.resolve_location(location)
        timezone = place.timezone
        key = forecast_cache_key(place.latitude, place.longitude, timezone, days)
        now = self.now()
        cached = await self._load(key)
        if cached is not None and ensure_aware(cached.expires_at) > now:
            report = self._cached_report(cached)
            if report is not None:
                return report.model_copy(update={"location": place, "stale": False})

        params = {
            "latitude": f"{place.latitude:.4f}",
            "longitude": f"{place.longitude:.4f}",
            "timezone": timezone,
            "forecast_days": str(days),
            "current": CURRENT_FIELDS,
            "daily": DAILY_FIELDS,
        }
        try:
            body = await self._get_json(FORECAST_URL, params, "forecast")
            if not isinstance(body, dict):
                raise ExternalServiceError("Open-Meteo returned a malformed forecast")
            zone = ZoneInfo(timezone)
            report = WeatherReport(
                location=place,
                current=_parse_current(body.get("current"), zone),
                daily=_parse_daily(body.get("daily"), zone),
                fetched_at=now,
            )
        except IntegrationError:
            stale = self._cached_report(cached) if cached is not None else None
            if stale is None:
                raise
            logger.warning("weather.forecast.stale_served")
            return stale.model_copy(update={"location": place, "stale": True})

        await self._store(
            key,
            report.model_dump(mode="json"),
            now,
            now + timedelta(minutes=self.settings.weather_cache_minutes),
        )
        return report

    async def current(self, *, location: str | None = None) -> WeatherReport:
        """Current conditions + today only (forecast_days=1)."""
        return await self.forecast(location=location, days=1)

    # --- internals ----------------------------------------------------------------------------

    async def _geocode(self, name: str, timezone: str) -> WeatherLocation:
        key = geocode_cache_key(name)
        now = self.now()
        cached = await self._load(key)
        cached_place = self._cached_location(cached) if cached is not None else None
        if cached is not None and cached_place is not None:
            if ensure_aware(cached.expires_at) > now:
                return cached_place.model_copy(update={"timezone": timezone})

        params = {"name": name, "count": "1", "language": "en", "format": "json"}
        try:
            body = await self._get_json(GEOCODING_URL, params, "geocode")
        except IntegrationError:
            if cached_place is None:
                raise
            logger.warning("weather.geocode.stale_served")
            return cached_place.model_copy(update={"timezone": timezone})

        results = body.get("results") if isinstance(body, dict) else None
        first = results[0] if isinstance(results, list) and results else None
        if not isinstance(first, dict):
            raise InvalidLocationError("Weather location not found")
        latitude, longitude = _number(first.get("latitude")), _number(first.get("longitude"))
        if (
            latitude is None
            or longitude is None
            or not -90 <= latitude <= 90
            or not -180 <= longitude <= 180
        ):
            raise ExternalServiceError("Open-Meteo returned a malformed geocoding result")
        result_name = first.get("name")
        country = first.get("country")
        place = WeatherLocation(
            name=result_name[:MAX_LOCATION_CHARS] if isinstance(result_name, str) else name,
            latitude=latitude,
            longitude=longitude,
            timezone=timezone,
            country=country[:MAX_LOCATION_CHARS] if isinstance(country, str) else None,
        )
        await self._store(key, place.model_dump(mode="json"), now, now + GEOCODE_TTL)
        return place

    async def _get_json(self, url: str, params: dict[str, str], operation: str) -> Any:
        try:
            async with weather_http_client(self.settings) as client:
                # httpx's timeout bounds each phase; this bounds the whole request.
                async with asyncio.timeout(self.settings.weather_api_timeout_seconds):
                    response = await client.get(url, params=params)
        except (httpx.TimeoutException, TimeoutError) as exc:
            logger.warning("weather.request.timeout", operation=operation)
            raise ExternalTimeoutError("Open-Meteo timed out") from exc
        except httpx.HTTPError as exc:
            logger.warning("weather.request.failed", operation=operation, error=type(exc).__name__)
            raise ExternalServiceError("Open-Meteo is unreachable") from exc
        if response.status_code != 200:
            logger.warning(
                "weather.request.error", operation=operation, status_code=response.status_code
            )
            raise ExternalServiceError(
                f"Open-Meteo returned HTTP {response.status_code}",
                details={"status_code": response.status_code},
            )
        try:
            return response.json()
        except ValueError as exc:
            logger.warning("weather.request.malformed", operation=operation)
            raise ExternalServiceError("Open-Meteo returned malformed JSON") from exc

    @staticmethod
    def _cached_report(row: WeatherCache) -> WeatherReport | None:
        try:
            return WeatherReport.model_validate(row.payload)
        except ValidationError:
            return None

    @staticmethod
    def _cached_location(row: WeatherCache) -> WeatherLocation | None:
        try:
            return WeatherLocation.model_validate(row.payload)
        except ValidationError:
            return None

    async def _load(self, key: str) -> WeatherCache | None:
        result = await self.session.execute(
            select(WeatherCache).where(WeatherCache.cache_key == key)
        )
        return result.scalar_one_or_none()

    async def _store(
        self, key: str, payload: dict[str, Any], fetched_at: datetime, expires_at: datetime
    ) -> None:
        """Upsert by ``cache_key`` and commit. A concurrent insert of the same key (another
        serverless instance) surfaces as IntegrityError and is retried as an update."""
        row = await self._load(key)
        if row is None:
            try:
                async with self.session.begin_nested():
                    self.session.add(
                        WeatherCache(
                            cache_key=key,
                            payload=payload,
                            fetched_at=fetched_at,
                            expires_at=expires_at,
                        )
                    )
            except IntegrityError:
                row = await self._load(key)
                if row is None:  # pragma: no cover - the conflicting row vanished again
                    raise
        if row is not None:
            row.payload = payload
            row.fetched_at = fetched_at
            row.expires_at = expires_at
        await self.session.commit()

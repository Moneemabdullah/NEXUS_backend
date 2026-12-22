"""WeatherService (Open-Meteo) on SQLite and (with $TEST_DATABASE_URL) PostgreSQL. No network:
every request goes through ``FakeHttp``."""

import asyncio
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.integrations.errors import (
    ExternalServiceError,
    ExternalTimeoutError,
    InvalidLocationError,
)
from app.integrations.transport import WEATHER_TRANSPORT
from app.integrations.weather.service import (
    CURRENT_FIELDS,
    DAILY_FIELDS,
    FORECAST_URL,
    GEOCODING_URL,
    WeatherService,
    describe_weather_code,
    forecast_cache_key,
    geocode_cache_key,
)
from app.models.external import WeatherCache
from app.utils.time import ensure_aware
from tests.conftest import make_settings
from tests.fakes import FIXED_NOW
from tests.google_fakes import FakeHttp, use_weather

DHAKA = ZoneInfo("Asia/Dhaka")
FORECAST_KEY_7 = forecast_cache_key(23.8103, 90.4125, "Asia/Dhaka", 7)


def weather_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "weather_default_location": "23.8103,90.4125",
        "weather_timezone": "Asia/Dhaka",
        "weather_cache_minutes": 30,
    }
    values.update(overrides)
    return make_settings(**values)


class Clock:
    def __init__(self, start: datetime = FIXED_NOW) -> None:
        self.value = start

    def __call__(self) -> datetime:
        return self.value

    def advance(self, **delta: float) -> None:
        self.value += timedelta(**delta)


def forecast_body() -> dict[str, Any]:
    return {
        "latitude": 23.8,
        "longitude": 90.4,
        "timezone": "Asia/Dhaka",
        "current": {
            "time": "2026-12-22T12:30",
            "interval": 900,
            "temperature_2m": 24.6,
            "apparent_temperature": 25.1,
            "precipitation": 0.0,
            "weather_code": 2,
            "wind_speed_10m": 7.4,
            "is_day": 1,
        },
        "daily": {
            "time": ["2026-12-22", "2026-12-23"],
            "weather_code": [61, 95],
            "temperature_2m_max": [26.0, 25.5],
            "temperature_2m_min": [15.2, 16.0],
            "precipitation_probability_max": [80, 20],
            "precipitation_sum": [3.4, 0.0],
            "sunrise": ["2026-12-22T06:36", "2026-12-23T06:37"],
            "sunset": ["2026-12-22T17:17", "2026-12-23T17:18"],
        },
    }


def service(
    session: AsyncSession,
    settings: Settings | None = None,
    clock: Callable[[], datetime] | None = None,
) -> WeatherService:
    return WeatherService(session, settings or weather_settings(), now=clock or Clock())


async def cache_rows(session: AsyncSession) -> list[WeatherCache]:
    return list((await session.execute(select(WeatherCache))).scalars())


# --- WMO codes --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (None, None),
        (0, "Clear sky"),
        (1, "Mainly clear"),
        (2, "Partly cloudy"),
        (3, "Overcast"),
        (45, "Fog"),
        (48, "Fog"),
        (51, "Light drizzle"),
        (55, "Dense drizzle"),
        (57, "Dense freezing drizzle"),
        (61, "Slight rain"),
        (63, "Moderate rain"),
        (65, "Heavy rain"),
        (67, "Heavy freezing rain"),
        (73, "Moderate snowfall"),
        (77, "Snow grains"),
        (80, "Slight rain showers"),
        (82, "Violent rain showers"),
        (86, "Heavy snow showers"),
        (95, "Thunderstorm"),
        (96, "Thunderstorm with slight hail"),
        (99, "Thunderstorm with heavy hail"),
        (4, "Unknown"),
        (1000, "Unknown"),
    ],
)
def test_describe_weather_code(code: int | None, expected: str | None) -> None:
    assert describe_weather_code(code) == expected


# --- forecast parsing ---------------------------------------------------------------------------


async def test_forecast_parses_current_and_daily(db_session: AsyncSession) -> None:
    http = FakeHttp().add("GET", FORECAST_URL, json=forecast_body())
    with use_weather(http):
        report = await service(db_session).forecast()

    assert report.source == "open-meteo"
    assert report.stale is False
    assert report.fetched_at == FIXED_NOW
    assert report.location.name == "23.8103,90.4125"
    assert report.location.latitude == pytest.approx(23.8103)
    assert report.location.longitude == pytest.approx(90.4125)
    assert report.location.timezone == "Asia/Dhaka"

    current = report.current
    assert current is not None
    assert current.time == datetime(2026, 12, 22, 12, 30, tzinfo=DHAKA)
    assert current.time.utcoffset() == timedelta(hours=6)
    assert current.temperature_c == 24.6
    assert current.apparent_temperature_c == 25.1
    assert current.precipitation_mm == 0.0
    assert current.weather_code == 2
    assert current.condition == "Partly cloudy"
    assert current.wind_speed_kmh == 7.4
    assert current.is_day is True

    assert [d.date for d in report.daily] == [date(2026, 12, 22), date(2026, 12, 23)]
    today, tomorrow = report.daily
    assert today.temperature_max_c == 26.0
    assert today.temperature_min_c == 15.2
    assert today.precipitation_probability_max == 80
    assert today.precipitation_sum_mm == 3.4
    assert today.weather_code == 61
    assert today.condition == "Slight rain"
    assert today.sunrise == datetime(2026, 12, 22, 6, 36, tzinfo=DHAKA)
    assert today.sunset == datetime(2026, 12, 22, 17, 17, tzinfo=DHAKA)
    assert tomorrow.condition == "Thunderstorm"
    assert tomorrow.sunrise is not None
    assert tomorrow.sunrise.astimezone(ZoneInfo("UTC")) == datetime(
        2026, 12, 23, 0, 37, tzinfo=ZoneInfo("UTC")
    )


async def test_request_params_are_exact_and_carry_no_user_data(db_session: AsyncSession) -> None:
    http = FakeHttp().add("GET", FORECAST_URL, json=forecast_body())
    with use_weather(http):
        await service(db_session).forecast(days=3)

    (request,) = http.requests
    assert FakeHttp.params(request) == {
        "latitude": "23.8103",
        "longitude": "90.4125",
        "timezone": "Asia/Dhaka",
        "forecast_days": "3",
        "current": CURRENT_FIELDS,
        "daily": DAILY_FIELDS,
    }
    assert CURRENT_FIELDS == (
        "temperature_2m,apparent_temperature,precipitation,weather_code,wind_speed_10m,is_day"
    )
    assert DAILY_FIELDS == (
        "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
        "precipitation_sum,sunrise,sunset"
    )
    assert "authorization" not in {k.lower() for k in request.headers}
    assert "cookie" not in {k.lower() for k in request.headers}
    assert "key" not in str(request.url).lower()


async def test_current_uses_one_day(db_session: AsyncSession) -> None:
    http = FakeHttp().add("GET", FORECAST_URL, json=forecast_body())
    with use_weather(http):
        report = await service(db_session).current()
    assert FakeHttp.params(http.requests[0])["forecast_days"] == "1"
    assert report.current is not None
    rows = await cache_rows(db_session)
    assert [r.cache_key for r in rows] == [forecast_cache_key(23.8103, 90.4125, "Asia/Dhaka", 1)]


@pytest.mark.parametrize(("days", "sent"), [(0, "1"), (-5, "1"), (16, "16"), (40, "16")])
async def test_days_are_clamped(db_session: AsyncSession, days: int, sent: str) -> None:
    http = FakeHttp().add("GET", FORECAST_URL, json=forecast_body())
    with use_weather(http):
        await service(db_session).forecast(days=days)
    assert FakeHttp.params(http.requests[0])["forecast_days"] == sent


async def test_timezone_falls_back_to_default_timezone(db_session: AsyncSession) -> None:
    settings = weather_settings(weather_timezone=None, default_timezone="Europe/Berlin")
    body = forecast_body()
    http = FakeHttp().add("GET", FORECAST_URL, json=body)
    with use_weather(http):
        report = await service(db_session, settings).forecast()
    assert FakeHttp.params(http.requests[0])["timezone"] == "Europe/Berlin"
    assert report.location.timezone == "Europe/Berlin"
    assert report.current is not None
    assert report.current.time == datetime(2026, 12, 22, 12, 30, tzinfo=ZoneInfo("Europe/Berlin"))


# --- missing / partial data -----------------------------------------------------------------


async def test_missing_current_block_and_short_daily_arrays(db_session: AsyncSession) -> None:
    body = forecast_body()
    del body["current"]
    body["daily"] = {
        "time": ["2026-12-22", "2026-12-23", "2026-12-24"],
        "weather_code": [3],
        "temperature_2m_max": [20.0, None],
        "precipitation_probability_max": "not-a-list",
        "sunrise": ["garbage"],
        # temperature_2m_min, precipitation_sum and sunset missing entirely
    }
    http = FakeHttp().add("GET", FORECAST_URL, json=body)
    with use_weather(http):
        report = await service(db_session).forecast(days=3)

    assert report.current is None
    assert len(report.daily) == 3
    first, second, third = report.daily
    assert first.weather_code == 3
    assert first.condition == "Overcast"
    assert first.temperature_max_c == 20.0
    assert first.temperature_min_c is None
    assert first.precipitation_probability_max is None
    assert first.precipitation_sum_mm is None
    assert first.sunrise is None
    assert first.sunset is None
    assert second.temperature_max_c is None
    assert second.weather_code is None
    assert second.condition is None
    assert third.date == date(2026, 12, 24)
    assert third.temperature_max_c is None


async def test_missing_daily_block_and_partial_current(db_session: AsyncSession) -> None:
    body = {"current": {"time": "2026-12-22T12:30", "temperature_2m": 21}}
    http = FakeHttp().add("GET", FORECAST_URL, json=body)
    with use_weather(http):
        report = await service(db_session).forecast()
    assert report.daily == []
    assert report.current is not None
    assert report.current.temperature_c == 21.0
    assert report.current.weather_code is None
    assert report.current.condition is None
    assert report.current.is_day is None
    assert report.current.wind_speed_kmh is None


async def test_current_without_time_is_dropped(db_session: AsyncSession) -> None:
    body = {"current": {"temperature_2m": 21}, "daily": "nonsense"}
    http = FakeHttp().add("GET", FORECAST_URL, json=body)
    with use_weather(http):
        report = await service(db_session).forecast()
    assert report.current is None
    assert report.daily == []


# --- cache ----------------------------------------------------------------------------------


async def test_cache_hit_avoids_http(db_session: AsyncSession) -> None:
    clock = Clock()
    http = FakeHttp().add("GET", FORECAST_URL, json=forecast_body())
    with use_weather(http):
        first = await service(db_session, clock=clock).forecast()
        clock.advance(minutes=29)
        second = await service(db_session, clock=clock).forecast()

    assert len(http.requests) == 1
    assert second == first
    assert second.stale is False
    assert second.fetched_at == FIXED_NOW

    (row,) = await cache_rows(db_session)
    assert row.cache_key == FORECAST_KEY_7
    assert ensure_aware(row.fetched_at) == FIXED_NOW
    assert ensure_aware(row.expires_at) == FIXED_NOW + timedelta(minutes=30)
    # The normalized report is stored, not the raw Open-Meteo response.
    assert row.payload == first.model_dump(mode="json")
    assert "temperature_2m" not in str(row.payload)


async def test_cache_is_committed(db_session: AsyncSession) -> None:
    http = FakeHttp().add("GET", FORECAST_URL, json=forecast_body())
    with use_weather(http):
        await service(db_session).forecast()
    await db_session.rollback()
    count = await db_session.scalar(select(func.count()).select_from(WeatherCache))
    assert count == 1


async def test_cache_expiry_refetches_and_updates_row(db_session: AsyncSession) -> None:
    clock = Clock()
    updated = forecast_body()
    updated["current"]["temperature_2m"] = 30.0
    http = (
        FakeHttp()
        .add("GET", FORECAST_URL, json=forecast_body())
        .add("GET", FORECAST_URL, json=updated)
    )
    with use_weather(http):
        await service(db_session, clock=clock).forecast()
        clock.advance(minutes=31)
        report = await service(db_session, clock=clock).forecast()

    assert len(http.requests) == 2
    assert report.current is not None
    assert report.current.temperature_c == 30.0
    assert report.fetched_at == FIXED_NOW + timedelta(minutes=31)
    (row,) = await cache_rows(db_session)
    assert ensure_aware(row.expires_at) == FIXED_NOW + timedelta(minutes=61)
    assert row.payload["current"]["temperature_c"] == 30.0


async def test_different_days_use_different_cache_keys(db_session: AsyncSession) -> None:
    http = FakeHttp().add("GET", FORECAST_URL, json=forecast_body())
    with use_weather(http):
        await service(db_session).forecast(days=7)
        await service(db_session).forecast(days=3)
    assert len(http.requests) == 2
    keys = sorted(r.cache_key for r in await cache_rows(db_session))
    assert keys == sorted([forecast_cache_key(23.8103, 90.4125, "Asia/Dhaka", 3), FORECAST_KEY_7])


def _timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("timed out", request=request)


def _connect_error(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


def _not_json(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=b"<html>oops</html>")


FAILURES: list[tuple[str, dict[str, Any], type[Exception]]] = [
    ("500", {"status": 500, "json": {"error": True, "reason": "boom"}}, ExternalServiceError),
    ("503", {"status": 503, "json": {}}, ExternalServiceError),
    ("timeout", {"handler": _timeout}, ExternalTimeoutError),
    ("connect", {"handler": _connect_error}, ExternalServiceError),
    ("not-json", {"handler": _not_json}, ExternalServiceError),
    ("json-list", {"json": [1, 2]}, ExternalServiceError),
    ("400", {"status": 400, "json": {"error": True, "reason": "bad"}}, ExternalServiceError),
]


@pytest.mark.parametrize(("label", "failure", "error"), FAILURES, ids=[f[0] for f in FAILURES])
async def test_stale_cache_served_on_upstream_failure(
    db_session: AsyncSession, label: str, failure: dict[str, Any], error: type[Exception]
) -> None:
    clock = Clock()
    http = FakeHttp().add("GET", FORECAST_URL, json=forecast_body())
    http.add("GET", FORECAST_URL, **failure)
    with use_weather(http):
        fresh = await service(db_session, clock=clock).forecast()
        clock.advance(hours=3)
        report = await service(db_session, clock=clock).forecast()

    assert len(http.requests) == 2
    assert report.stale is True
    assert report.fetched_at == FIXED_NOW
    assert report.current == fresh.current
    assert report.daily == fresh.daily
    # The expired row is kept as is (not refreshed by a failure).
    (row,) = await cache_rows(db_session)
    assert ensure_aware(row.expires_at) == FIXED_NOW + timedelta(minutes=30)


@pytest.mark.parametrize(("label", "failure", "error"), FAILURES, ids=[f[0] for f in FAILURES])
async def test_failure_without_cache_raises(
    db_session: AsyncSession, label: str, failure: dict[str, Any], error: type[Exception]
) -> None:
    http = FakeHttp().add("GET", FORECAST_URL, **failure)
    with use_weather(http), pytest.raises(error) as excinfo:
        await service(db_session).forecast()
    assert "boom" not in str(excinfo.value.args)
    assert await cache_rows(db_session) == []


async def test_corrupt_cache_payload_is_ignored(db_session: AsyncSession) -> None:
    db_session.add(
        WeatherCache(
            cache_key=FORECAST_KEY_7,
            payload={"unexpected": True},
            fetched_at=FIXED_NOW,
            expires_at=FIXED_NOW + timedelta(hours=1),
        )
    )
    await db_session.commit()
    http = FakeHttp().add("GET", FORECAST_URL, json=forecast_body())
    with use_weather(http):
        report = await service(db_session).forecast()
    assert len(http.requests) == 1
    assert report.current is not None
    (row,) = await cache_rows(db_session)
    assert row.payload == report.model_dump(mode="json")


async def test_concurrent_insert_is_retried_as_update(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another instance inserted the key between our lookup and our insert."""
    db_session.add(
        WeatherCache(
            cache_key=FORECAST_KEY_7,
            payload={"old": True},
            fetched_at=FIXED_NOW - timedelta(days=1),
            expires_at=FIXED_NOW - timedelta(days=1),
        )
    )
    await db_session.commit()

    weather = service(db_session)
    real_load = weather._load
    misses = {"left": 2}  # forecast lookup + first lookup in _store

    async def racing_load(key: str) -> WeatherCache | None:
        if misses["left"] > 0:
            misses["left"] -= 1
            return None
        return await real_load(key)

    monkeypatch.setattr(weather, "_load", racing_load)
    http = FakeHttp().add("GET", FORECAST_URL, json=forecast_body())
    with use_weather(http):
        report = await weather.forecast()

    db_session.expire_all()
    (row,) = await cache_rows(db_session)
    assert row.payload == report.model_dump(mode="json")
    assert ensure_aware(row.expires_at) == FIXED_NOW + timedelta(minutes=30)


# --- locations ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "location",
    ["91,90", "-90.5,10", "23.8,180.01", "0,-181", "100.0,200.0"],
)
async def test_out_of_range_coordinates(db_session: AsyncSession, location: str) -> None:
    http = FakeHttp()
    with use_weather(http), pytest.raises(InvalidLocationError):
        await service(db_session).forecast(location=location)
    assert http.requests == []


@pytest.mark.parametrize(
    ("location", "lat", "lon", "name"),
    [
        ("90,180", 90.0, 180.0, "90,180"),
        (" -33.8688 , 151.2093 ", -33.8688, 151.2093, "-33.8688,151.2093"),
        ("+51.5,-0.12", 51.5, -0.12, "+51.5,-0.12"),
    ],
)
async def test_valid_coordinates_resolve_without_http(
    db_session: AsyncSession, location: str, lat: float, lon: float, name: str
) -> None:
    http = FakeHttp()
    with use_weather(http):
        place = await service(db_session).resolve_location(location)
    assert http.requests == []
    assert (place.latitude, place.longitude, place.name) == (lat, lon, name)
    assert place.timezone == "Asia/Dhaka"
    assert place.country is None


async def test_missing_location_config(db_session: AsyncSession) -> None:
    settings = weather_settings(weather_default_location=None)
    http = FakeHttp()
    with use_weather(http), pytest.raises(InvalidLocationError) as excinfo:
        await service(db_session, settings).forecast()
    assert str(excinfo.value.args[0]) == "No weather location configured"
    assert http.requests == []


@pytest.mark.parametrize("location", ["", "   ", "x" * 101])
async def test_empty_or_too_long_location(db_session: AsyncSession, location: str) -> None:
    http = FakeHttp()
    with use_weather(http), pytest.raises(InvalidLocationError):
        await service(db_session).resolve_location(location)
    assert http.requests == []


def geocode_body() -> dict[str, Any]:
    return {
        "results": [
            {
                "id": 1185241,
                "name": "Dhaka",
                "latitude": 23.7104,
                "longitude": 90.40744,
                "country": "Bangladesh",
                "timezone": "Asia/Dhaka",
            },
            {"id": 2, "name": "Dhaka Other", "latitude": 1.0, "longitude": 2.0},
        ],
        "generationtime_ms": 0.5,
    }


async def test_geocoding_success_and_cached_30_days(db_session: AsyncSession) -> None:
    clock = Clock()
    settings = weather_settings(weather_default_location="Dhaka")
    http = FakeHttp().add("GET", GEOCODING_URL, json=geocode_body())
    http.add("GET", FORECAST_URL, json=forecast_body())
    with use_weather(http):
        report = await service(db_session, settings, clock).forecast()
        clock.advance(days=29)
        place = await service(db_session, settings, clock).resolve_location("  DHAKA ")

    geocode_calls = http.calls("GET", "/v1/search")
    assert len(geocode_calls) == 1
    assert FakeHttp.params(geocode_calls[0]) == {
        "name": "Dhaka",
        "count": "1",
        "language": "en",
        "format": "json",
    }
    assert report.location.name == "Dhaka"
    assert report.location.country == "Bangladesh"
    assert report.location.timezone == "Asia/Dhaka"
    assert place == report.location
    forecast_params = FakeHttp.params(http.calls("GET", "/v1/forecast")[0])
    assert (forecast_params["latitude"], forecast_params["longitude"]) == ("23.7104", "90.4074")

    rows = {r.cache_key: r for r in await cache_rows(db_session)}
    geo = rows[geocode_cache_key("Dhaka")]
    assert ensure_aware(geo.expires_at) == FIXED_NOW + timedelta(days=30)
    assert forecast_cache_key(23.7104, 90.4074, "Asia/Dhaka", 7) in rows

    # Past 30 days it is geocoded again.
    clock.advance(days=2)
    with use_weather(http):
        await service(db_session, settings, clock).resolve_location("dhaka")
    assert len(http.calls("GET", "/v1/search")) == 2


async def test_geocoding_uses_configured_timezone_not_result(db_session: AsyncSession) -> None:
    settings = weather_settings(weather_timezone="UTC")
    http = FakeHttp().add("GET", GEOCODING_URL, json=geocode_body())
    with use_weather(http):
        place = await service(db_session, settings).resolve_location("Dhaka")
    assert place.timezone == "UTC"


@pytest.mark.parametrize("body", [{"generationtime_ms": 0.3}, {"results": []}, {"results": [7]}])
async def test_geocoding_no_results(db_session: AsyncSession, body: dict[str, Any]) -> None:
    http = FakeHttp().add("GET", GEOCODING_URL, json=body)
    with use_weather(http), pytest.raises(InvalidLocationError):
        await service(db_session).forecast(location="Atlantis")
    assert http.calls("GET", "/v1/forecast") == []
    assert await cache_rows(db_session) == []


async def test_slow_request_hits_the_total_timeout(db_session: AsyncSession) -> None:
    async def stalled(_request: httpx.Request) -> httpx.Response:
        # MockTransport ignores httpx's per-phase timeouts: only the total timeout stops this.
        await asyncio.sleep(5)
        return httpx.Response(200, json=forecast_body())

    settings = weather_settings(weather_api_timeout_seconds=0.05)
    token = WEATHER_TRANSPORT.set(httpx.MockTransport(stalled))
    try:
        with pytest.raises(ExternalTimeoutError):
            await asyncio.wait_for(service(db_session, settings).forecast(), timeout=2)
    finally:
        WEATHER_TRANSPORT.reset(token)
    assert await cache_rows(db_session) == []


def test_cache_keys_hide_the_location() -> None:
    geo = geocode_cache_key("Dhaka")
    assert geo == geocode_cache_key("dHAKA")
    assert geo != geocode_cache_key("Chittagong")
    assert "dhaka" not in geo.lower()
    assert len(geocode_cache_key("x" * 5000)) <= 200  # fits the column whatever the input
    forecast = forecast_cache_key(23.8103, 90.4125, "Asia/Dhaka", 7)
    assert "23.81" not in forecast and "90.41" not in forecast
    assert forecast.startswith("forecast:") and forecast.endswith(":Asia/Dhaka:7")
    assert forecast != forecast_cache_key(23.8104, 90.4125, "Asia/Dhaka", 7)


async def test_stored_cache_rows_hold_no_plaintext_location(db_session: AsyncSession) -> None:
    http = FakeHttp().add("GET", GEOCODING_URL, json=geocode_body())
    http.add("GET", FORECAST_URL, json=forecast_body())
    with use_weather(http):
        await service(db_session).forecast(location="Dhaka")
    keys = [r.cache_key for r in await cache_rows(db_session)]
    assert len(keys) == 2
    for key in keys:
        location_part = key.split(":")[1]  # the timezone that follows is not user data
        assert len(location_part) == 64
        assert "23.7" not in key and "90.4" not in key
    assert any(k.startswith("geocode:") and "dhaka" not in k.lower() for k in keys)


async def test_geocoding_failure_without_cache(db_session: AsyncSession) -> None:
    http = FakeHttp().add("GET", GEOCODING_URL, status=502, json={})
    with use_weather(http), pytest.raises(ExternalServiceError):
        await service(db_session).resolve_location("Dhaka")


async def test_geocoding_failure_serves_expired_cache(db_session: AsyncSession) -> None:
    clock = Clock()
    http = FakeHttp().add("GET", GEOCODING_URL, json=geocode_body())
    http.add("GET", GEOCODING_URL, handler=_timeout)
    with use_weather(http):
        first = await service(db_session, clock=clock).resolve_location("Dhaka")
        clock.advance(days=31)
        second = await service(db_session, clock=clock).resolve_location("Dhaka")
    assert len(http.requests) == 2
    assert second == first

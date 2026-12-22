"""Phase 5 settings: Google OAuth, credential encryption keys and weather."""

from typing import Any

import pytest
from pydantic import ValidationError

from app.core.config import SYNC_OVERHEAD_SECONDS, SYNC_REQUEST_LIMIT_SECONDS
from app.factory import create_app
from app.integrations.sync_state import DEFAULT_LEASE_SECONDS
from tests.conftest import client_for, make_settings
from tests.google_fakes import (
    CLIENT_SECRET,
    REDIRECT_URI,
    TEST_FERNET_KEY,
    TEST_FERNET_KEY_2,
    google_settings,
)

BLANKABLE = [
    "google_client_id",
    "google_client_secret",
    "google_redirect_uri",
    "google_token_encryption_key",
    "google_oauth_return_url",
    "weather_default_location",
    "weather_timezone",
]


def test_phase5_defaults() -> None:
    settings = make_settings()
    for name in BLANKABLE:
        assert getattr(settings, name) is None, name
    assert settings.google_oauth_configured is False
    assert settings.google_encryption_keys == []
    assert settings.google_oauth_state_ttl_minutes == 10
    assert settings.google_api_timeout_seconds == 15.0
    assert settings.google_sync_budget_seconds == 60.0
    assert settings.google_sync_stale_minutes == 30
    assert settings.gmail_sync_max_messages == 100
    assert settings.gmail_sync_lookback_days == 14
    assert settings.calendar_sync_past_days == 7
    assert settings.calendar_sync_future_days == 60
    assert settings.weather_cache_minutes == 30
    assert settings.weather_api_timeout_seconds == 8.0
    assert settings.effective_weather_timezone == settings.default_timezone == "Asia/Dhaka"


@pytest.mark.parametrize("name", BLANKABLE)
@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
def test_blank_values_become_none(name: str, blank: str) -> None:
    assert getattr(make_settings(**{name: blank}), name) is None


@pytest.mark.parametrize("name", BLANKABLE)
def test_blank_env_values_become_none(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv(name.upper(), "  ")
    assert getattr(make_settings(), name) is None


def test_env_values_are_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "id.apps.googleusercontent.com")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", CLIENT_SECRET)
    monkeypatch.setenv("GOOGLE_REDIRECT_URI", REDIRECT_URI)
    monkeypatch.setenv("GOOGLE_TOKEN_ENCRYPTION_KEY", TEST_FERNET_KEY)
    monkeypatch.setenv("WEATHER_TIMEZONE", "Europe/Berlin")
    settings = make_settings()
    assert settings.google_oauth_configured is True
    assert settings.google_encryption_keys == [TEST_FERNET_KEY]
    assert settings.effective_weather_timezone == "Europe/Berlin"


def test_secrets_are_hidden() -> None:
    settings = google_settings()
    rendered = f"{settings!r} {settings} {settings.model_dump()}"
    assert CLIENT_SECRET not in rendered
    assert TEST_FERNET_KEY not in rendered


# --- google_oauth_configured -----------------------------------------------------------------


@pytest.mark.parametrize(
    "missing", ["google_client_id", "google_client_secret", "google_redirect_uri"]
)
def test_oauth_requires_id_secret_and_redirect(missing: str) -> None:
    assert google_settings().google_oauth_configured is True
    assert google_settings(**{missing: None}).google_oauth_configured is False
    assert google_settings(**{missing: " "}).google_oauth_configured is False


@pytest.mark.parametrize("environment", ["development", "test", "preview", "production"])
def test_https_redirect_is_accepted_everywhere(environment: str) -> None:
    settings = google_settings(environment=environment, google_redirect_uri=REDIRECT_URI)
    assert settings.google_oauth_configured is True


@pytest.mark.parametrize(
    "uri",
    [
        "http://localhost:8000/api/v1/integrations/google/callback",
        "http://127.0.0.1:8000/api/v1/integrations/google/callback",
    ],
)
@pytest.mark.parametrize(
    ("environment", "expected"),
    [("development", True), ("test", True), ("preview", True), ("production", False)],
)
def test_local_http_redirect_only_outside_production(
    uri: str, environment: str, expected: bool
) -> None:
    settings = google_settings(environment=environment, google_redirect_uri=uri)
    assert settings.google_oauth_configured is expected


@pytest.mark.parametrize(
    "uri",
    [
        "http://nexus.example.com/api/v1/integrations/google/callback",
        "ftp://nexus.example.com/callback",
        "nexus.example.com/callback",
        "/api/v1/integrations/google/callback",
        "HTTP://nexus.example.com/callback",
    ],
)
@pytest.mark.parametrize("environment", ["development", "production"])
def test_non_https_redirect_rejected(uri: str, environment: str) -> None:
    settings = google_settings(environment=environment, google_redirect_uri=uri)
    assert settings.google_oauth_configured is False


def test_oauth_configured_does_not_need_encryption_key() -> None:
    """The two checks are separate: routes report the missing key on their own."""
    settings = google_settings(google_token_encryption_key=None)
    assert settings.google_oauth_configured is True
    assert settings.google_encryption_keys == []


# --- google_encryption_keys ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (TEST_FERNET_KEY, [TEST_FERNET_KEY]),
        (f"  {TEST_FERNET_KEY}  ", [TEST_FERNET_KEY]),
        (f"{TEST_FERNET_KEY_2},{TEST_FERNET_KEY}", [TEST_FERNET_KEY_2, TEST_FERNET_KEY]),
        (f" {TEST_FERNET_KEY_2} ,, {TEST_FERNET_KEY} , ", [TEST_FERNET_KEY_2, TEST_FERNET_KEY]),
        (",", []),
        ("not-validated-here", ["not-validated-here"]),
    ],
)
def test_encryption_keys_parsing(raw: str, expected: list[str]) -> None:
    assert make_settings(google_token_encryption_key=raw).google_encryption_keys == expected


# --- weather ---------------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["Mars/Olympus", "Asia/Dhakaa", "UTC+6", "../etc/passwd"])
def test_invalid_weather_timezone_rejected(value: str) -> None:
    with pytest.raises(ValidationError, match="Unknown IANA timezone"):
        make_settings(weather_timezone=value)


@pytest.mark.parametrize("value", ["Asia/Dhaka", "UTC", "America/New_York"])
def test_valid_weather_timezone(value: str) -> None:
    settings = make_settings(weather_timezone=value, default_timezone="Europe/Paris")
    assert settings.effective_weather_timezone == value


def test_effective_weather_timezone_falls_back_to_default() -> None:
    settings = make_settings(default_timezone="Europe/Paris", weather_timezone=" ")
    assert settings.weather_timezone is None
    assert settings.effective_weather_timezone == "Europe/Paris"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("google_oauth_state_ttl_minutes", 0),
        ("google_oauth_state_ttl_minutes", 61),
        ("google_api_timeout_seconds", 0),
        ("google_api_timeout_seconds", 61),
        ("google_sync_budget_seconds", 0),
        ("google_sync_budget_seconds", 201),
        ("google_sync_stale_minutes", 0),
        ("gmail_sync_max_messages", 0),
        ("gmail_sync_max_messages", 501),
        ("gmail_sync_lookback_days", 91),
        ("calendar_sync_past_days", -1),
        ("calendar_sync_future_days", 0),
        ("calendar_sync_future_days", 366),
        ("weather_cache_minutes", 0),
        ("weather_api_timeout_seconds", 0),
        ("weather_api_timeout_seconds", 31),
    ],
)
def test_limits_validated(field: str, value: Any) -> None:
    with pytest.raises(ValidationError):
        make_settings(**{field: value})


def test_sync_budget_and_api_timeout_must_fit_the_request_limit() -> None:
    # 200 + 2 * 30 + 20 = 280: the largest accepted combination.
    settings = make_settings(google_sync_budget_seconds=200, google_api_timeout_seconds=30)
    assert settings.google_sync_budget_seconds == 200
    make_settings(google_sync_budget_seconds=160, google_api_timeout_seconds=50)
    with pytest.raises(ValidationError, match="GOOGLE_SYNC_BUDGET_SECONDS"):
        make_settings(google_sync_budget_seconds=200, google_api_timeout_seconds=30.5)
    with pytest.raises(ValidationError, match="GOOGLE_SYNC_BUDGET_SECONDS"):
        make_settings(google_sync_budget_seconds=150, google_api_timeout_seconds=60)


def test_sync_lease_outlasts_every_valid_sync() -> None:
    worst_sync = SYNC_REQUEST_LIMIT_SECONDS - SYNC_OVERHEAD_SECONDS  # budget + 2 * timeout
    assert worst_sync < DEFAULT_LEASE_SECONDS
    for budget, timeout in [(200, 30), (140, 60), (60, 15)]:
        settings = make_settings(
            google_sync_budget_seconds=budget, google_api_timeout_seconds=timeout
        )
        total = settings.google_sync_budget_seconds + 2 * settings.google_api_timeout_seconds
        assert total < DEFAULT_LEASE_SECONDS


# --- application startup ---------------------------------------------------------------------


@pytest.mark.parametrize("environment", ["development", "test"])
async def test_app_starts_without_google_or_weather_config(environment: str) -> None:
    settings = make_settings(environment=environment)
    assert settings.google_oauth_configured is False
    application = create_app(settings)
    async with client_for(application) as client:
        response = await client.get("/health")
    assert response.status_code == 200


async def test_app_starts_with_google_and_weather_config() -> None:
    application = create_app(google_settings())
    async with client_for(application) as client:
        response = await client.get("/health")
    assert response.status_code == 200


@pytest.mark.parametrize(
    "uri",
    [
        "http://localhost.attacker.example/api/v1/integrations/google/callback",
        "http://localhost@attacker.example/api/v1/integrations/google/callback",
        "http://127.0.0.1.attacker.example/api/v1/integrations/google/callback",
    ],
)
def test_lookalike_local_redirect_rejected(uri: str) -> None:
    settings = google_settings(environment="development", google_redirect_uri=uri)
    assert settings.google_oauth_configured is False

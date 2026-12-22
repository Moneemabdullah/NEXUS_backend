"""Phase 3 settings: Groq, authentication and agent limits."""

from typing import Any

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.factory import create_app
from tests.conftest import make_settings


def test_phase3_defaults() -> None:
    settings = make_settings()
    assert settings.groq_model == "openai/gpt-oss-120b"
    assert settings.groq_api_key is None
    assert settings.groq_temperature == 0.3
    assert settings.groq_max_tokens == 1024
    assert settings.groq_timeout_seconds == 30.0
    assert settings.groq_max_retries == 1
    assert settings.running_on_vercel is False
    assert settings.default_timezone == "Asia/Dhaka"
    assert settings.api_auth_secret is None
    assert settings.owner_email is None
    assert settings.dev_auth_enabled is False
    assert settings.agent_max_iterations == 6
    assert settings.agent_max_tool_calls_per_turn == 8
    assert settings.agent_default_tool_timeout_seconds == 10.0
    assert settings.approval_ttl_minutes == 60


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("groq_temperature", -0.1),
        ("groq_temperature", 2.1),
        ("groq_max_tokens", 15),
        ("groq_max_tokens", 32769),
        ("groq_timeout_seconds", 0),
        ("groq_timeout_seconds", 121),
        ("groq_max_retries", -1),
        ("groq_max_retries", 6),
        ("agent_max_iterations", 0),
        ("agent_max_iterations", 21),
        ("agent_max_tool_calls_per_turn", 0),
        ("agent_max_tool_calls_per_turn", 51),
        ("agent_turn_timeout_seconds", 0),
        ("agent_turn_timeout_seconds", 281),
        ("agent_default_tool_timeout_seconds", 0),
        ("agent_default_tool_timeout_seconds", 61),
        ("context_max_history_messages", -1),
        ("context_max_history_messages", 201),
        ("context_max_history_tokens", -1),
        ("context_max_history_tokens", 100_001),
        ("approval_ttl_minutes", 0),
        ("approval_ttl_minutes", 7 * 24 * 60 + 1),
    ],
)
def test_bounds_are_validated(field: str, value: Any) -> None:
    with pytest.raises(ValidationError):
        make_settings(**{field: value})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("groq_temperature", 0.0),
        ("groq_temperature", 2.0),
        ("groq_max_tokens", 16),
        ("groq_max_tokens", 32768),
        ("agent_max_iterations", 20),
        ("approval_ttl_minutes", 7 * 24 * 60),
    ],
)
def test_bounds_are_inclusive(field: str, value: Any) -> None:
    assert getattr(make_settings(**{field: value}), field) == value


@pytest.mark.parametrize("field", ["groq_api_key", "api_auth_secret", "owner_email"])
@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
def test_blank_secrets_become_none(field: str, blank: str) -> None:
    assert getattr(make_settings(**{field: blank}), field) is None


AUTH_SECRET = "hunter2-long"  # noqa: S105  (test value)


def test_secrets_are_hidden_in_repr() -> None:
    settings = make_settings(groq_api_key="gsk_supersecretvalue", api_auth_secret=AUTH_SECRET)
    assert settings.groq_api_key is not None
    assert settings.groq_api_key.get_secret_value() == "gsk_supersecretvalue"
    assert "gsk_supersecretvalue" not in repr(settings)
    assert AUTH_SECRET not in repr(settings)


def test_secrets_read_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "gsk_fromenvironment")
    monkeypatch.setenv("GROQ_MODEL", "llama-test")
    monkeypatch.setenv("DEV_AUTH_ENABLED", "true")
    settings = Settings(_env_file=None)
    assert settings.groq_api_key is not None
    assert settings.groq_api_key.get_secret_value() == "gsk_fromenvironment"
    assert settings.groq_model == "llama-test"
    assert settings.dev_auth_enabled is True


@pytest.mark.parametrize("tz", ["Not/AZone", "Mars/Olympus", "", "../etc/passwd"])
def test_invalid_default_timezone_rejected(tz: str) -> None:
    with pytest.raises(ValidationError, match="timezone"):
        make_settings(default_timezone=tz)


@pytest.mark.parametrize("tz", ["UTC", "Europe/London", "America/New_York"])
def test_valid_default_timezone_accepted(tz: str) -> None:
    assert make_settings(default_timezone=tz).default_timezone == tz


@pytest.mark.parametrize(
    ("environment", "enabled", "active"),
    [
        ("development", True, True),
        ("test", True, True),
        ("preview", True, False),
        ("production", True, False),
        ("development", False, False),
        ("test", False, False),
    ],
)
def test_dev_auth_active_only_in_development_and_test(
    environment: str, enabled: bool, active: bool
) -> None:
    settings = make_settings(environment=environment, dev_auth_enabled=enabled)
    assert settings.dev_auth_active is active


@pytest.mark.parametrize("environment", ["development", "test"])
def test_dev_auth_never_active_on_vercel(monkeypatch: pytest.MonkeyPatch, environment: str) -> None:
    monkeypatch.setenv("VERCEL", "1")
    settings = make_settings(environment=environment, dev_auth_enabled=True)
    assert settings.running_on_vercel is True
    assert settings.dev_auth_active is False


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_groq_model_falls_back_to_default(
    monkeypatch: pytest.MonkeyPatch, blank: str
) -> None:
    assert make_settings(groq_model=blank).groq_model == "openai/gpt-oss-120b"
    monkeypatch.setenv("GROQ_MODEL", blank)
    assert Settings(_env_file=None).groq_model == "openai/gpt-oss-120b"


def test_groq_model_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GROQ_MODEL", " llama-3.3-70b-versatile ")
    assert Settings(_env_file=None).groq_model == "llama-3.3-70b-versatile"


def test_vercel_flag_read_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VERCEL", "1")
    assert Settings(_env_file=None).running_on_vercel is True


def test_create_app_without_groq_key() -> None:
    settings = make_settings()
    assert settings.groq_api_key is None
    application = create_app(settings)
    assert application.state.settings is settings


def test_app_module_imports_without_groq_key() -> None:
    import app.main

    assert app.main.app is not None


def test_entrypoint_module_reexports_factory() -> None:
    """``app.main:app`` (Vercel/uvicorn) stays the entrypoint; the factory lives in app.factory."""
    import json
    from pathlib import Path

    import app.factory
    import app.main

    assert app.main.create_app is app.factory.create_app
    repo = Path(__file__).resolve().parent.parent
    functions = json.loads((repo / "vercel.json").read_text())["functions"]
    for entry in functions:
        assert (repo / entry).is_file(), entry


def test_tests_never_read_the_dotenv_file() -> None:
    """conftest disables the implicit .env so a bad local value cannot break the suite."""
    from app.core.config import Settings

    assert Settings.model_config.get("env_file") is None

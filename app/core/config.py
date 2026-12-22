"""Application settings, loaded from environment variables (and a local .env)."""

import re
from functools import lru_cache
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Request
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

APP_VERSION = "0.1.0"
DEFAULT_GROQ_MODEL = "openai/gpt-oss-120b"
OFFICIAL_TELEGRAM_API_URL = "https://api.telegram.org"
# Telegram allows 1-256 chars of A-Z a-z 0-9 _ -; NEXUS requires at least 32.
_WEBHOOK_SECRET_PATTERN = re.compile(r"[A-Za-z0-9_-]{32,256}")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "NEXUS"
    environment: Literal["development", "test", "preview", "production"] = "development"
    debug: bool = False
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_json: bool = True
    api_v1_prefix: str = "/api/v1"
    # Comma-separated origins of the portfolio admin panel, e.g. "https://admin.example.com".
    cors_allowed_origins: Annotated[list[str], NoDecode] = Field(default_factory=list)

    # Neon pooled connection string (runtime queries). Never logged.
    database_url: SecretStr | None = None
    # Neon direct (non-pooled) connection string (Alembic migrations only). Never logged.
    direct_url: SecretStr | None = None
    # Seconds to wait when opening a database connection.
    database_connect_timeout: int = Field(default=10, ge=1, le=60)
    database_echo: bool = False

    # --- Authentication -----------------------------------------------------------------
    # Shared secret the portfolio admin panel's server sends as "Authorization: Bearer ...".
    # It authenticates as the single NEXUS owner (OWNER_EMAIL). Never sent from a browser.
    api_auth_secret: SecretStr | None = None
    owner_email: str | None = None
    # Development-only identity via the X-Dev-User-Email header. Ignored outside development/test.
    dev_auth_enabled: bool = False

    # --- Groq ---------------------------------------------------------------------------
    groq_api_key: SecretStr | None = None
    groq_model: str = DEFAULT_GROQ_MODEL
    groq_temperature: float = Field(default=0.3, ge=0.0, le=2.0)
    groq_max_tokens: int = Field(default=1024, ge=16, le=32768)
    groq_timeout_seconds: float = Field(default=30.0, gt=0, le=120)
    # Set by the Vercel platform ("1"); dev auth is refused there whatever ENVIRONMENT says.
    running_on_vercel: bool = Field(default=False, validation_alias="VERCEL")

    groq_max_retries: int = Field(default=1, ge=0, le=5)

    # --- Telegram -------------------------------------------------------------------------
    # Bot token from @BotFather. Never logged or returned.
    telegram_bot_token: SecretStr | None = None
    # Sent by Telegram in X-Telegram-Bot-Api-Secret-Token on every webhook call (1-256 chars,
    # A-Z a-z 0-9 _ -). The webhook rejects every request while this is unset.
    telegram_webhook_secret: SecretStr | None = None
    # Public HTTPS URL of POST /api/v1/webhooks/telegram, used when registering the webhook.
    telegram_webhook_url: str | None = None
    telegram_api_timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    # Overridable for tests only; production always uses the official Bot API.
    telegram_api_base_url: str = "https://api.telegram.org"
    telegram_link_code_ttl_minutes: int = Field(default=10, ge=1, le=60)
    # Abuse limits, counted from stored updates (no in-memory state on serverless).
    telegram_max_updates_per_minute: int = Field(default=20, ge=1, le=600)
    telegram_max_unlinked_updates_per_hour: int = Field(default=10, ge=1, le=600)

    # --- Notifications ----------------------------------------------------------------------
    notification_max_attempts: int = Field(default=3, ge=1, le=10)
    # Retry-after values above this are not waited for inside a request; the notification
    # stays queued with next_attempt_at for a later delivery run.
    notification_max_inline_retry_seconds: float = Field(default=3.0, ge=0, le=30)

    # --- Agent execution limits ------------------------------------------------------------
    agent_max_iterations: int = Field(default=6, ge=1, le=20)
    agent_max_tool_calls_per_turn: int = Field(default=8, ge=1, le=50)
    agent_turn_timeout_seconds: float = Field(default=90.0, gt=0, le=280)
    agent_default_tool_timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    # Context window budgeting (token counts are estimated, ~4 characters per token).
    context_max_history_messages: int = Field(default=30, ge=0, le=200)
    context_max_history_tokens: int = Field(default=6000, ge=0, le=100_000)
    # Timezone used for "now" when the user profile has none.
    default_timezone: str = "Asia/Dhaka"
    approval_ttl_minutes: int = Field(default=60, ge=1, le=7 * 24 * 60)

    @field_validator(
        "groq_api_key",
        "api_auth_secret",
        "owner_email",
        "telegram_bot_token",
        "telegram_webhook_secret",
        "telegram_webhook_url",
        mode="before",
    )
    @classmethod
    def _blank_secret_is_none(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("groq_model", mode="before")
    @classmethod
    def _blank_model_is_default(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return DEFAULT_GROQ_MODEL
        return value.strip() if isinstance(value, str) else value

    @field_validator("default_timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"Unknown IANA timezone: {value}") from None
        return value

    @property
    def telegram_webhook_secret_ok(self) -> bool:
        """Set, in Telegram's allowed charset, and long enough to resist guessing. A weak
        secret is treated as not configured (the webhook rejects everything) rather than
        failing startup."""
        secret = self.telegram_webhook_secret
        return secret is not None and bool(
            _WEBHOOK_SECRET_PATTERN.fullmatch(secret.get_secret_value())
        )

    @property
    def telegram_api_url(self) -> str:
        """The official Bot API, except in tests (the token must never go anywhere else)."""
        if self.environment == "test":
            return self.telegram_api_base_url.rstrip("/")
        return OFFICIAL_TELEGRAM_API_URL

    @property
    def dev_auth_active(self) -> bool:
        """Dev auth only ever applies in development/test, whatever DEV_AUTH_ENABLED says."""
        return (
            self.dev_auth_enabled
            and self.environment in ("development", "test")
            and not self.running_on_vercel
        )

    @field_validator("database_url", "direct_url", mode="before")
    @classmethod
    def _blank_is_none(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("cors_allowed_origins", mode="before")
    @classmethod
    def _split_origins(cls, value: object) -> object:
        if isinstance(value, str):
            return [origin.strip().rstrip("/") for origin in value.split(",") if origin.strip()]
        return value

    @field_validator("cors_allowed_origins")
    @classmethod
    def _no_wildcard(cls, value: list[str]) -> list[str]:
        if "*" in value:
            raise ValueError("Wildcard CORS origins are not allowed; list exact origins.")
        return value

    @property
    def docs_enabled(self) -> bool:
        return self.environment != "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()


def get_app_settings(request: Request) -> Settings:
    """Route dependency: the Settings instance the running app was created with."""
    settings: Settings = request.app.state.settings
    return settings

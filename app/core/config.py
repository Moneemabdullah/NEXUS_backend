"""Application settings, loaded from environment variables (and a local .env)."""

import re
from functools import lru_cache
from typing import Annotated, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Request
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

APP_VERSION = "0.1.0"
DEFAULT_GROQ_MODEL = "openai/gpt-oss-120b"
OFFICIAL_TELEGRAM_API_URL = "https://api.telegram.org"
# Telegram allows 1-256 chars of A-Z a-z 0-9 _ -; NEXUS requires at least 32.
_WEBHOOK_SECRET_PATTERN = re.compile(r"[A-Za-z0-9_-]{32,256}")
# A Google sync request must end well before Vercel's maxDuration (300 s): budget plus the
# worst overrun (one API request and one token refresh) plus this much post-sync work must
# fit in SYNC_REQUEST_LIMIT_SECONDS. The sync lease (sync_state.DEFAULT_LEASE_SECONDS) is
# longer than budget + 2 * API timeout for every valid configuration.
SYNC_REQUEST_LIMIT_SECONDS = 280.0
SYNC_OVERHEAD_SECONDS = 20.0
# Phase 6: the same request limit bounds one automation tick (budget + two Google calls +
# this overhead) and one document upload (extraction + the agent turn + this overhead).
AUTOMATION_OVERHEAD_SECONDS = 20.0
DOCUMENT_OVERHEAD_SECONDS = 30.0
DEFAULT_GROQ_VISION_MODEL = "qwen/qwen3.8-27b"
# Telegram bots can download at most 20 MB.
DOCUMENT_HARD_MAX_BYTES = 20 * 1024 * 1024
# Automation secrets (CRON_SECRET, AUTOMATION_PINGER_SECRET) count as configured only when
# they match this; a weak value is treated as unset (the tick answers 503).
_AUTOMATION_SECRET_PATTERN = re.compile(r"[A-Za-z0-9_-]{32,256}")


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

    # --- Google OAuth (Calendar, Classroom, Gmail; read-only) -------------------------------
    google_client_id: str | None = None
    # Never logged or returned.
    google_client_secret: SecretStr | None = None
    # Must exactly match an "Authorized redirect URI" of the OAuth client, e.g.
    # https://nexus.example.com/api/v1/integrations/google/callback
    google_redirect_uri: str | None = None
    # One or more Fernet keys, comma-separated. The first encrypts; all decrypt (rotation).
    # Generate: see docs/integrations/google.md ("Encryption key").
    google_token_encryption_key: SecretStr | None = None
    # Where the browser is sent after the OAuth callback (e.g. the admin panel). Optional:
    # without it the callback answers with a small JSON document. Must be https (or
    # http://localhost / http://127.0.0.1 outside production) without user:password@.
    google_oauth_return_url: str | None = None
    # Comma-separated Google account emails allowed to connect (lowercased). Blank: falls
    # back to OWNER_EMAIL; with neither, production refuses to start the OAuth flow.
    google_allowed_account_emails: Annotated[list[str] | None, NoDecode] = None
    google_oauth_state_ttl_minutes: int = Field(default=10, ge=1, le=60)
    google_api_timeout_seconds: float = Field(default=15.0, gt=0, le=60)
    # Wall-clock budget of one explicit synchronization request (Vercel maxDuration is 300).
    # Capped at 200 so a request started just before the budget runs out (bounded by
    # GOOGLE_API_TIMEOUT_SECONDS, at most 60) plus the post-sync work still fits.
    google_sync_budget_seconds: float = Field(default=60.0, gt=0, le=200)
    # Agent tools refresh a source on demand when its last successful sync is older than this.
    google_sync_stale_minutes: int = Field(default=30, ge=1, le=24 * 60)
    gmail_sync_max_messages: int = Field(default=100, ge=1, le=500)
    gmail_sync_lookback_days: int = Field(default=14, ge=1, le=90)
    calendar_sync_past_days: int = Field(default=7, ge=0, le=90)
    calendar_sync_future_days: int = Field(default=60, ge=1, le=365)

    # --- Weather (Open-Meteo, no key) ----------------------------------------------------
    # A place name ("Dhaka") resolved with Open-Meteo geocoding, or "latitude,longitude".
    weather_default_location: str | None = None
    # IANA timezone for forecasts; defaults to DEFAULT_TIMEZONE.
    weather_timezone: str | None = None
    weather_cache_minutes: int = Field(default=30, ge=1, le=24 * 60)
    weather_api_timeout_seconds: float = Field(default=8.0, gt=0, le=30)

    # --- Agent execution limits ------------------------------------------------------------
    agent_max_iterations: int = Field(default=6, ge=1, le=20)
    agent_max_tool_calls_per_turn: int = Field(default=8, ge=1, le=50)
    agent_turn_timeout_seconds: float = Field(default=90.0, gt=0, le=280)
    agent_default_tool_timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    # Estimated tokens of tool definitions sent per model call; 0 sends every tool. The
    # provider rejects a request over the model's limit (Groq free tier: about 8000 tokens
    # for prompt plus max_tokens), and all tools together exceed that.
    agent_tool_budget_tokens: int = Field(default=3200, ge=0, le=100_000)
    # Context window budgeting (token counts are estimated, ~4 characters per token).
    context_max_history_messages: int = Field(default=30, ge=0, le=200)
    context_max_history_tokens: int = Field(default=2000, ge=0, le=100_000)
    # Timezone used for "now" when the user profile has none.
    default_timezone: str = "Asia/Dhaka"
    approval_ttl_minutes: int = Field(default=60, ge=1, le=7 * 24 * 60)

    # --- Phase 6: durable automation (HTTP ticks; no background workers) ---------------------
    # Bearer secret Vercel Cron / Vercel Schedules send to /api/v1/automation/tick. Only
    # usable when it matches [A-Za-z0-9_-]{32,256}. Never logged or returned.
    cron_secret: SecretStr | None = None
    # Bearer secret of an external pinger (e.g. cron-job.org); same rules as CRON_SECRET.
    automation_pinger_secret: SecretStr | None = None
    # false: the tick answers {ok: true, disabled: true} and runs nothing.
    automation_enabled: bool = True
    # Wall-clock budget of one tick (see the request-limit validator below).
    automation_tick_budget_seconds: float = Field(default=25.0, ge=5, le=240)
    automation_max_ticks_per_minute: int = Field(default=6, ge=1, le=60)
    # Consecutive failures after which a job is reported in /automation/failures.
    automation_max_job_attempts: int = Field(default=5, ge=1, le=50)
    automation_retry_base_seconds: float = Field(default=60.0, ge=1, le=3600)
    automation_retry_max_seconds: float = Field(default=3600.0, ge=1, le=24 * 3600)
    # Budget of the reminder dispatch run after an owner's Telegram message (0 disables it).
    automation_opportunistic_budget_seconds: float = Field(default=5.0, ge=0, le=30)
    automation_run_retention_days: int = Field(default=30, ge=1, le=365)

    # --- Phase 6: reminders, monitoring, briefings, planning ---------------------------------
    # Local hour whole-day reminder offsets snap to ("3 days before" -> 09:00).
    reminder_default_hour: int = Field(default=9, ge=0, le=23)
    # A reminder more than this late is expired instead of sent.
    reminder_max_lateness_minutes: int = Field(default=720, ge=1, le=7 * 24 * 60)
    reminder_dispatch_batch: int = Field(default=25, ge=1, le=200)
    monitor_max_notifications_per_run: int = Field(default=5, ge=1, le=50)
    # Optional one-call AI focus note in the briefing/report (needs GROQ_API_KEY).
    briefing_ai_summary: bool = True
    briefing_ai_timeout_seconds: float = Field(default=15.0, gt=0, le=60)
    planning_max_tasks: int = Field(default=200, ge=1, le=1000)

    # --- Phase 6: document import (Telegram photos/PDFs) -------------------------------------
    document_max_uploads_per_hour: int = Field(default=10, ge=1, le=100)
    # Download cap; Telegram bots cannot download more than 20 MB.
    document_max_bytes: int = Field(default=8 * 1024 * 1024, ge=1024, le=DOCUMENT_HARD_MAX_BYTES)
    document_max_pdf_pages: int = Field(default=10, ge=1, le=50)
    # Extraction time budget inside the webhook request (see the request-limit validator).
    document_extraction_budget_seconds: float = Field(default=90.0, ge=5, le=240)
    # Model for text extraction. Blank/unset: GROQ_MODEL (see groq_extraction_model_name).
    groq_extraction_model: str | None = None
    # Vision model for images and scanned pages. Set but blank: images are politely refused.
    groq_vision_model: str | None = DEFAULT_GROQ_VISION_MODEL

    @field_validator(
        "groq_api_key",
        "api_auth_secret",
        "owner_email",
        "telegram_bot_token",
        "telegram_webhook_secret",
        "telegram_webhook_url",
        "google_client_id",
        "google_client_secret",
        "google_redirect_uri",
        "google_token_encryption_key",
        "google_oauth_return_url",
        "weather_default_location",
        "weather_timezone",
        "cron_secret",
        "automation_pinger_secret",
        "groq_extraction_model",
        "groq_vision_model",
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

    @field_validator("weather_timezone")
    @classmethod
    def _valid_weather_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"Unknown IANA timezone: {value}") from None
        return value

    @field_validator("google_allowed_account_emails", mode="before")
    @classmethod
    def _split_allowed_accounts(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.split(",")
        if isinstance(value, list | tuple):
            emails = [str(v).strip().lower() for v in value if str(v).strip()]
            return emails or None
        return value

    @property
    def google_allowed_accounts(self) -> frozenset[str] | None:
        """Google account emails allowed to connect: GOOGLE_ALLOWED_ACCOUNT_EMAILS, else
        OWNER_EMAIL (lowercased); None when neither is set (any account)."""
        if self.google_allowed_account_emails:
            return frozenset(self.google_allowed_account_emails)
        if self.owner_email and self.owner_email.strip():
            return frozenset({self.owner_email.strip().lower()})
        return None

    @property
    def google_oauth_return_url_ok(self) -> bool:
        """GOOGLE_OAUTH_RETURN_URL is unset, or https with a host (http only for localhost /
        127.0.0.1 outside production), never with user:password@."""
        if self.google_oauth_return_url is None:
            return True
        try:
            parsed = urlsplit(self.google_oauth_return_url.strip())
            hostname = parsed.hostname
        except ValueError:
            return False
        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
            return False
        secure = parsed.scheme == "https" and bool(hostname)
        local = (
            parsed.scheme == "http"
            and hostname in ("localhost", "127.0.0.1")
            and self.environment != "production"
        )
        return secure or local

    @property
    def google_oauth_configured(self) -> bool:
        """Client id, secret and an https (or local http) redirect URI are all set."""
        parsed = urlsplit(self.google_redirect_uri or "")
        secure = parsed.scheme == "https" and bool(parsed.hostname)
        local = (
            parsed.scheme == "http"
            and parsed.hostname in ("localhost", "127.0.0.1")
            and not parsed.username
            and not parsed.password
            and self.environment != "production"
        )
        return bool(self.google_client_id and self.google_client_secret and (secure or local))

    @property
    def google_encryption_keys(self) -> list[str]:
        """The configured Fernet keys, first = primary. Validity is checked by the cipher."""
        raw = self.google_token_encryption_key
        if raw is None:
            return []
        return [k.strip() for k in raw.get_secret_value().split(",") if k.strip()]

    @property
    def effective_weather_timezone(self) -> str:
        return self.weather_timezone or self.default_timezone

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

    @model_validator(mode="after")
    def _sync_fits_request_limit(self) -> "Settings":
        # The budget is checked between HTTP calls, so a sync can overrun it by one Google
        # request plus one token refresh (each bounded by the API timeout); the remaining
        # work (deadline refresh, notifications) gets SYNC_OVERHEAD_SECONDS.
        worst = (
            self.google_sync_budget_seconds
            + 2 * self.google_api_timeout_seconds
            + SYNC_OVERHEAD_SECONDS
        )
        if worst > SYNC_REQUEST_LIMIT_SECONDS:
            raise ValueError(
                "GOOGLE_SYNC_BUDGET_SECONDS + 2 * GOOGLE_API_TIMEOUT_SECONDS + "
                f"{SYNC_OVERHEAD_SECONDS:g} must be at most {SYNC_REQUEST_LIMIT_SECONDS:g} "
                "seconds (Vercel's maxDuration is 300)."
            )
        return self

    @model_validator(mode="after")
    def _phase6_budgets_fit_request_limit(self) -> "Settings":
        # A tick can overrun its budget by one Google request plus one token refresh.
        tick = (
            self.automation_tick_budget_seconds
            + 2 * self.google_api_timeout_seconds
            + AUTOMATION_OVERHEAD_SECONDS
        )
        if tick > SYNC_REQUEST_LIMIT_SECONDS:
            raise ValueError(
                "AUTOMATION_TICK_BUDGET_SECONDS + 2 * GOOGLE_API_TIMEOUT_SECONDS + "
                f"{AUTOMATION_OVERHEAD_SECONDS:g} must be at most "
                f"{SYNC_REQUEST_LIMIT_SECONDS:g} seconds (Vercel's maxDuration is 300)."
            )
        # A document upload runs extraction and then an agent turn in one webhook request.
        document = (
            self.document_extraction_budget_seconds
            + self.agent_turn_timeout_seconds
            + DOCUMENT_OVERHEAD_SECONDS
        )
        if document > SYNC_REQUEST_LIMIT_SECONDS:
            raise ValueError(
                "DOCUMENT_EXTRACTION_BUDGET_SECONDS + AGENT_TURN_TIMEOUT_SECONDS + "
                f"{DOCUMENT_OVERHEAD_SECONDS:g} must be at most "
                f"{SYNC_REQUEST_LIMIT_SECONDS:g} seconds (Vercel's maxDuration is 300)."
            )
        if self.automation_retry_max_seconds < self.automation_retry_base_seconds:
            raise ValueError(
                "AUTOMATION_RETRY_MAX_SECONDS must be at least AUTOMATION_RETRY_BASE_SECONDS."
            )
        return self

    @staticmethod
    def _automation_secret_ok(secret: SecretStr | None) -> bool:
        return secret is not None and bool(
            _AUTOMATION_SECRET_PATTERN.fullmatch(secret.get_secret_value())
        )

    @property
    def cron_secret_ok(self) -> bool:
        """CRON_SECRET is set and strong enough ([A-Za-z0-9_-]{32,256}); otherwise the tick
        endpoint does not accept it."""
        return self._automation_secret_ok(self.cron_secret)

    @property
    def pinger_secret_ok(self) -> bool:
        """AUTOMATION_PINGER_SECRET is set and strong enough (same rule as CRON_SECRET)."""
        return self._automation_secret_ok(self.automation_pinger_secret)

    @property
    def automation_configured(self) -> bool:
        """At least one usable tick secret exists."""
        return self.cron_secret_ok or self.pinger_secret_ok

    @property
    def groq_extraction_model_name(self) -> str:
        """Model for document text extraction: GROQ_EXTRACTION_MODEL, else GROQ_MODEL."""
        return self.groq_extraction_model or self.groq_model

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

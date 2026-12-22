"""Application settings, loaded from environment variables (and a local .env)."""

from functools import lru_cache
from typing import Annotated, Literal

from fastapi import Request
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

APP_VERSION = "0.1.0"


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

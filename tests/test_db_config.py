"""Database configuration: URL parsing, redaction, missing config, lazy engine."""

from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine

import app.database.engine as engine_module
from app.database import DatabaseConfigError, get_engine, get_session_factory
from app.database.engine import build_engine, dispose_engine
from app.database.url import redact, to_sqlalchemy_url
from app.factory import create_app
from tests.conftest import client_for, make_settings

PASSWORD = "s3cr3t-Pa55"  # noqa: S105  (fake)
NEON_LIKE = (
    f"postgresql://owner:{PASSWORD}@ep-fake-123456-pooler.us-east-2.aws.neon.invalid/appdb"
    "?sslmode=require&channel_binding=require"
)


@pytest.mark.parametrize("value", ["", "   "])
def test_blank_database_urls_are_none(value: str) -> None:
    settings = make_settings(database_url=value, direct_url=value)
    assert settings.database_url is None
    assert settings.direct_url is None


def test_database_url_unset_by_default() -> None:
    settings = make_settings()
    assert settings.database_url is None
    assert settings.direct_url is None


def test_database_url_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", NEON_LIKE)
    settings = make_settings()
    assert settings.database_url is not None
    assert settings.database_url.get_secret_value() == NEON_LIKE


def test_settings_repr_does_not_leak_password() -> None:
    settings = make_settings(database_url=NEON_LIKE, direct_url=NEON_LIKE)
    assert PASSWORD not in repr(settings)
    assert PASSWORD not in str(settings)
    assert PASSWORD not in settings.model_dump_json()


def test_build_engine_without_url_raises_actionable_error() -> None:
    with pytest.raises(DatabaseConfigError) as exc_info:
        build_engine(make_settings())
    message = str(exc_info.value)
    assert "DATABASE_URL" in message
    assert ".env.example" in message


def test_get_engine_without_url_raises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)  # no .env here, so get_settings() sees no DATABASE_URL
    with pytest.raises(DatabaseConfigError):
        get_engine()
    assert engine_module._engine is None


@pytest.mark.parametrize("scheme", ["postgres", "postgresql", "postgresql+psycopg"])
def test_to_sqlalchemy_url_selects_psycopg(scheme: str) -> None:
    url = to_sqlalchemy_url(f"{scheme}://u:p@db.example.invalid:5433/app", env_var="X")
    assert url.drivername == "postgresql+psycopg"
    assert url.host == "db.example.invalid"
    assert url.port == 5433
    assert url.database == "app"
    assert url.username == "u"
    assert url.password == "p"  # noqa: S105


def test_to_sqlalchemy_url_keeps_ssl_query_params() -> None:
    url = to_sqlalchemy_url(NEON_LIKE, env_var="DATABASE_URL")
    assert url.query["sslmode"] == "require"
    assert url.query["channel_binding"] == "require"


def test_to_sqlalchemy_url_strips_whitespace() -> None:
    url = to_sqlalchemy_url(f"  {NEON_LIKE}\n", env_var="DATABASE_URL")
    assert url.database == "appdb"


@pytest.mark.parametrize(
    "raw",
    [
        "mysql://u:p@host/db",
        "sqlite:///nexus.db",
        "postgresql+asyncpg://u:p@host/db",
    ],
)
def test_to_sqlalchemy_url_rejects_non_postgres(raw: str) -> None:
    with pytest.raises(DatabaseConfigError, match="must be a PostgreSQL URL"):
        to_sqlalchemy_url(raw, env_var="DATABASE_URL")


@pytest.mark.parametrize("raw", ["postgresql://u:p@/db", "postgresql://u:p@host", "postgresql://"])
def test_to_sqlalchemy_url_requires_host_and_database(raw: str) -> None:
    with pytest.raises(DatabaseConfigError, match="host and a database"):
        to_sqlalchemy_url(raw, env_var="DATABASE_URL")


def test_to_sqlalchemy_url_rejects_garbage_without_echoing_it() -> None:
    with pytest.raises(DatabaseConfigError) as exc_info:
        to_sqlalchemy_url(f"not a url {PASSWORD}", env_var="DATABASE_URL")
    assert PASSWORD not in str(exc_info.value)
    assert exc_info.value.__cause__ is None


def test_error_messages_never_contain_password() -> None:
    with pytest.raises(DatabaseConfigError) as exc_info:
        to_sqlalchemy_url(f"mysql://u:{PASSWORD}@host/db", env_var="DATABASE_URL")
    assert PASSWORD not in str(exc_info.value)


def test_redact_hides_password() -> None:
    url = to_sqlalchemy_url(NEON_LIKE, env_var="DATABASE_URL")
    rendered = redact(url)
    assert PASSWORD not in rendered
    assert "***" in rendered
    assert "ep-fake-123456-pooler" in rendered


async def test_build_engine_is_lazy_and_uses_psycopg() -> None:
    """Creating the engine must not open a connection (the host does not exist)."""
    engine = get_engine(make_settings(database_url=NEON_LIKE))
    try:
        assert isinstance(engine, AsyncEngine)
        assert engine.url.drivername == "postgresql+psycopg"
        assert PASSWORD not in repr(engine)
        assert get_engine() is engine  # cached for the process
        assert get_session_factory() is get_session_factory()
    finally:
        await dispose_engine()
    assert engine_module._engine is None
    assert engine_module._session_factory is None


async def test_dispose_engine_is_safe_without_engine() -> None:
    await dispose_engine()
    await dispose_engine()
    assert engine_module._engine is None


async def test_app_import_and_creation_do_not_create_engine() -> None:
    import app.main  # noqa: F401

    application = create_app(make_settings(database_url=NEON_LIKE))
    assert engine_module._engine is None

    async with client_for(application) as client:
        assert isinstance(client, AsyncClient)
        response = await client.get("/health")
    assert response.status_code == 200
    assert engine_module._engine is None

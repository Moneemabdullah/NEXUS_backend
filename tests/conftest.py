"""Shared fixtures: apps are built from explicit Settings so tests ignore the developer's .env."""

import logging
import os
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import pytest
import structlog
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool, StaticPool
from structlog._config import BoundLoggerLazyProxy

from app.core.config import Settings, get_settings
from app.database.engine import dispose_engine
from app.factory import create_app

# Tests never read the developer's .env: a bad local value (e.g. an invalid WEATHER_TIMEZONE)
# must not break the suite, and real secrets must never reach a test. This covers every
# implicit Settings() too (get_settings(), the lazy engine, `import app.main`). Tests that need
# a dotenv file pass `_env_file=` explicitly, which still works.
Settings.model_config["env_file"] = None


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {"environment": "test", "log_json": True, "log_level": "WARNING"}
    values.update(overrides)
    return Settings(_env_file=None, **values)


def build_app(**overrides: Any) -> FastAPI:
    settings = make_settings(**overrides)
    application = create_app(settings)
    return application


@pytest.fixture
def app_factory() -> Callable[..., FastAPI]:
    return build_app


@pytest.fixture
def app() -> FastAPI:
    return build_app()


def client_for(application: FastAPI, *, raise_app_exceptions: bool = True) -> AsyncClient:
    transport = ASGITransport(app=application, raise_app_exceptions=raise_app_exceptions)
    return AsyncClient(transport=transport, base_url="http://testserver")


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with client_for(app) as ac:
        yield ac


# --- Phase 2: database isolation -------------------------------------------------------------

# Postgres-only tests read a disposable server URL from here; they are skipped when it is unset.
# NEVER point this at Neon or any database whose data matters: tests create and drop databases.
TEST_DATABASE_URL_ENV = "TEST_DATABASE_URL"


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        f"postgres: needs a disposable PostgreSQL server in ${TEST_DATABASE_URL_ENV} "
        "(skipped when unset)",
    )


# Real credentials that may sit in the developer's environment. Tests never see them.
ISOLATED_ENV_VARS = (
    "DATABASE_URL",
    "DIRECT_URL",
    "GROQ_API_KEY",
    "GROQ_MODEL",
    "API_AUTH_SECRET",
    "OWNER_EMAIL",
    "DEV_AUTH_ENABLED",
    "VERCEL",  # set on the Vercel platform; disables dev auth
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_WEBHOOK_SECRET",
    "TELEGRAM_WEBHOOK_URL",
    "GOOGLE_CLIENT_ID",
    "GOOGLE_CLIENT_SECRET",
    "GOOGLE_REDIRECT_URI",
    "GOOGLE_TOKEN_ENCRYPTION_KEY",
    "GOOGLE_OAUTH_RETURN_URL",
    "GOOGLE_ALLOWED_ACCOUNT_EMAILS",
    "WEATHER_DEFAULT_LOCATION",
    "WEATHER_TIMEZONE",
    # Phase 6
    "CRON_SECRET",
    "AUTOMATION_PINGER_SECRET",
    "AUTOMATION_ENABLED",
    "AUTOMATION_TICK_BUDGET_SECONDS",
    "AUTOMATION_MAX_TICKS_PER_MINUTE",
    "AUTOMATION_MAX_JOB_ATTEMPTS",
    "AUTOMATION_RETRY_BASE_SECONDS",
    "AUTOMATION_RETRY_MAX_SECONDS",
    "AUTOMATION_OPPORTUNISTIC_BUDGET_SECONDS",
    "AUTOMATION_RUN_RETENTION_DAYS",
    "REMINDER_DEFAULT_HOUR",
    "REMINDER_MAX_LATENESS_MINUTES",
    "REMINDER_DISPATCH_BATCH",
    "MONITOR_MAX_NOTIFICATIONS_PER_RUN",
    "BRIEFING_AI_SUMMARY",
    "BRIEFING_AI_TIMEOUT_SECONDS",
    "PLANNING_MAX_TASKS",
    "DOCUMENT_MAX_UPLOADS_PER_HOUR",
    "DOCUMENT_MAX_BYTES",
    "DOCUMENT_MAX_PDF_PAGES",
    "DOCUMENT_EXTRACTION_BUDGET_SECONDS",
    "GROQ_EXTRACTION_MODEL",
    "GROQ_VISION_MODEL",
)


@pytest.fixture(autouse=True)
async def _isolate_database_state(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """Keep real credentials out of tests and reset the lazy engine between tests.

    The developer's .env may hold production Neon URLs; tests must never see them through the
    environment or through a cached Settings instance.
    """
    for var in ISOLATED_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    get_settings.cache_clear()
    await dispose_engine()
    yield
    get_settings.cache_clear()
    await dispose_engine()


# --- logging isolation -----------------------------------------------------------------------

_APP_STDLIB_LOGGERS = ("httpx", "httpcore")


def _reset_structlog() -> None:
    """Return structlog to its defaults and drop loggers cached under an app's config.

    ``create_app`` -> ``configure_logging`` installs a WARNING-level filtering wrapper class and
    ``cache_logger_on_first_use=True``. Both are process-global, so without a reset they leak
    into later tests: a test logger built with ``structlog.wrap_logger(...)`` inherits the
    filtering wrapper (info events vanish), and module-level ``get_logger()`` proxies that were
    used once stay bound to stale processors, so ``capture_logs`` never sees their events.
    """
    structlog.reset_defaults()
    for name, module in list(sys.modules.items()):
        if module is None or not (name == "app" or name.startswith("app.")):
            continue
        for value in list(vars(module).values()):
            # A cached proxy stores its assembled logger as an instance-level ``bind``.
            if isinstance(value, BoundLoggerLazyProxy) and "bind" in vars(value):
                del value.bind


@pytest.fixture(autouse=True)
def _isolate_logging_config() -> Iterator[None]:
    levels = {name: logging.getLogger(name).level for name in _APP_STDLIB_LOGGERS}
    _reset_structlog()
    yield
    _reset_structlog()
    for name, level in levels.items():
        logging.getLogger(name).setLevel(level)


# --- Phase 3: database sessions for agent/tool tests ----------------------------------------


def _enable_sqlite_fks(dbapi_connection: Any, _record: Any) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


async def create_sqlite_engine() -> AsyncEngine:
    """In-memory SQLite with every table created and foreign keys enforced."""
    import app.models  # noqa: F401  (registers every table)
    from app.database.base import Base

    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    event.listen(engine.sync_engine, "connect", _enable_sqlite_fks)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine


@pytest.fixture(scope="session")
def migrated_postgres_url() -> Iterator[URL]:
    """One throwaway database migrated to head, shared by the async Postgres tests."""
    raw = os.environ.get(TEST_DATABASE_URL_ENV)
    if not raw:
        pytest.skip(
            f"{TEST_DATABASE_URL_ENV} is not set; PostgreSQL tests need a disposable server"
        )
    from alembic import command

    from app.database.url import to_sqlalchemy_url
    from tests.test_db_postgres import alembic_config, temporary_database

    url = to_sqlalchemy_url(raw, env_var=TEST_DATABASE_URL_ENV)
    if url.host and "neon" in url.host:
        pytest.fail(f"{TEST_DATABASE_URL_ENV} must not point at Neon; use a disposable server")
    with temporary_database(url) as db_url:
        command.upgrade(alembic_config(db_url), "head")
        yield db_url


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)])
async def session_factory(
    request: pytest.FixtureRequest,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Session factory on SQLite and (when $TEST_DATABASE_URL is set) on migrated PostgreSQL.

    PostgreSQL tables are truncated after each test, so tests may commit freely.
    """
    if request.param == "sqlite":
        engine = await create_sqlite_engine()
    else:
        url: URL = request.getfixturevalue("migrated_postgres_url")
        engine = create_async_engine(url, poolclass=NullPool)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        if request.param == "postgres":
            from app.database.base import Base

            tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
            async with engine.begin() as conn:
                await conn.execute(text(f"TRUNCATE {tables} CASCADE"))
        await engine.dispose()


@pytest.fixture
async def db_session(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    async with session_factory() as session:
        yield session


@pytest.fixture
async def sqlite_session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = await create_sqlite_engine()
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()

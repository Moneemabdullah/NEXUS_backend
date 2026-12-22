"""Shared fixtures: apps are built from explicit Settings so tests ignore the developer's .env."""

from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings, get_settings
from app.database.engine import dispose_engine
from app.main import create_app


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


@pytest.fixture(autouse=True)
async def _isolate_database_state(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """Keep real credentials out of tests and reset the lazy engine between tests.

    The developer's .env may hold production Neon URLs; tests must never see them through the
    environment or through a cached Settings instance.
    """
    for var in ("DATABASE_URL", "DIRECT_URL"):
        monkeypatch.delenv(var, raising=False)
    get_settings.cache_clear()
    await dispose_engine()
    yield
    get_settings.cache_clear()
    await dispose_engine()

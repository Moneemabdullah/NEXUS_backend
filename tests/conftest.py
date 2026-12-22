"""Shared fixtures: apps are built from explicit Settings so tests ignore the developer's .env."""

from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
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

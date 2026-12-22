"""The get_db_session FastAPI dependency: one session per request, rollback on error, close."""

from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.database.session as session_module
from app.database import DbSession
from app.factory import create_app
from tests.conftest import client_for, make_settings


class FakeSession:
    def __init__(self) -> None:
        self.events: list[str] = []

    async def __aenter__(self) -> "FakeSession":
        self.events.append("open")
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.events.append("close")

    async def rollback(self) -> None:
        self.events.append("rollback")


class FakeFactory:
    def __init__(self) -> None:
        self.sessions: list[FakeSession] = []
        self.settings_seen: list[Any] = []

    def __call__(self) -> FakeSession:
        session = FakeSession()
        self.sessions.append(session)
        return session


class Boom(Exception):
    pass


def _app_with_routes() -> FastAPI:
    application = create_app(make_settings())

    @application.get("/_db/ok")
    async def ok(session: DbSession) -> dict[str, str]:
        assert "open" in session.events  # type: ignore[attr-defined]
        return {"session": type(session).__name__}

    @application.get("/_db/boom")
    async def boom(session: DbSession) -> dict[str, str]:
        raise Boom("handler failed")

    return application


@pytest.fixture
def fake_factory(monkeypatch: pytest.MonkeyPatch) -> FakeFactory:
    factory = FakeFactory()

    def get_factory(settings: Any = None) -> FakeFactory:
        factory.settings_seen.append(settings)
        return factory

    monkeypatch.setattr(session_module, "get_session_factory", get_factory)
    return factory


async def test_session_yielded_and_closed(fake_factory: FakeFactory) -> None:
    application = _app_with_routes()
    async with client_for(application) as client:
        response = await client.get("/_db/ok")

    assert response.status_code == 200
    assert response.json() == {"session": "FakeSession"}
    (session,) = fake_factory.sessions
    assert session.events == ["open", "close"]
    # The dependency passes the app's own Settings, not the env-cached ones.
    assert fake_factory.settings_seen == [application.state.settings]


async def test_session_rolled_back_and_closed_on_error(fake_factory: FakeFactory) -> None:
    async with client_for(_app_with_routes(), raise_app_exceptions=False) as client:
        response = await client.get("/_db/boom")

    assert response.status_code == 500
    (session,) = fake_factory.sessions
    assert session.events == ["open", "rollback", "close"]


async def test_each_request_gets_its_own_session(fake_factory: FakeFactory) -> None:
    async with client_for(_app_with_routes()) as client:
        await client.get("/_db/ok")
        await client.get("/_db/ok")
    assert len(fake_factory.sessions) == 2
    assert all(s.events == ["open", "close"] for s in fake_factory.sessions)


@pytest.fixture
async def sqlite_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite://")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(session_module, "get_session_factory", lambda settings=None: factory)
    yield factory
    await engine.dispose()


async def test_real_async_session_through_dependency(
    sqlite_factory: async_sessionmaker[AsyncSession],
) -> None:
    captured: list[AsyncSession] = []
    application = create_app(make_settings())

    @application.get("/_db/select")
    async def select_one(session: DbSession) -> dict[str, int]:
        captured.append(session)
        value = (await session.execute(text("SELECT 1"))).scalar_one()
        assert session.in_transaction()
        return {"value": value}

    async with client_for(application) as client:
        response = await client.get("/_db/select")

    assert response.json() == {"value": 1}
    (session,) = captured
    # Closed: the transaction was released and the session holds no connection.
    assert not session.in_transaction()

"""get_current_user: bearer secret for the owner, dev header only in development/test."""

from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.database.session as db_session_module
from app.core.auth import DEV_USER_HEADER, CurrentUser
from app.factory import create_app
from app.models import User
from tests.conftest import client_for, make_settings

SECRET = "test-shared-secret-9f8e7d6c5b4a"  # noqa: S105  (test-only value)
OWNER = "owner@example.com"

Factory = async_sessionmaker[AsyncSession]
ClientMaker = Callable[..., AsyncClient]


def build_auth_app(**overrides: Any) -> FastAPI:
    application = create_app(make_settings(**overrides))

    @application.get("/whoami")
    async def whoami(user: CurrentUser) -> dict[str, str]:
        return {"id": str(user.id), "email": user.email}

    return application


@pytest.fixture
def factory(sqlite_session_factory: Factory, monkeypatch: pytest.MonkeyPatch) -> Factory:
    monkeypatch.setattr(
        db_session_module, "get_session_factory", lambda *a, **k: sqlite_session_factory
    )
    return sqlite_session_factory


@pytest.fixture
async def make_client(factory: Factory) -> AsyncIterator[ClientMaker]:
    clients: list[AsyncClient] = []

    def _make(**overrides: Any) -> AsyncClient:
        client = client_for(build_auth_app(**overrides))
        clients.append(client)
        return client

    yield _make
    for client in clients:
        await client.aclose()


async def user_count(factory: Factory) -> int:
    async with factory() as session:
        return int(await session.scalar(select(func.count()).select_from(User)) or 0)


def assert_unauthorized(response: Response) -> None:
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json()["error"]["code"] == "unauthorized"


def assert_secret_absent(response: Response) -> None:
    assert SECRET not in response.text
    assert all(SECRET not in value for value in response.headers.values())


def bearer(token: str = SECRET) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def test_no_credentials(make_client: ClientMaker) -> None:
    client = make_client(api_auth_secret=SECRET, owner_email=OWNER)
    response = await client.get("/whoami")
    assert_unauthorized(response)
    assert response.json()["error"]["message"] == "Authentication required."


async def test_bearer_resolves_owner_created_once(
    make_client: ClientMaker, factory: Factory
) -> None:
    client = make_client(api_auth_secret=SECRET, owner_email=OWNER)
    first = await client.get("/whoami", headers=bearer())
    assert first.status_code == 200
    assert first.json()["email"] == OWNER
    assert_secret_absent(first)
    second = await client.get("/whoami", headers={"Authorization": f"bearer {SECRET}"})
    assert second.status_code == 200
    assert second.json()["id"] == first.json()["id"]
    assert await user_count(factory) == 1


async def test_owner_email_matched_case_insensitively(
    make_client: ClientMaker, factory: Factory
) -> None:
    async with factory() as session:
        existing = User(email=OWNER)
        session.add(existing)
        await session.commit()
    client = make_client(api_auth_secret=SECRET, owner_email="Owner@Example.COM")
    response = await client.get("/whoami", headers=bearer())
    assert response.status_code == 200
    assert response.json()["id"] == str(existing.id)
    assert await user_count(factory) == 1


async def test_new_owner_stored_lowercase(make_client: ClientMaker) -> None:
    client = make_client(api_auth_secret=SECRET, owner_email="  Owner@Example.com ")
    response = await client.get("/whoami", headers=bearer())
    assert response.status_code == 200
    assert response.json()["email"] == OWNER


@pytest.mark.parametrize("token", ["wrong", SECRET + "x", SECRET[:-1], SECRET.upper()])
async def test_wrong_token(make_client: ClientMaker, factory: Factory, token: str) -> None:
    client = make_client(api_auth_secret=SECRET, owner_email=OWNER)
    response = await client.get("/whoami", headers=bearer(token))
    assert_unauthorized(response)
    assert response.json()["error"]["message"] == "Invalid credentials."
    assert_secret_absent(response)
    assert await user_count(factory) == 0


@pytest.mark.parametrize(
    "header", ["Basic dXNlcjpwYXNz", "Bearer", "Bearer    ", SECRET, f"Token {SECRET}"]
)
async def test_malformed_authorization_header(make_client: ClientMaker, header: str) -> None:
    client = make_client(api_auth_secret=SECRET, owner_email=OWNER)
    response = await client.get("/whoami", headers={"Authorization": header})
    assert_unauthorized(response)
    assert "Malformed Authorization header" in response.json()["error"]["message"]
    assert_secret_absent(response)


async def test_bearer_when_secret_unset(make_client: ClientMaker) -> None:
    client = make_client(owner_email=OWNER)
    response = await client.get("/whoami", headers=bearer())
    assert_unauthorized(response)
    assert "not configured" in response.json()["error"]["message"]


async def test_blank_secret_treated_as_unset(make_client: ClientMaker) -> None:
    client = make_client(api_auth_secret="   ", owner_email=OWNER)  # noqa: S106
    response = await client.get("/whoami", headers=bearer("   x"))
    assert_unauthorized(response)


async def test_secret_without_owner_email_is_503(
    make_client: ClientMaker, factory: Factory
) -> None:
    client = make_client(api_auth_secret=SECRET)
    response = await client.get("/whoami", headers=bearer())
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "auth_not_configured"
    assert "www-authenticate" not in response.headers
    assert_secret_absent(response)
    assert await user_count(factory) == 0


async def test_wrong_token_without_owner_email_is_401_not_503(make_client: ClientMaker) -> None:
    client = make_client(api_auth_secret=SECRET)
    response = await client.get("/whoami", headers=bearer("nope"))
    assert_unauthorized(response)


@pytest.mark.parametrize("environment", ["development", "test"])
async def test_dev_header_works_when_enabled(
    make_client: ClientMaker, factory: Factory, environment: str
) -> None:
    client = make_client(environment=environment, dev_auth_enabled=True)
    response = await client.get("/whoami", headers={DEV_USER_HEADER: "Dev@Example.com"})
    assert response.status_code == 200
    assert response.json()["email"] == "dev@example.com"
    again = await client.get("/whoami", headers={DEV_USER_HEADER: "dev@example.com"})
    assert again.json()["id"] == response.json()["id"]
    assert await user_count(factory) == 1


async def test_dev_header_ignored_when_disabled(make_client: ClientMaker) -> None:
    client = make_client(environment="development", dev_auth_enabled=False)
    response = await client.get("/whoami", headers={DEV_USER_HEADER: "dev@example.com"})
    assert_unauthorized(response)


async def test_dev_header_ignored_on_vercel(
    make_client: ClientMaker, factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERCEL", "1")
    client = make_client(environment="development", dev_auth_enabled=True)
    response = await client.get("/whoami", headers={DEV_USER_HEADER: "dev@example.com"})
    assert_unauthorized(response)
    assert await user_count(factory) == 0


@pytest.mark.parametrize("environment", ["production", "preview"])
async def test_dev_header_ignored_outside_dev(
    make_client: ClientMaker, factory: Factory, environment: str
) -> None:
    client = make_client(environment=environment, dev_auth_enabled=True)
    response = await client.get("/whoami", headers={DEV_USER_HEADER: "dev@example.com"})
    assert_unauthorized(response)
    assert response.json()["error"]["message"] == "Authentication required."
    assert await user_count(factory) == 0


@pytest.mark.parametrize("email", ["not-an-email", "a@b", "two@@example.com", "sp ace@example.com"])
async def test_invalid_dev_email(make_client: ClientMaker, factory: Factory, email: str) -> None:
    client = make_client(dev_auth_enabled=True)
    response = await client.get("/whoami", headers={DEV_USER_HEADER: email})
    assert_unauthorized(response)
    assert await user_count(factory) == 0


async def test_bearer_takes_precedence_over_dev_header(make_client: ClientMaker) -> None:
    client = make_client(api_auth_secret=SECRET, owner_email=OWNER, dev_auth_enabled=True)
    response = await client.get("/whoami", headers={**bearer(), DEV_USER_HEADER: "dev@example.com"})
    assert response.json()["email"] == OWNER
    wrong = await client.get(
        "/whoami", headers={**bearer("bad"), DEV_USER_HEADER: "dev@example.com"}
    )
    assert_unauthorized(wrong)


async def test_inactive_user_rejected(make_client: ClientMaker, factory: Factory) -> None:
    async with factory() as session:
        session.add(User(email=OWNER, is_active=False))
        session.add(User(email="dev@example.com", is_active=False))
        await session.commit()
    client = make_client(api_auth_secret=SECRET, owner_email=OWNER, dev_auth_enabled=True)
    for headers in (bearer(), {DEV_USER_HEADER: "dev@example.com"}):
        response = await client.get("/whoami", headers=headers)
        assert_unauthorized(response)
        assert response.json()["error"]["message"] == "This account is disabled."
        assert_secret_absent(response)


def test_dev_auth_active_only_in_development_and_test() -> None:
    assert make_settings(dev_auth_enabled=True, environment="development").dev_auth_active
    assert make_settings(dev_auth_enabled=True, environment="test").dev_auth_active
    assert not make_settings(dev_auth_enabled=True, environment="preview").dev_auth_active
    assert not make_settings(dev_auth_enabled=True, environment="production").dev_auth_active
    assert not make_settings(dev_auth_enabled=False).dev_auth_active

from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from app.core.errors import NotFoundError
from tests.conftest import build_app, client_for

LEAKY_TEXT = "internal detail: connection string xyz"


def _assert_envelope(body: dict[str, Any], *, code: str) -> dict[str, Any]:
    assert set(body) == {"error"}
    error: dict[str, Any] = body["error"]
    assert set(error) == {"code", "message", "details", "request_id"}
    assert error["code"] == code
    assert isinstance(error["message"], str) and error["message"]
    assert error["request_id"]
    return error


@pytest.fixture
def app_with_routes() -> FastAPI:
    application = build_app()

    @application.get("/_test/typed")
    async def typed(limit: int) -> dict[str, int]:
        return {"limit": limit}

    @application.get("/_test/missing")
    async def missing() -> None:
        raise NotFoundError("Task not found", details={"task_id": "t-1"})

    @application.get("/_test/boom")
    async def boom() -> None:
        raise RuntimeError(LEAKY_TEXT)

    return application


async def test_unknown_route_returns_not_found(client: AsyncClient) -> None:
    response = await client.get("/nope")

    assert response.status_code == 404
    error = _assert_envelope(response.json(), code="not_found")
    assert error["details"] is None


async def test_wrong_method_returns_405(client: AsyncClient) -> None:
    response = await client.post("/health")

    assert response.status_code == 405
    _assert_envelope(response.json(), code="method_not_allowed")


async def test_validation_error_envelope(app_with_routes: FastAPI) -> None:
    async with client_for(app_with_routes) as ac:
        response = await ac.get("/_test/typed", params={"limit": "not-a-number"})

    assert response.status_code == 422
    error = _assert_envelope(response.json(), code="validation_error")
    assert isinstance(error["details"], list) and error["details"]
    detail = error["details"][0]
    assert set(detail) == {"loc", "message", "type"}
    assert detail["loc"] == ["query", "limit"]


async def test_missing_required_param_is_validation_error(app_with_routes: FastAPI) -> None:
    async with client_for(app_with_routes) as ac:
        response = await ac.get("/_test/typed")

    assert response.status_code == 422
    error = _assert_envelope(response.json(), code="validation_error")
    assert error["details"][0]["type"] == "missing"


async def test_app_error_envelope(app_with_routes: FastAPI) -> None:
    async with client_for(app_with_routes) as ac:
        response = await ac.get("/_test/missing")

    assert response.status_code == 404
    error = _assert_envelope(response.json(), code="not_found")
    assert error["message"] == "Task not found"
    assert error["details"] == {"task_id": "t-1"}


async def test_unhandled_exception_is_masked(app_with_routes: FastAPI) -> None:
    async with client_for(app_with_routes, raise_app_exceptions=False) as ac:
        response = await ac.get("/_test/boom", headers={"X-Request-ID": "boom-1"})

    assert response.status_code == 500
    error = _assert_envelope(response.json(), code="internal_error")
    assert error["message"] == "An unexpected error occurred"
    assert error["details"] is None
    assert LEAKY_TEXT not in response.text
    assert "RuntimeError" not in response.text
    assert response.headers["x-request-id"] == "boom-1"
    assert error["request_id"] == "boom-1"

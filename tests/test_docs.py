import pytest

from tests.conftest import build_app, client_for


@pytest.mark.parametrize("environment", ["development", "test", "preview"])
async def test_docs_available_outside_production(environment: str) -> None:
    async with client_for(build_app(environment=environment)) as ac:
        docs = await ac.get("/docs")
        schema = await ac.get("/openapi.json")

    assert docs.status_code == 200
    assert schema.status_code == 200
    assert "/health" in schema.json()["paths"]


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
async def test_docs_disabled_in_production(path: str) -> None:
    async with client_for(build_app(environment="production")) as ac:
        response = await ac.get(path)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"

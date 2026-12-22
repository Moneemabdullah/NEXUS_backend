from datetime import UTC, datetime, timedelta

from httpx import AsyncClient

from app.core.config import APP_VERSION
from tests.conftest import build_app, client_for


async def test_health_ok(client: AsyncClient) -> None:
    response = await client.get("/health")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert set(body) == {"status", "service", "version", "environment", "timestamp"}
    assert body["status"] == "ok"
    assert body["service"] == "NEXUS"
    assert body["version"] == APP_VERSION
    assert body["environment"] == "test"


async def test_health_timestamp_is_utc_aware(client: AsyncClient) -> None:
    body = (await client.get("/health")).json()

    timestamp = datetime.fromisoformat(body["timestamp"])
    assert timestamp.tzinfo is not None
    assert timestamp.utcoffset() == timedelta(0)
    assert abs(datetime.now(UTC) - timestamp) < timedelta(seconds=30)


async def test_health_reflects_environment() -> None:
    async with client_for(build_app(environment="production", app_name="NEXUS-X")) as ac:
        body = (await ac.get("/health")).json()

    assert body["environment"] == "production"
    assert body["service"] == "NEXUS-X"


async def test_health_uses_settings_passed_to_factory() -> None:
    """Regression: routes must use the Settings given to create_app, not the env-cached ones."""
    from httpx import ASGITransport, AsyncClient

    from app.core.config import Settings
    from app.factory import create_app

    application = create_app(Settings(_env_file=None, environment="preview", app_name="NEXUS-X"))
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://t") as client:
        body = (await client.get("/health")).json()
    assert body["environment"] == "preview"
    assert body["service"] == "NEXUS-X"

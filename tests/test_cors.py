import pytest
from pydantic import ValidationError

from tests.conftest import build_app, client_for, make_settings

ALLOWED = "https://admin.example.com"
OTHER = "https://evil.example.org"


def _preflight_headers(origin: str) -> dict[str, str]:
    return {
        "Origin": origin,
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "Authorization, X-Request-ID",
    }


async def test_preflight_allowed_origin() -> None:
    async with client_for(build_app(cors_allowed_origins=ALLOWED)) as ac:
        response = await ac.options("/health", headers=_preflight_headers(ALLOWED))

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == ALLOWED
    assert response.headers["access-control-allow-credentials"] == "true"
    allowed_headers = response.headers["access-control-allow-headers"].lower()
    assert "authorization" in allowed_headers
    assert "x-request-id" in allowed_headers


async def test_simple_request_allowed_origin() -> None:
    async with client_for(build_app(cors_allowed_origins=ALLOWED)) as ac:
        response = await ac.get("/health", headers={"Origin": ALLOWED})

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == ALLOWED
    assert "x-request-id" in response.headers["access-control-expose-headers"].lower()


async def test_preflight_disallowed_origin() -> None:
    async with client_for(build_app(cors_allowed_origins=ALLOWED)) as ac:
        response = await ac.options("/health", headers=_preflight_headers(OTHER))

    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers


async def test_simple_request_disallowed_origin() -> None:
    async with client_for(build_app(cors_allowed_origins=ALLOWED)) as ac:
        response = await ac.get("/health", headers={"Origin": OTHER})

    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers


async def test_no_cors_headers_without_configured_origins() -> None:
    async with client_for(build_app()) as ac:
        simple = await ac.get("/health", headers={"Origin": ALLOWED})
        preflight = await ac.options("/health", headers=_preflight_headers(ALLOWED))

    assert "access-control-allow-origin" not in simple.headers
    assert "access-control-allow-origin" not in preflight.headers
    assert preflight.status_code == 405


@pytest.mark.parametrize("value", ["*", "https://a.example.com,*", ["*"]])
def test_wildcard_origin_rejected(value: object) -> None:
    with pytest.raises(ValidationError, match="Wildcard"):
        make_settings(cors_allowed_origins=value)


def test_origin_string_parsing() -> None:
    settings = make_settings(
        cors_allowed_origins=" https://a.example.com/ , https://b.example.com,, "
    )

    assert settings.cors_allowed_origins == ["https://a.example.com", "https://b.example.com"]


def test_origins_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://a.example.com/, https://b.example.com")

    settings = make_settings()

    assert settings.cors_allowed_origins == ["https://a.example.com", "https://b.example.com"]


def test_origins_default_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CORS_ALLOWED_ORIGINS", raising=False)

    assert make_settings().cors_allowed_origins == []

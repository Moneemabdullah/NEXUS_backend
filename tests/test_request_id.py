import re

import pytest
from httpx import AsyncClient

GENERATED = re.compile(r"^[0-9a-f]{32}$")


async def test_request_id_generated_when_absent(client: AsyncClient) -> None:
    response = await client.get("/health")

    assert GENERATED.match(response.headers["x-request-id"])


async def test_request_ids_are_unique(client: AsyncClient) -> None:
    first = (await client.get("/health")).headers["x-request-id"]
    second = (await client.get("/health")).headers["x-request-id"]

    assert first != second


@pytest.mark.parametrize("value", ["abc-123", "trace.id_42", "A" * 128])
async def test_valid_request_id_is_echoed(client: AsyncClient, value: str) -> None:
    response = await client.get("/health", headers={"X-Request-ID": value})

    assert response.headers["x-request-id"] == value


@pytest.mark.parametrize(
    "value",
    ["has spaces", "A" * 129, "bad/slash", "semi;colon", "<script>"],
)
async def test_invalid_request_id_is_replaced(client: AsyncClient, value: str) -> None:
    response = await client.get("/health", headers={"X-Request-ID": value})

    assert response.headers["x-request-id"] != value
    assert GENERATED.match(response.headers["x-request-id"])


async def test_request_id_on_error_matches_envelope(client: AsyncClient) -> None:
    response = await client.get("/does-not-exist", headers={"X-Request-ID": "err-req-1"})

    assert response.status_code == 404
    assert response.headers["x-request-id"] == "err-req-1"
    assert response.json()["error"]["request_id"] == "err-req-1"


async def test_generated_request_id_on_error_matches_envelope(client: AsyncClient) -> None:
    response = await client.get("/does-not-exist")

    header = response.headers["x-request-id"]
    assert GENERATED.match(header)
    assert response.json()["error"]["request_id"] == header

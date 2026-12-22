"""Shared fakes for Phase 5: settings with Google/weather config, a connected Google
integration, and a router-style ``httpx.MockTransport`` for Google and Open-Meteo.

No test ever reaches the network: every external request goes through ``FakeHttp``.

Usage::

    http = FakeHttp()
    http.add("GET", CALENDAR_API + "/users/me/calendarList", json={"items": [...]})
    with use_google(http):
        async with GoogleApiClient(session, settings, user.id) as client:
            ...
    assert http.calls("GET", "/users/me/calendarList")
"""

import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.integrations.google.credentials import GoogleCredentials, GoogleCredentialStore
from app.integrations.google.scopes import ALL_SERVICES, GoogleService, scopes_for
from app.integrations.transport import GOOGLE_TRANSPORT, WEATHER_TRANSPORT
from app.models import Integration, User
from tests.conftest import make_settings
from tests.fakes import FIXED_NOW

# Valid Fernet keys generated for tests only (never used anywhere real).
TEST_FERNET_KEY = "pZ3o0b5n0Yb1p0lq6m3K0uYV2m8Vb3eS7r9ZkQ2fGxA="
TEST_FERNET_KEY_2 = "Qm9vYm9vYm9vYm9vYm9vYm9vYm9vYm9vYm9vYm9vYm8="

ACCESS_TOKEN = "ya29.test-access-token-DO-NOT-LEAK"  # noqa: S105 (fake)
REFRESH_TOKEN = "1//test-refresh-token-DO-NOT-LEAK"  # noqa: S105 (fake)
CLIENT_SECRET = "GOCSPX-test-client-secret-DO-NOT-LEAK"  # noqa: S105 (fake)
AUTH_CODE = "4/0test-authorization-code-DO-NOT-LEAK"
SECRETS = (ACCESS_TOKEN, REFRESH_TOKEN, CLIENT_SECRET, AUTH_CODE)

REDIRECT_URI = "https://nexus.example.com/api/v1/integrations/google/callback"


def google_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "google_client_id": "test-client-id.apps.googleusercontent.com",
        "google_client_secret": CLIENT_SECRET,
        "google_redirect_uri": REDIRECT_URI,
        "google_token_encryption_key": TEST_FERNET_KEY,
        "weather_default_location": "23.8103,90.4125",
        "weather_timezone": "Asia/Dhaka",
    }
    values.update(overrides)
    return make_settings(**values)


async def connect_google(
    session: AsyncSession,
    user: User,
    settings: Settings | None = None,
    *,
    services: tuple[GoogleService, ...] | list[GoogleService] = ALL_SERVICES,
    access_token: str = ACCESS_TOKEN,
    refresh_token: str | None = REFRESH_TOKEN,
    expires_at: datetime | None = None,
    account_label: str = "owner@example.com",
) -> Integration:
    """A CONNECTED Google integration with encrypted credentials. Commits."""
    store = GoogleCredentialStore(session, settings or google_settings())
    integration = await store.save(
        user.id,
        GoogleCredentials(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=expires_at if expires_at is not None else FIXED_NOW + timedelta(hours=1),
            scopes=scopes_for(list(services)),
        ),
        account_label=account_label,
        external_account_id="google-sub-123",
    )
    await session.commit()
    return integration


Responder = Callable[[httpx.Request], httpx.Response]


@dataclass
class _Route:
    method: str
    url: str  # matched against scheme://host/path (query ignored)
    responses: list[Responder]


@dataclass
class FakeHttp:
    """Routes by method + URL without query. Each route returns its responses in order and
    repeats the last one. Unrouted requests fail the test with a 599 + AssertionError."""

    routes: list[_Route] = field(default_factory=list)
    requests: list[httpx.Request] = field(default_factory=list)

    def add(
        self,
        method: str,
        url: str,
        *,
        json: Any = None,
        status: int = 200,
        headers: dict[str, str] | None = None,
        handler: Responder | None = None,
    ) -> "FakeHttp":
        if handler is None:
            body = json

            def handler(_request: httpx.Request) -> httpx.Response:
                return httpx.Response(status, json=body, headers=headers)

        for route in self.routes:
            if route.method == method and route.url == url:
                route.responses.append(handler)
                return self
        self.routes.append(_Route(method, url, [handler]))
        return self

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        base = f"{request.url.scheme}://{request.url.host}{request.url.path}"
        for route in self.routes:
            if route.method == request.method and route.url == base:
                responder = route.responses[0]
                if len(route.responses) > 1:
                    route.responses.pop(0)
                return responder(request)
        raise AssertionError(f"Unexpected request {request.method} {base}")

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)

    def calls(self, method: str, path_fragment: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and path_fragment in r.url.path]

    @staticmethod
    def form(request: httpx.Request) -> dict[str, str]:
        """Decoded application/x-www-form-urlencoded body."""
        return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}

    @staticmethod
    def params(request: httpx.Request) -> dict[str, str]:
        return dict(request.url.params)

    @staticmethod
    def json_body(request: httpx.Request) -> Any:
        return json.loads(request.content or b"null")


@contextmanager
def use_google(http: FakeHttp) -> Iterator[FakeHttp]:
    token = GOOGLE_TRANSPORT.set(http.transport)
    try:
        yield http
    finally:
        GOOGLE_TRANSPORT.reset(token)


@contextmanager
def use_weather(http: FakeHttp) -> Iterator[FakeHttp]:
    token = WEATHER_TRANSPORT.set(http.transport)
    try:
        yield http
    finally:
        WEATHER_TRANSPORT.reset(token)


def assert_no_secrets(*values: object) -> None:
    for value in values:
        text = str(value)
        for secret in SECRETS:
            assert secret not in text, "a secret leaked"


def token_response(
    *,
    access_token: str = ACCESS_TOKEN,
    refresh_token: str | None = REFRESH_TOKEN,
    services: tuple[GoogleService, ...] | list[GoogleService] = ALL_SERVICES,
    expires_in: int = 3599,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "access_token": access_token,
        "expires_in": expires_in,
        "token_type": "Bearer",
        "scope": " ".join(scopes_for(list(services))),
    }
    if refresh_token is not None:
        body["refresh_token"] = refresh_token
    return body


def new_uuid() -> uuid.UUID:
    return uuid.uuid4()

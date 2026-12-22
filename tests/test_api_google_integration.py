"""HTTP API: /api/v1/integrations/google/* on in-memory SQLite with a fake Google."""

from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.database.session as session_module
from app.integrations.google.credentials import REAUTH_ERROR, GoogleCredentialStore
from app.integrations.google.http import GOOGLE_REVOKE_URL, GOOGLE_TOKEN_URL, GOOGLE_USERINFO_URL
from app.integrations.google.scopes import ALL_SERVICES, scopes_for
from app.models import CalendarEvent, DataSource, Integration, IntegrationStatus, User
from tests.fakes import ALICE, BOB, FIXED_NOW, api_client, build_api, sqlite_engine
from tests.google_fakes import (
    AUTH_CODE,
    CLIENT_SECRET,
    REDIRECT_URI,
    REFRESH_TOKEN,
    TEST_FERNET_KEY,
    FakeHttp,
    assert_no_secrets,
    connect_google,
    google_settings,
    token_response,
    use_google,
)

Factory = async_sessionmaker[AsyncSession]
ClientFactory = Callable[..., httpx.AsyncClient]
BASE = "/api/v1/integrations/google"
RETURN_URL = "https://admin.example.com/integrations?tab=google"
CONFIGURED: dict[str, Any] = {
    "google_client_id": "test-client-id.apps.googleusercontent.com",
    "google_client_secret": CLIENT_SECRET,
    "google_redirect_uri": REDIRECT_URI,
    "google_token_encryption_key": TEST_FERNET_KEY,
}
USERINFO = {"sub": "google-sub-42", "email": "owner@example.com"}
AUTHED_ROUTES = [
    ("POST", "/authorize"),
    ("GET", "/status"),
    ("POST", "/disconnect"),
    ("POST", "/revoke"),
]


@pytest.fixture
async def factory(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Factory]:
    engine = await sqlite_engine()
    f = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(session_module, "get_session_factory", lambda settings=None: f)
    yield f
    await engine.dispose()


def make_app(**overrides: Any) -> FastAPI:
    application = build_api(**{**CONFIGURED, **overrides})
    return application


@pytest.fixture
def client_for(factory: Factory) -> ClientFactory:
    def _make(**overrides: Any) -> httpx.AsyncClient:
        return api_client(make_app(**overrides))

    return _make


def google_http(token: dict[str, Any] | None = None, *, token_status: int = 200) -> FakeHttp:
    http = FakeHttp()
    http.add("POST", GOOGLE_TOKEN_URL, json=token or token_response(), status=token_status)
    http.add("GET", GOOGLE_USERINFO_URL, json=USERINFO)
    return http


async def authorize(c: httpx.AsyncClient, headers: dict[str, str] = ALICE, **body: Any) -> str:
    response = await c.post(f"{BASE}/authorize", headers=headers, json=body or None)
    assert response.status_code == 201, response.text
    query = parse_qs(urlsplit(response.json()["authorization_url"]).query)
    return str(query["state"][0])


async def user_by_email(factory: Factory, email: str) -> User:
    async with factory() as session:
        user = await session.scalar(select(User).where(User.email == email))
        if user is None:
            user = User(email=email)
            session.add(user)
            await session.commit()
        return user


async def integration_of(factory: Factory, email: str) -> Integration | None:
    user = await user_by_email(factory, email)
    async with factory() as session:
        return await GoogleCredentialStore(session, google_settings()).get_integration(user.id)


def assert_callback_headers(response: httpx.Response) -> None:
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"


# --- auth ----------------------------------------------------------------------------------


@pytest.mark.parametrize(("method", "path"), AUTHED_ROUTES)
async def test_routes_require_auth(client_for: ClientFactory, method: str, path: str) -> None:
    async with client_for() as c:
        response = await c.request(method, BASE + path)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"


async def test_callback_is_public_but_needs_valid_state(client_for: ClientFactory) -> None:
    with use_google(google_http()) as http:
        async with client_for() as c:
            response = await c.get(
                f"{BASE}/callback", params={"state": "forged", "code": AUTH_CODE}
            )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_oauth_state"
    assert_callback_headers(response)
    assert http.requests == []
    assert AUTH_CODE not in response.text and "forged" not in response.text


# --- authorize -----------------------------------------------------------------------------


async def test_authorize_returns_url(client_for: ClientFactory) -> None:
    async with client_for() as c:
        response = await c.post(f"{BASE}/authorize", headers=ALICE)
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert set(body) == {"authorization_url", "expires_at", "scopes"}
    assert body["scopes"] == scopes_for(list(ALL_SERVICES))
    assert body["authorization_url"].startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    assert_no_secrets(response.text)


async def test_authorize_selected_services(client_for: ClientFactory) -> None:
    async with client_for() as c:
        response = await c.post(
            f"{BASE}/authorize", headers=ALICE, json={"services": ["calendar", "calendar"]}
        )
    assert response.status_code == 201
    assert response.json()["scopes"] == scopes_for(["calendar"])


@pytest.mark.parametrize(
    "body", [{"services": []}, {"services": ["drive"]}, {"services": ["gmail"], "x": 1}]
)
async def test_authorize_rejects_invalid_body(client_for: ClientFactory, body: Any) -> None:
    async with client_for() as c:
        response = await c.post(f"{BASE}/authorize", headers=ALICE, json=body)
    assert response.status_code == 422


async def test_authorize_not_configured(client_for: ClientFactory) -> None:
    async with client_for(google_client_secret=None, google_token_encryption_key=None) as c:
        response = await c.post(f"{BASE}/authorize", headers=ALICE)
    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "integration_not_configured"
    assert error["details"] == {"missing": ["GOOGLE_CLIENT_SECRET", "GOOGLE_TOKEN_ENCRYPTION_KEY"]}


# --- callback ------------------------------------------------------------------------------


async def test_full_flow_json(client_for: ClientFactory, factory: Factory) -> None:
    async with client_for() as c:
        state = await authorize(c)
        with use_google(google_http()) as http:
            response = await c.get(
                f"{BASE}/callback",
                params={"state": state, "code": AUTH_CODE, "scope": "ignored"},
            )
        assert response.status_code == 200, response.text
        assert response.json() == {
            "status": "connected",
            "account": "owner@example.com",
            "services": ["calendar", "classroom", "gmail"],
        }
        assert_callback_headers(response)
        assert_no_secrets(response.text)
        assert state not in response.text
        assert len(http.calls("POST", "/token")) == 1

        again = await c.get(f"{BASE}/callback", params={"state": state, "code": AUTH_CODE})
        assert again.status_code == 400
        assert again.json()["error"]["code"] == "invalid_oauth_state"

    integration = await integration_of(factory, "alice@example.com")
    assert integration is not None and integration.status == IntegrationStatus.CONNECTED


async def test_full_flow_redirects_to_return_url(client_for: ClientFactory) -> None:
    async with client_for(google_oauth_return_url=RETURN_URL) as c:
        state = await authorize(c)
        with use_google(google_http()):
            response = await c.get(f"{BASE}/callback", params={"state": state, "code": AUTH_CODE})
    assert response.status_code == 303
    assert_callback_headers(response)
    location = response.headers["location"]
    parts = urlsplit(location)
    assert (
        f"{parts.scheme}://{parts.netloc}{parts.path}" == "https://admin.example.com/integrations"
    )
    assert parse_qs(parts.query) == {"tab": ["google"], "google": ["connected"]}
    assert AUTH_CODE not in location and state not in location


@pytest.mark.parametrize(
    ("scenario", "reason"),
    [
        ("denied", "access_denied"),
        ("unknown_state", "invalid_oauth_state"),
        ("exchange_failed", "oauth_failed"),
        ("unexpected_scope", "unexpected_scope"),
        ("weird_error", "oauth_failed"),
    ],
)
async def test_callback_failure_redirects_with_reason_only(
    client_for: ClientFactory, factory: Factory, scenario: str, reason: str
) -> None:
    http = google_http()
    if scenario == "exchange_failed":
        http = google_http({"error": "invalid_grant"}, token_status=400)
    if scenario == "unexpected_scope":
        body = token_response()
        body["scope"] += " https://www.googleapis.com/auth/drive"
        http = google_http(body)
        http.add("POST", GOOGLE_REVOKE_URL, json={})
    async with client_for(google_oauth_return_url=RETURN_URL) as c:
        state = await authorize(c)
        params: dict[str, str] = {"state": state, "code": AUTH_CODE}
        if scenario == "denied":
            params = {"state": state, "error": "access_denied", "error_description": "nope-xyz"}
        if scenario == "weird_error":
            params = {"state": state, "error": "evil<b>value", "error_description": "nope-xyz"}
        if scenario == "unknown_state":
            params["state"] = "not-a-real-state"
        with use_google(http):
            response = await c.get(f"{BASE}/callback", params=params)
    assert response.status_code == 303
    assert_callback_headers(response)
    location = response.headers["location"]
    query = parse_qs(urlsplit(location).query)
    assert query == {"tab": ["google"], "google": ["error"], "reason": [reason]}
    for leaked in (AUTH_CODE, state, "not-a-real-state", "nope-xyz", "evil"):
        assert leaked not in location
    if scenario == "unexpected_scope":
        assert len(http.calls("POST", "/revoke")) == 1
    integration = await integration_of(factory, "alice@example.com")
    assert integration is None


async def test_callback_not_configured_redirects(client_for: ClientFactory) -> None:
    async with client_for(google_oauth_return_url=RETURN_URL) as c:
        state = await authorize(c)
    async with client_for(google_oauth_return_url=RETURN_URL, google_client_id=None) as c:
        response = await c.get(f"{BASE}/callback", params={"state": state, "code": AUTH_CODE})
    assert response.status_code == 303
    assert parse_qs(urlsplit(response.headers["location"]).query)["reason"] == [
        "integration_not_configured"
    ]


async def test_callback_json_error_does_not_reflect_input(client_for: ClientFactory) -> None:
    async with client_for() as c:
        state = await authorize(c)
        response = await c.get(
            f"{BASE}/callback",
            params={"state": state, "error": "access_denied", "error_description": "<b>x-desc"},
        )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "access_denied"
    assert_callback_headers(response)
    assert "x-desc" not in response.text and state not in response.text


async def test_callback_expired_state(client_for: ClientFactory, factory: Factory) -> None:
    from app.models import OAuthState

    async with client_for() as c:
        state = await authorize(c)
        async with factory() as session:
            row = await session.scalar(select(OAuthState))
            assert row is not None
            row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()
        with use_google(google_http()) as http:
            response = await c.get(f"{BASE}/callback", params={"state": state, "code": AUTH_CODE})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_oauth_state"
    assert http.requests == []


async def test_callback_not_configured_json_is_generic(client_for: ClientFactory) -> None:
    async with client_for() as c:
        state = await authorize(c)
    async with client_for(google_client_id=None, google_token_encryption_key=None) as c:
        response = await c.get(f"{BASE}/callback", params={"state": state, "code": AUTH_CODE})
    assert response.status_code == 503
    assert_callback_headers(response)
    error = response.json()["error"]
    assert error["code"] == "integration_not_configured"
    assert error["message"] == "Google integration is not available."
    assert error["details"] is None
    assert "GOOGLE_" not in response.text


async def test_callback_wrong_account_rejected_and_revoked(
    client_for: ClientFactory, factory: Factory
) -> None:
    http = FakeHttp()
    http.add("POST", GOOGLE_TOKEN_URL, json=token_response())
    http.add(
        "GET",
        GOOGLE_USERINFO_URL,
        json={"sub": "evil-sub", "email": "intruder@example.net", "email_verified": True},
    )
    http.add("POST", GOOGLE_REVOKE_URL, json={})
    settings = {"google_oauth_return_url": RETURN_URL, "owner_email": "alice@example.com"}
    async with client_for(**settings) as c:
        response = await c.post(f"{BASE}/authorize", headers=ALICE)
        assert response.status_code == 201
        query = parse_qs(urlsplit(response.json()["authorization_url"]).query)
        assert query["login_hint"] == ["alice@example.com"]
        with use_google(http):
            response = await c.get(
                f"{BASE}/callback", params={"state": query["state"][0], "code": AUTH_CODE}
            )
    assert response.status_code == 303
    location = response.headers["location"]
    assert parse_qs(urlsplit(location).query)["reason"] == ["google_account_not_allowed"]
    assert "intruder" not in location
    assert len(http.calls("POST", "/revoke")) == 1
    assert await integration_of(factory, "alice@example.com") is None


@pytest.mark.parametrize(
    "return_url",
    ["https://user:pw@admin.example.com/x", "http://admin.example.com/x", "javascript:alert(1)"],
)
async def test_invalid_return_url_is_never_redirected_to(
    client_for: ClientFactory, return_url: str
) -> None:
    async with client_for(google_oauth_return_url=return_url) as c:
        response = await c.post(f"{BASE}/authorize", headers=ALICE)
        assert response.status_code == 503
        assert response.json()["error"]["details"] == {"invalid": ["GOOGLE_OAUTH_RETURN_URL"]}
    async with client_for() as c:
        state = await authorize(c)
    async with client_for(google_oauth_return_url=return_url) as c:
        response = await c.get(f"{BASE}/callback", params={"state": state, "code": AUTH_CODE})
    assert response.status_code == 503
    assert "location" not in response.headers
    assert response.json()["error"]["details"] is None


# --- cross-user ----------------------------------------------------------------------------


async def test_bob_cannot_attach_with_alices_state(
    client_for: ClientFactory, factory: Factory
) -> None:
    async with client_for() as c:
        state = await authorize(c, ALICE)
        with use_google(google_http()):
            # Bob's browser/session plays no role: identity comes only from the state row.
            response = await c.get(
                f"{BASE}/callback", params={"state": state, "code": AUTH_CODE}, headers=BOB
            )
        assert response.status_code == 200
        alice_status = (await c.get(f"{BASE}/status", headers=ALICE)).json()
        bob_status = (await c.get(f"{BASE}/status", headers=BOB)).json()
    assert alice_status["connected"] is True
    assert bob_status["connected"] is False
    assert await integration_of(factory, "bob@example.com") is None


# --- status --------------------------------------------------------------------------------


async def test_status_unconfigured_and_unconnected(client_for: ClientFactory) -> None:
    async with client_for(google_client_id=None, google_token_encryption_key=None) as c:
        response = await c.get(f"{BASE}/status", headers=ALICE)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "configured": {"oauth": False, "encryption": False},
        "connected": False,
        "status": "not_connected",
        "account_label": None,
        "granted_services": [],
        "missing_services": ["calendar", "classroom", "gmail"],
        "capabilities": {"calendar_write": False},
        "missing_capabilities": ["calendar_write"],
        "scopes": [],
        "token_expires_at": None,
        "last_synced_at": None,
        "last_error": None,
        "connected_at": None,
    }


async def test_status_after_partial_connect(client_for: ClientFactory) -> None:
    async with client_for() as c:
        state = await authorize(c)
        with use_google(google_http(token_response(services=["calendar"]))):
            await c.get(f"{BASE}/callback", params={"state": state, "code": AUTH_CODE})
        response = await c.get(f"{BASE}/status", headers=ALICE)
    body = response.json()
    assert body["configured"] == {"oauth": True, "encryption": True}
    assert body["connected"] is True
    assert body["status"] == "connected"
    assert body["account_label"] == "owner@example.com"
    assert body["granted_services"] == ["calendar"]
    assert body["missing_services"] == ["classroom", "gmail"]
    assert body["scopes"] == scopes_for(["calendar"])
    assert body["token_expires_at"] is not None
    assert body["connected_at"] is not None
    assert body["last_error"] is None
    assert_no_secrets(response.text)
    assert "encrypted" not in response.text


async def test_status_reports_error_code_only(client_for: ClientFactory, factory: Factory) -> None:
    alice = await user_by_email(factory, "alice@example.com")
    async with factory() as session:
        integration = await connect_google(session, alice)
        integration.status = IntegrationStatus.ERROR
        integration.last_error = f"{REAUTH_ERROR}: token for owner@example.com was revoked"
        await session.commit()
    async with client_for() as c:
        body = (await c.get(f"{BASE}/status", headers=ALICE)).json()
    assert body["status"] == "error"
    assert body["last_error"] == REAUTH_ERROR
    assert body["connected"] is True


# --- disconnect / revoke -------------------------------------------------------------------


async def test_disconnect_local_only(client_for: ClientFactory, factory: Factory) -> None:
    alice = await user_by_email(factory, "alice@example.com")
    bob = await user_by_email(factory, "bob@example.com")
    async with factory() as session:
        await connect_google(session, alice)
        await connect_google(session, bob)
    with use_google(FakeHttp()) as http:
        async with client_for() as c:
            response = await c.post(f"{BASE}/disconnect", headers=ALICE, json={"purge_data": False})
            alice_status = (await c.get(f"{BASE}/status", headers=ALICE)).json()
            bob_status = (await c.get(f"{BASE}/status", headers=BOB)).json()
    assert response.status_code == 200
    assert response.json() == {
        "disconnected": True,
        "revoked": False,
        "revoke_error": None,
        "data_purged": False,
    }
    assert alice_status["connected"] is False
    assert bob_status["connected"] is True
    assert http.requests == []


async def test_disconnect_without_body(client_for: ClientFactory) -> None:
    async with client_for() as c:
        response = await c.post(f"{BASE}/disconnect", headers=ALICE)
    assert response.status_code == 200
    assert response.json()["data_purged"] is False


async def test_revoke_success_and_purge(client_for: ClientFactory, factory: Factory) -> None:
    alice = await user_by_email(factory, "alice@example.com")
    async with factory() as session:
        integration = await connect_google(session, alice)
        session.add(
            CalendarEvent(
                user_id=alice.id,
                integration_id=integration.id,
                title="Lecture",
                starts_at=FIXED_NOW,
                ends_at=FIXED_NOW,
                source=DataSource.GOOGLE_CALENDAR,
                external_id="ev-1",
            )
        )
        await session.commit()
    http = FakeHttp().add("POST", GOOGLE_REVOKE_URL, json={})
    with use_google(http):
        async with client_for() as c:
            response = await c.post(f"{BASE}/revoke", headers=ALICE, json={"purge_data": True})
    assert response.status_code == 200
    assert response.json() == {
        "disconnected": True,
        "revoked": True,
        "revoke_error": None,
        "data_purged": True,
    }
    assert FakeHttp.form(http.calls("POST", "/revoke")[0]) == {"token": REFRESH_TOKEN}
    async with factory() as session:
        assert (await session.scalars(select(CalendarEvent))).all() == []


async def test_revoke_failure_still_clears(client_for: ClientFactory, factory: Factory) -> None:
    alice = await user_by_email(factory, "alice@example.com")
    async with factory() as session:
        await connect_google(session, alice)
    http = FakeHttp().add("POST", GOOGLE_REVOKE_URL, json={"error": "boom"}, status=500)
    with use_google(http):
        async with client_for() as c:
            response = await c.post(f"{BASE}/revoke", headers=ALICE)
            status_body = (await c.get(f"{BASE}/status", headers=ALICE)).json()
    assert response.status_code == 200
    assert response.json()["revoked"] is False
    assert response.json()["revoke_error"] == "external_service_error"
    assert status_body["connected"] is False
    assert status_body["status"] == "not_connected"


# --- secrets in logs -----------------------------------------------------------------------


async def test_no_secrets_in_responses_or_logs(
    client_for: ClientFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    texts: list[str] = []
    async with client_for(log_level="DEBUG") as c:
        state = await authorize(c)
        with use_google(google_http({"error": "invalid_grant"}, token_status=400)):
            r = await c.get(f"{BASE}/callback", params={"state": state, "code": AUTH_CODE})
            texts.append(r.text)
        state2 = await authorize(c)
        with use_google(google_http()):
            r = await c.get(f"{BASE}/callback", params={"state": state2, "code": AUTH_CODE})
            texts.append(r.text)
        texts.append((await c.get(f"{BASE}/status", headers=ALICE)).text)
        with use_google(FakeHttp().add("POST", GOOGLE_REVOKE_URL, json={})):
            texts.append((await c.post(f"{BASE}/revoke", headers=ALICE)).text)
    captured = capsys.readouterr()
    everything = " ".join([*texts, captured.out, captured.err])
    assert "google_code_exchange_failed" in captured.out  # logging is captured
    assert_no_secrets(everything)
    assert state not in everything and state2 not in everything


# --- Phase 6: calendar_write capability ------------------------------------------------------

EVENTS_OWNED = "https://www.googleapis.com/auth/calendar.events.owned"


async def test_authorize_with_calendar_write_capability(client_for: ClientFactory) -> None:
    async with client_for() as c:
        response = await c.post(
            f"{BASE}/authorize", headers=ALICE, json={"capabilities": ["calendar_write"]}
        )
    assert response.status_code == 201, response.text
    assert response.json()["scopes"] == scopes_for(list(ALL_SERVICES), ["calendar_write"])
    query = parse_qs(urlsplit(response.json()["authorization_url"]).query)
    assert EVENTS_OWNED in query["scope"][0].split()


@pytest.mark.parametrize(
    "body", [{"capabilities": []}, {"capabilities": ["gmail_send"]}, {"capabilities": "x"}]
)
async def test_authorize_rejects_unknown_capability(client_for: ClientFactory, body: Any) -> None:
    async with client_for() as c:
        response = await c.post(f"{BASE}/authorize", headers=ALICE, json=body)
    assert response.status_code == 422


async def test_reauthorize_for_write_keeps_granted_services(
    client_for: ClientFactory, factory: Factory
) -> None:
    alice = await user_by_email(factory, "alice@example.com")
    async with factory() as session:
        await connect_google(session, alice, services=("calendar", "gmail"))
    async with client_for() as c:
        response = await c.post(
            f"{BASE}/authorize",
            headers=ALICE,
            json={"services": ["calendar"], "capabilities": ["calendar_write"]},
        )
    assert response.status_code == 201
    # include_granted_scopes=false: the new grant replaces the old one, so Gmail is asked again.
    assert response.json()["scopes"] == scopes_for(["calendar", "gmail"], ["calendar_write"])


async def test_status_reports_calendar_write_capability(client_for: ClientFactory) -> None:
    token = token_response(services=["calendar"])
    token["scope"] += " " + EVENTS_OWNED
    async with client_for() as c:
        state = await authorize(c, capabilities=["calendar_write"])
        with use_google(google_http(token)):
            callback = await c.get(f"{BASE}/callback", params={"state": state, "code": AUTH_CODE})
        assert callback.status_code == 200, callback.text
        response = await c.get(f"{BASE}/status", headers=ALICE)
    body = response.json()
    assert body["granted_services"] == ["calendar"]
    assert body["capabilities"] == {"calendar_write": True}
    assert body["missing_capabilities"] == []
    assert EVENTS_OWNED in body["scopes"]
    assert_no_secrets(response.text, callback.text)

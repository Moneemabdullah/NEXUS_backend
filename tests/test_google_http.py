"""GoogleApiClient and token_request: refresh, error mapping, pagination, isolation, secrecy."""

import asyncio
import logging
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
import structlog
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from app.integrations.errors import (
    ExternalNotFoundError,
    ExternalRateLimitError,
    ExternalServiceError,
    ExternalTimeoutError,
    GoogleAccessDeniedError,
    InsufficientScopeError,
    IntegrationError,
    IntegrationNotConfiguredError,
    IntegrationNotConnectedError,
    ReauthorizationRequiredError,
)
from app.integrations.google import http as google_http
from app.integrations.google.credentials import (
    REAUTH_ERROR,
    GoogleCredentials,
    GoogleCredentialStore,
)
from app.integrations.google.http import (
    GOOGLE_TOKEN_URL,
    GoogleApiClient,
    SyncTokenExpiredError,
    TokenEndpointError,
    token_request,
)
from app.integrations.transport import GOOGLE_TRANSPORT
from app.models import IntegrationStatus
from app.utils.time import ensure_aware
from tests.fakes import FIXED_NOW, fixed_now, make_user
from tests.google_fakes import (
    ACCESS_TOKEN,
    CLIENT_SECRET,
    REFRESH_TOKEN,
    FakeHttp,
    assert_no_secrets,
    connect_google,
    google_settings,
    token_response,
    use_google,
)

API = "https://www.googleapis.com/calendar/v3/users/me/calendarList"
NEW_TOKEN = "ya29.new-access-token"  # noqa: S105 (fake)


def _client(session: AsyncSession, user_id: Any) -> GoogleApiClient:
    return GoogleApiClient(session, google_settings(), user_id, now=fixed_now)


def _bearer(request: httpx.Request) -> str:
    return request.headers["Authorization"]


async def _stored(session: AsyncSession, user_id: Any) -> GoogleCredentials:
    _, creds = await GoogleCredentialStore(session, google_settings()).load(user_id)
    return creds


def _google_error(
    status: int, reason: str | None = None, message: str = "secret user detail"
) -> dict[str, Any]:
    error: dict[str, Any] = {"code": status, "message": message, "status": "ERR"}
    if reason is not None:
        error["errors"] = [{"reason": reason, "message": message, "domain": "global"}]
    return {"error": error}


# --- happy path & refresh ------------------------------------------------------------------


async def test_get_json_sends_token_only_in_authorization_header(
    db_session: AsyncSession,
) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user)
    http = FakeHttp().add("GET", API, json={"items": [1]})
    with use_google(http):
        async with _client(db_session, user.id) as client:
            data = await client.get_json(API, {"maxResults": 5})
    assert data == {"items": [1]}
    (request,) = http.requests
    assert _bearer(request) == f"Bearer {ACCESS_TOKEN}"
    assert ACCESS_TOKEN not in str(request.url)
    assert FakeHttp.params(request) == {"maxResults": "5"}
    assert not http.calls("POST", "/token")


async def test_refreshes_before_expiry(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user, expires_at=FIXED_NOW + timedelta(seconds=60))
    http = FakeHttp()
    http.add("POST", GOOGLE_TOKEN_URL, json=token_response(access_token=NEW_TOKEN))
    http.add("GET", API, json={})
    with use_google(http):
        async with _client(db_session, user.id) as client:
            await client.get_json(API)
    (token_call,) = http.calls("POST", "/token")
    form = FakeHttp.form(token_call)
    assert form["grant_type"] == "refresh_token"
    assert form["refresh_token"] == REFRESH_TOKEN
    assert form["client_secret"] == CLIENT_SECRET
    assert _bearer(http.calls("GET", "/calendarList")[0]) == f"Bearer {NEW_TOKEN}"
    stored = await _stored(db_session, user.id)
    assert stored.access_token == NEW_TOKEN
    assert stored.expires_at is not None
    assert ensure_aware(stored.expires_at) == FIXED_NOW + timedelta(seconds=3599)


async def test_refresh_after_401_then_success(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user)
    http = FakeHttp()
    http.add("GET", API, status=401, json=_google_error(401))
    http.add("GET", API, json={"ok": True})
    http.add("POST", GOOGLE_TOKEN_URL, json=token_response(access_token=NEW_TOKEN))
    with use_google(http):
        async with _client(db_session, user.id) as client:
            assert await client.get_json(API) == {"ok": True}
    gets = http.calls("GET", "/calendarList")
    assert [_bearer(r) for r in gets] == [f"Bearer {ACCESS_TOKEN}", f"Bearer {NEW_TOKEN}"]
    assert len(http.calls("POST", "/token")) == 1


async def test_401_after_refresh_requires_reauthorization(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user)
    http = FakeHttp()
    http.add("GET", API, status=401, json=_google_error(401))
    http.add("POST", GOOGLE_TOKEN_URL, json=token_response(access_token=NEW_TOKEN))
    with use_google(http):
        async with _client(db_session, user.id) as client:
            with pytest.raises(ReauthorizationRequiredError):
                await client.get_json(API)
    assert len(http.calls("GET", "/calendarList")) == 2  # refreshed once, no loop
    assert len(http.calls("POST", "/token")) == 1


async def test_refresh_preserves_refresh_token_and_scopes(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user, expires_at=FIXED_NOW - timedelta(minutes=5))
    before = await _stored(db_session, user.id)
    body = token_response(access_token=NEW_TOKEN, refresh_token=None)
    del body["scope"]
    http = FakeHttp().add("POST", GOOGLE_TOKEN_URL, json=body)
    with use_google(http):
        async with _client(db_session, user.id) as client:
            await client.refresh()
    after = await _stored(db_session, user.id)
    assert after.access_token == NEW_TOKEN
    assert after.refresh_token == REFRESH_TOKEN
    assert after.scopes == before.scopes


async def test_refresh_takes_new_scopes_and_refresh_token(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user)
    body = token_response(
        access_token=NEW_TOKEN,
        refresh_token="1//rotated",  # noqa: S106 (fake)
        services=["calendar"],
    )
    http = FakeHttp().add("POST", GOOGLE_TOKEN_URL, json=body)
    with use_google(http):
        async with _client(db_session, user.id) as client:
            await client.refresh(force=True)
            assert not any("gmail" in s for s in await client.granted_scopes())
    after = await _stored(db_session, user.id)
    assert after.refresh_token == "1//rotated"  # noqa: S105
    assert after.scopes == body["scope"].split()


async def test_refresh_not_needed_is_noop(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user)
    http = FakeHttp()
    with use_google(http):
        async with _client(db_session, user.id) as client:
            await client.refresh()
    assert http.requests == []


async def test_concurrent_refresh_uses_token_refreshed_by_other_request(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user, expires_at=FIXED_NOW + timedelta(seconds=30))
    http = FakeHttp().add("GET", API, json={})
    client = _client(db_session, user.id)
    original_load = client.store.load

    async def load(user_id: Any, *, for_update: bool = False) -> Any:
        if for_update:
            # Another request refreshed (and committed) between our check and our lock.
            other = GoogleCredentialStore(db_session, google_settings())
            integration, creds = await other.load(user_id)
            creds.access_token = NEW_TOKEN
            creds.expires_at = FIXED_NOW + timedelta(hours=1)
            await other.update_tokens(integration, creds)
            await db_session.commit()
        return await original_load(user_id, for_update=for_update)

    monkeypatch.setattr(client.store, "load", load)
    with use_google(http):
        async with client:
            await client.get_json(API)
    assert not http.calls("POST", "/token")
    assert _bearer(http.requests[0]) == f"Bearer {NEW_TOKEN}"


async def test_invalid_grant_marks_reauthorization_required(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    integration = await connect_google(
        db_session, user, expires_at=FIXED_NOW - timedelta(minutes=1)
    )
    http = FakeHttp().add(
        "POST",
        GOOGLE_TOKEN_URL,
        status=400,
        json={"error": "invalid_grant", "error_description": "Token has been expired or revoked."},
    )
    with use_google(http):
        async with _client(db_session, user.id) as client:
            with pytest.raises(ReauthorizationRequiredError) as info:
                await client.get_json(API)
    assert info.value.__cause__ is None
    assert info.value.__context__ is None
    assert not http.calls("GET", "/calendarList")
    await db_session.refresh(integration)
    assert integration.status == IntegrationStatus.ERROR
    assert integration.last_error == REAUTH_ERROR
    # Committed: a fresh read sees it too.
    store = GoogleCredentialStore(db_session, google_settings())
    row = await store.get_integration(user.id)
    assert row is not None and row.last_error == REAUTH_ERROR


async def test_successful_refresh_clears_error_state(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    integration = await connect_google(db_session, user)
    await GoogleCredentialStore(db_session, google_settings()).mark_reauthorization_required(
        integration
    )
    await db_session.commit()
    http = FakeHttp().add("POST", GOOGLE_TOKEN_URL, json=token_response(access_token=NEW_TOKEN))
    with use_google(http):
        async with _client(db_session, user.id) as client:
            await client.refresh(force=True)
    await db_session.refresh(integration)
    assert integration.status == IntegrationStatus.CONNECTED
    assert integration.last_error is None


async def test_missing_refresh_token_requires_reauthorization(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    integration = await connect_google(
        db_session, user, refresh_token=None, expires_at=FIXED_NOW - timedelta(minutes=1)
    )
    http = FakeHttp()
    with use_google(http):
        async with _client(db_session, user.id) as client:
            with pytest.raises(ReauthorizationRequiredError):
                await client.get_json(API)
    assert http.requests == []
    await db_session.refresh(integration)
    assert integration.status == IntegrationStatus.ERROR
    assert integration.last_error == REAUTH_ERROR


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (400, {"error": "invalid_client"}, ExternalServiceError),
        (500, {"error": "server_error"}, ExternalServiceError),
        (200, {"token_type": "Bearer"}, ExternalServiceError),
    ],
)
async def test_other_refresh_failures(
    db_session: AsyncSession, status: int, body: Any, expected: type[Exception]
) -> None:
    user = await make_user(db_session)
    integration = await connect_google(
        db_session, user, expires_at=FIXED_NOW - timedelta(minutes=1)
    )
    http = FakeHttp().add("POST", GOOGLE_TOKEN_URL, status=status, json=body)
    with use_google(http):
        async with _client(db_session, user.id) as client:
            with pytest.raises(expected) as info:
                await client.get_json(API)
    assert not isinstance(info.value, ReauthorizationRequiredError)
    assert_no_secrets(info.value, info.value.args)
    await db_session.rollback()
    await db_session.refresh(integration)
    assert integration.status == IntegrationStatus.CONNECTED


# --- token_request -------------------------------------------------------------------------


async def test_token_request_maps_errors() -> None:
    settings = google_settings()

    def run(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async with run(lambda r: httpx.Response(400, json={"error": "invalid_grant"})) as c:
        with pytest.raises(TokenEndpointError) as token_info:
            await token_request(c, settings, {"grant_type": "refresh_token"})
        assert token_info.value.error == "invalid_grant"
        assert token_info.value.status_code == 400
    async with run(lambda r: httpx.Response(400, json={"error": "bad thing <script>"})) as c:
        with pytest.raises(ExternalServiceError):
            await token_request(c, settings, {"grant_type": "refresh_token"})
    async with run(lambda r: httpx.Response(503, text="down")) as c:
        with pytest.raises(ExternalServiceError):
            await token_request(c, settings, {"grant_type": "refresh_token"})
    async with run(lambda r: httpx.Response(200, text="not json")) as c:
        with pytest.raises(ExternalServiceError):
            await token_request(c, settings, {"grant_type": "refresh_token"})

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    async with run(timeout) as c:
        with pytest.raises(ExternalTimeoutError) as timeout_info:
            await token_request(c, settings, {"grant_type": "refresh_token"})
        assert timeout_info.value.__context__ is None

    async with run(lambda r: httpx.Response(200, json={"access_token": "x"})) as c:
        assert await token_request(c, settings, {"grant_type": "refresh_token"}) == {
            "access_token": "x"
        }

    async with run(lambda r: httpx.Response(200, json={})) as c:
        with pytest.raises(IntegrationNotConfiguredError):
            await token_request(c, google_settings(google_client_secret=None), {})


# --- error mapping -------------------------------------------------------------------------


def _raise(exc_type: type[httpx.TransportError]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc_type("boom " + str(request.url), request=request)

    return handler


ERROR_CASES: list[tuple[str, Callable[[httpx.Request], httpx.Response], type[Exception]]] = [
    (
        "403-scope",
        lambda r: httpx.Response(403, json=_google_error(403, "insufficientPermissions")),
        InsufficientScopeError,
    ),
    (
        "403-scope-details",
        lambda r: httpx.Response(
            403,
            json={
                "error": {
                    "code": 403,
                    "message": "x",
                    "status": "PERMISSION_DENIED",
                    "details": [{"reason": "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}],
                }
            },
        ),
        InsufficientScopeError,
    ),
    (
        "403-rate",
        lambda r: httpx.Response(403, json=_google_error(403, "rateLimitExceeded")),
        ExternalRateLimitError,
    ),
    (
        "403-quota",
        lambda r: httpx.Response(403, json=_google_error(403, "quotaExceeded")),
        ExternalRateLimitError,
    ),
    (
        "403-user-rate",
        lambda r: httpx.Response(
            403,
            json={
                "error": {
                    "code": 403,
                    "message": "secret user detail",
                    "status": "PERMISSION_DENIED",
                    "errors": [{"reason": "userRateLimitExceeded", "domain": "usageLimits"}],
                }
            },
        ),
        ExternalRateLimitError,
    ),
    (
        "403-forbidden",
        lambda r: httpx.Response(403, json=_google_error(403, "forbidden")),
        GoogleAccessDeniedError,
    ),
    (
        "403-admin-disabled",
        lambda r: httpx.Response(
            403,
            json={
                "error": {
                    "code": 403,
                    "message": "@ClassroomApiDisabled secret user detail",
                    "status": "PERMISSION_DENIED",
                }
            },
        ),
        GoogleAccessDeniedError,
    ),
    (
        "403-no-body",
        lambda r: httpx.Response(403, text="secret user detail"),
        GoogleAccessDeniedError,
    ),
    (
        "429",
        lambda r: httpx.Response(
            429, json=_google_error(429, "rateLimitExceeded"), headers={"Retry-After": "17"}
        ),
        ExternalRateLimitError,
    ),
    (
        "404",
        lambda r: httpx.Response(404, json=_google_error(404, "notFound")),
        ExternalNotFoundError,
    ),
    (
        "410",
        lambda r: httpx.Response(410, json=_google_error(410, "fullSyncRequired")),
        SyncTokenExpiredError,
    ),
    (
        "500",
        lambda r: httpx.Response(500, json=_google_error(500, "backendError")),
        ExternalServiceError,
    ),
    (
        "503-html",
        lambda r: httpx.Response(503, text="<html>secret user detail</html>"),
        ExternalServiceError,
    ),
    ("invalid-json", lambda r: httpx.Response(200, text="{not json"), ExternalServiceError),
    ("json-list", lambda r: httpx.Response(200, json=[1, 2]), ExternalServiceError),
    (
        "400",
        lambda r: httpx.Response(400, json=_google_error(400, "badRequest")),
        ExternalServiceError,
    ),
    ("timeout", _raise(httpx.ReadTimeout), ExternalTimeoutError),
    ("connect-timeout", _raise(httpx.ConnectTimeout), ExternalTimeoutError),
    ("connect", _raise(httpx.ConnectError), ExternalServiceError),
]


@pytest.mark.parametrize(
    ("handler", "expected"), [c[1:] for c in ERROR_CASES], ids=[c[0] for c in ERROR_CASES]
)
async def test_error_mapping(
    db_session: AsyncSession,
    handler: Callable[[httpx.Request], httpx.Response],
    expected: type[Exception],
) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user)
    http = FakeHttp().add("GET", API, handler=handler)
    with use_google(http):
        async with _client(db_session, user.id) as client:
            with pytest.raises(expected) as info:
                await client.get_json(API, {"q": "from:boss@example.com"})
    error = info.value
    assert type(error) is expected
    assert error.__cause__ is None and error.__context__ is None
    text = f"{error} {error!r} {getattr(error, 'details', '')}"
    assert "secret user detail" not in text
    assert "boss@example.com" not in text and "googleapis" not in text
    assert_no_secrets(text)
    assert not http.calls("POST", "/token")


async def test_error_codes_and_retry_after(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user)
    http = FakeHttp()
    http.add(
        "GET",
        API,
        status=429,
        json=_google_error(429, "rateLimitExceeded"),
        headers={"Retry-After": "17"},
    )
    http.add("GET", API, status=403, json=_google_error(403, "userRateLimitExceeded"))
    http.add("GET", API, status=410, json=_google_error(410, "fullSyncRequired"))
    with use_google(http):
        async with _client(db_session, user.id) as client:
            with pytest.raises(ExternalRateLimitError) as rate:
                await client.get_json(API)
            assert rate.value.retry_after == 17.0
            assert rate.value.details == {"status": 429, "reason": "rateLimitExceeded"}
            with pytest.raises(ExternalRateLimitError) as rate2:
                await client.get_json(API)
            assert rate2.value.retry_after is None
            with pytest.raises(ExternalServiceError) as gone:
                await client.get_json(API)
    assert gone.value.code == "sync_token_expired"
    assert isinstance(gone.value, SyncTokenExpiredError)
    assert ExternalServiceError.code == "external_service_error"


async def test_empty_success_body_is_empty_dict(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user)
    http = FakeHttp().add("GET", API, handler=lambda r: httpx.Response(204))
    with use_google(http):
        async with _client(db_session, user.id) as client:
            assert await client.get_json(API) == {}


# --- pagination ----------------------------------------------------------------------------


def _paged(pages: int) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        token = request.url.params.get("pageToken")
        index = int(token[1:]) if token else 0
        body: dict[str, Any] = {"items": [index]}
        if index + 1 < pages:
            body["nextPageToken"] = f"p{index + 1}"
        return httpx.Response(200, json=body)

    return handler


async def test_pages_follows_next_page_token(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user)
    http = FakeHttp().add("GET", API, handler=_paged(3))
    with use_google(http):
        async with _client(db_session, user.id) as client:
            pages = [p async for p in client.pages(API, {"maxResults": 2})]
    assert [p["items"] for p in pages] == [[0], [1], [2]]
    params = [FakeHttp.params(r) for r in http.requests]
    assert params == [
        {"maxResults": "2"},
        {"maxResults": "2", "pageToken": "p1"},
        {"maxResults": "2", "pageToken": "p2"},
    ]


async def test_pages_respects_max_pages(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user)
    http = FakeHttp().add("GET", API, handler=_paged(10))
    with use_google(http):
        async with _client(db_session, user.id) as client:
            pages = [p async for p in client.pages(API, max_pages=2)]
    assert len(pages) == 2
    assert len(http.requests) == 2


async def test_pages_custom_token_names(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user)
    http = FakeHttp()
    http.add("GET", API, json={"n": 1, "next": "abc"})
    http.add("GET", API, json={"n": 2})
    with use_google(http):
        async with _client(db_session, user.id) as client:
            cursor, nxt = "cursor", "next"
            pages = [
                p async for p in client.pages(API, page_token_param=cursor, next_token_key=nxt)
            ]
    assert [p["n"] for p in pages] == [1, 2]
    assert FakeHttp.params(http.requests[1]) == {"cursor": "abc"}


async def test_pages_stops_when_the_deadline_passes(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user)
    ticks = [0.0]
    paged = _paged(10)

    def slow(request: httpx.Request) -> httpx.Response:
        ticks[0] += 4.0  # each page takes 4 "seconds"
        return paged(request)

    http = FakeHttp().add("GET", API, handler=slow)
    with use_google(http):
        async with _client(db_session, user.id) as client:
            pages = [p async for p in client.pages(API, deadline=10.0, clock=lambda: ticks[0])]
    # Pages are fetched at t=0, 4 and 8; at t=12 the deadline (10) has passed.
    assert [p["items"] for p in pages] == [[0], [1], [2]]
    assert len(http.requests) == 3
    assert pages[-1]["nextPageToken"] == "p3"  # callers see the listing as incomplete


async def test_pages_always_fetches_the_first_page(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user)
    http = FakeHttp().add("GET", API, handler=_paged(3))
    with use_google(http):
        async with _client(db_session, user.id) as client:
            pages = [p async for p in client.pages(API, deadline=0.0, clock=lambda: 5.0)]
    # An empty result would look like a complete, empty listing: one page is always read.
    assert len(pages) == 1 and pages[0]["nextPageToken"] == "p1"
    assert len(http.requests) == 1


# --- total request timeout -------------------------------------------------------------------


async def _stalled(_request: httpx.Request) -> httpx.Response:
    # MockTransport ignores httpx's per-phase timeouts: only the total timeout can stop this.
    await asyncio.sleep(5)
    return httpx.Response(200, json={})


@pytest.mark.parametrize("expired", [False, True], ids=["api-request", "token-refresh"])
async def test_slow_request_hits_the_total_timeout(db_session: AsyncSession, expired: bool) -> None:
    user = await make_user(db_session)
    expires_at = FIXED_NOW - timedelta(minutes=1) if expired else None
    if expires_at is None:
        await connect_google(db_session, user)
    else:
        await connect_google(db_session, user, expires_at=expires_at)
    settings = google_settings(google_api_timeout_seconds=0.05)
    token = GOOGLE_TRANSPORT.set(httpx.MockTransport(_stalled))
    try:
        async with GoogleApiClient(db_session, settings, user.id, now=fixed_now) as client:
            with pytest.raises(ExternalTimeoutError) as info:
                await asyncio.wait_for(client.get_json(API), timeout=2)
    finally:
        GOOGLE_TRANSPORT.reset(token)
    assert info.value.__context__ is None
    assert_no_secrets(info.value, info.value.args)


# --- scopes, connection, isolation ---------------------------------------------------------


async def test_require_service_with_partial_scopes(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user, services=["calendar"])
    async with _client(db_session, user.id) as client:
        await client.require_service("calendar")
        with pytest.raises(InsufficientScopeError):
            await client.require_service("gmail")
        with pytest.raises(InsufficientScopeError):
            await client.require_service("classroom")
        assert "https://www.googleapis.com/auth/calendar.readonly" in (
            await client.granted_scopes()
        )
        integration = await client.integration()
        assert integration.user_id == user.id


async def test_not_connected(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    http = FakeHttp()
    with use_google(http):
        async with _client(db_session, user.id) as client:
            with pytest.raises(IntegrationNotConnectedError):
                await client.integration()
            with pytest.raises(IntegrationNotConnectedError):
                await client.get_json(API)
            with pytest.raises(IntegrationNotConnectedError):
                await client.require_service("calendar")
    assert http.requests == []


async def test_disconnected_integration_not_used(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user)
    await GoogleCredentialStore(db_session, google_settings()).clear(user.id)
    await db_session.commit()
    async with _client(db_session, user.id) as client:
        with pytest.raises(IntegrationNotConnectedError):
            await client.get_json(API)


async def test_each_user_gets_own_token(db_session: AsyncSession) -> None:
    alice = await make_user(db_session)
    bob = await make_user(db_session)
    carol = await make_user(db_session)
    await connect_google(db_session, alice, access_token="ya29.alice")  # noqa: S106
    await connect_google(db_session, bob, access_token="ya29.bob")  # noqa: S106
    http = FakeHttp().add("GET", API, json={})
    with use_google(http):
        async with _client(db_session, bob.id) as client:
            await client.get_json(API)
        async with _client(db_session, alice.id) as client:
            await client.get_json(API)
        async with _client(db_session, carol.id) as client:
            with pytest.raises(IntegrationNotConnectedError):
                await client.get_json(API)
    assert [_bearer(r) for r in http.requests] == ["Bearer ya29.bob", "Bearer ya29.alice"]


async def test_aclose_is_idempotent(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user)
    http = FakeHttp().add("GET", API, json={})
    with use_google(http):
        client = _client(db_session, user.id)
        await client.aclose()  # never opened
        await client.get_json(API)
        await client.aclose()
        await client.aclose()
        await client.get_json(API)  # a new HTTP client is created lazily
        await client.aclose()
    assert len(http.requests) == 2


# --- secrecy -------------------------------------------------------------------------------


async def test_no_secret_in_errors_or_logs(
    db_session: AsyncSession, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = await make_user(db_session)
    path = "https://www.googleapis.com/calendar/v3/calendars/owner@example.com/events"
    errors: list[IntegrationError] = []
    with capture_logs() as logs, caplog.at_level(logging.DEBUG):
        # The module logger may be cached from an earlier test; bind a fresh proxy.
        monkeypatch.setattr(
            google_http, "logger", structlog.get_logger("app.integrations.google.http")
        )
        for _name, handler, _expected in ERROR_CASES:
            integration = await connect_google(db_session, user)
            http = FakeHttp().add("GET", path, handler=handler)
            with use_google(http):
                async with _client(db_session, user.id) as client:
                    with pytest.raises(IntegrationError) as info:
                        await client.get_json(path, {"q": "subject:secret"})
                    errors.append(info.value)
            assert integration.user_id == user.id
        # Refresh failures (token endpoint) too.
        for status, body in ((400, {"error": "invalid_grant"}), (500, {"error": "x"})):
            await connect_google(db_session, user, expires_at=FIXED_NOW)
            http = FakeHttp().add("POST", GOOGLE_TOKEN_URL, status=status, json=body)
            with use_google(http):
                async with _client(db_session, user.id) as client:
                    with pytest.raises(IntegrationError) as info:
                        await client.get_json(path)
                    errors.append(info.value)
        # Successful refresh logs nothing secret either.
        await connect_google(db_session, user, expires_at=FIXED_NOW)
        http = FakeHttp().add("POST", GOOGLE_TOKEN_URL, json=token_response())
        http.add("GET", path, json={})
        with use_google(http):
            async with _client(db_session, user.id) as client:
                await client.get_json(path)
    assert logs, "expected log entries"
    allowed = {
        "event",
        "log_level",
        "method",
        "host",
        "path",
        "status",
        "reason",
        "error_type",
        "error",
        "grant_type",
    }
    for entry in logs:
        assert set(entry) <= allowed, entry
        assert_no_secrets(entry)
        assert "example.com" not in str(entry) and "secret" not in str(entry).replace(
            "client_secret", ""
        )
    for error in errors:
        text = f"{error} {error!r} {error.details}"
        assert_no_secrets(text)
        assert "example.com" not in text and "subject" not in text
        assert error.__cause__ is None and error.__context__ is None
    assert_no_secrets(caplog.text)
    assert "subject:secret" not in caplog.text


async def test_access_denied_403_is_distinct_from_scope_and_rate_limit(
    db_session: AsyncSession,
) -> None:
    """A school admin disabling Classroom answers 403 PERMISSION_DENIED with no scope or
    rate-limit reason: it maps to a 403 ``google_access_denied``, not a 502."""
    user = await make_user(db_session)
    await connect_google(db_session, user)
    denied = {"error": {"code": 403, "message": "denied", "status": "PERMISSION_DENIED"}}
    rate = {
        "error": {
            "code": 403,
            "status": "PERMISSION_DENIED",
            "errors": [{"reason": "rateLimitExceeded"}],
        }
    }
    http = FakeHttp()
    http.add("GET", API, status=403, json=denied)
    http.add("GET", API, status=403, json=rate, headers={"Retry-After": "5"})
    with use_google(http):
        async with _client(db_session, user.id) as client:
            with pytest.raises(GoogleAccessDeniedError) as info:
                await client.get_json(API)
            with pytest.raises(ExternalRateLimitError) as limited:
                await client.get_json(API)
    error = info.value
    assert error.code == "google_access_denied" and error.status_code == 403
    assert not isinstance(error, InsufficientScopeError | ExternalServiceError)
    assert error.details == {"status": 403, "reason": "PERMISSION_DENIED"}
    assert limited.value.retry_after == 5.0
    assert limited.value.details == {"status": 403, "reason": "rateLimitExceeded"}
    assert not http.calls("POST", "/token")


# --- token endpoint unreachable and Retry-After parsing ---------------------------------------


async def test_token_request_connect_error_is_a_service_error() -> None:
    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(refused)) as c:
        with pytest.raises(ExternalServiceError) as info:
            await token_request(c, google_settings(), {"grant_type": "refresh_token"})
    assert not isinstance(info.value, ReauthorizationRequiredError | TokenEndpointError)
    assert info.value.code == "external_service_error"
    assert info.value.__context__ is None and info.value.__cause__ is None
    assert_no_secrets(info.value, info.value.args)


async def test_refresh_connect_error_keeps_the_connection(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    integration = await connect_google(
        db_session, user, expires_at=FIXED_NOW - timedelta(minutes=1)
    )

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    http = FakeHttp().add("POST", GOOGLE_TOKEN_URL, handler=refused)
    with use_google(http):
        async with _client(db_session, user.id) as client:
            with pytest.raises(ExternalServiceError) as info:
                await client.get_json(API)
    assert not isinstance(info.value, ReauthorizationRequiredError)
    assert http.calls("GET", "/calendarList") == []
    await db_session.rollback()
    await db_session.refresh(integration)
    assert integration.status == IntegrationStatus.CONNECTED  # a network blip is not a revoke


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("17", 17.0),
        (" 2.5 ", 2.5),
        ("0", 0.0),
        ("soon", None),
        ("-5", None),
        ("nan", None),
        ("inf", None),
        ("", None),
        # HTTP-date form is not parsed: callers fall back to their default back-off.
        ("Wed, 23 Dec 2026 07:28:00 GMT", None),
    ],
)
async def test_retry_after_header_parsing(
    db_session: AsyncSession, header: str, expected: float | None
) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user)
    http = FakeHttp().add(
        "GET",
        API,
        status=429,
        json=_google_error(429, "rateLimitExceeded"),
        headers={"Retry-After": header},
    )
    with use_google(http):
        async with _client(db_session, user.id) as client:
            with pytest.raises(ExternalRateLimitError) as info:
                await client.get_json(API)
    assert info.value.retry_after == expected

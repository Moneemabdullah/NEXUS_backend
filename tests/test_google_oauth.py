"""GoogleOAuthService: authorization URL, PKCE, single-use state, code exchange, scope checks,
encrypted storage, disconnect/revoke and purge. SQLite and (when configured) PostgreSQL."""

import base64
import hashlib
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from app.core.config import Settings
from app.integrations.crypto import CredentialCipher
from app.integrations.errors import (
    IntegrationNotConfiguredError,
    OAuthCallbackError,
    OAuthStateError,
)
from app.integrations.google import oauth as oauth_module
from app.integrations.google.credentials import GoogleCredentialStore
from app.integrations.google.http import GOOGLE_REVOKE_URL, GOOGLE_TOKEN_URL, GOOGLE_USERINFO_URL
from app.integrations.google.oauth import (
    GOOGLE_AUTH_URL,
    AuthorizationStart,
    GoogleOAuthService,
    code_challenge,
    configuration_problems,
)
from app.integrations.google.scopes import ALL_SERVICES, granted_services, scopes_for
from app.models import (
    CalendarEvent,
    DataSource,
    DeadlineVerification,
    ExternalRecord,
    ExternalRecordType,
    ExtractedDeadline,
    Integration,
    IntegrationStatus,
    IntegrationSyncState,
    Notification,
    NotificationChannel,
    NotificationType,
    OAuthState,
    User,
)
from tests.fakes import FIXED_NOW, make_user
from tests.google_fakes import (
    ACCESS_TOKEN,
    AUTH_CODE,
    REDIRECT_URI,
    REFRESH_TOKEN,
    TEST_FERNET_KEY_2,
    FakeHttp,
    assert_no_secrets,
    connect_google,
    google_settings,
    token_response,
    use_google,
)

USERINFO = {"sub": "google-sub-42", "email": "owner@example.com", "email_verified": True}


@pytest.fixture(autouse=True)
def _fresh_oauth_logger(monkeypatch: pytest.MonkeyPatch) -> None:
    """An app built by an earlier test may have configured structlog with a level filter
    (dropping info events), and the module logger may be cached
    (cache_logger_on_first_use). This logger lets every level through, never caches (so
    capture_logs' processors apply when active) and writes nowhere."""
    monkeypatch.setattr(
        oauth_module,
        "logger",
        structlog.wrap_logger(
            structlog.ReturnLogger(),
            wrapper_class=structlog.make_filtering_bound_logger(logging.DEBUG),
            cache_logger_on_first_use=False,
        ),
    )


def clock(at: datetime = FIXED_NOW) -> Callable[[], datetime]:
    return lambda: at


def service(
    session: AsyncSession, settings: Settings | None = None, *, now: datetime = FIXED_NOW
) -> GoogleOAuthService:
    return GoogleOAuthService(session, settings or google_settings(), now=clock(now))


def google_http(
    token: dict[str, Any] | None = None, *, token_status: int = 200, userinfo: Any = USERINFO
) -> FakeHttp:
    http = FakeHttp()
    http.add("POST", GOOGLE_TOKEN_URL, json=token or token_response(), status=token_status)
    http.add("GET", GOOGLE_USERINFO_URL, json=userinfo)
    return http


def url_params(start: AuthorizationStart) -> dict[str, list[str]]:
    return parse_qs(urlsplit(start.authorization_url).query, keep_blank_values=True)


def state_of(start: AuthorizationStart) -> str:
    return url_params(start)["state"][0]


async def state_row(session: AsyncSession, state: str) -> OAuthState:
    row = await session.scalar(
        select(OAuthState)
        .where(OAuthState.state_hash == hashlib.sha256(state.encode()).hexdigest())
        .execution_options(populate_existing=True)
    )
    assert row is not None
    return row


async def google_row(session: AsyncSession, user: User) -> Integration | None:
    return await GoogleCredentialStore(session, google_settings()).get_integration(user.id)


async def connect_via_flow(
    session: AsyncSession,
    user: User,
    http: FakeHttp | None = None,
    *,
    services: list[Any] | None = None,
) -> tuple[Integration, FakeHttp]:
    oauth = service(session)
    start = await oauth.start(user.id, services)
    http = http or google_http()
    with use_google(http):
        integration = await oauth.complete(state=state_of(start), code=AUTH_CODE, error=None)
    return integration, http


# --- configuration -------------------------------------------------------------------------


async def test_start_not_configured_lists_missing_names(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    settings = google_settings(
        google_client_id=None, google_client_secret=None, google_token_encryption_key=None
    )
    with pytest.raises(IntegrationNotConfiguredError) as info:
        await service(db_session, settings).start(user.id)
    assert info.value.code == "integration_not_configured"
    assert info.value.status_code == 503
    assert info.value.details == {
        "missing": ["GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "GOOGLE_TOKEN_ENCRYPTION_KEY"]
    }
    assert await db_session.scalar(select(func.count()).select_from(OAuthState)) == 0


def test_configuration_problems_invalid_values() -> None:
    settings = google_settings(
        google_redirect_uri="http://evil.example.com/cb",
        google_token_encryption_key="nope",  # noqa: S106 (invalid on purpose)
    )
    assert configuration_problems(settings) == {
        "invalid": ["GOOGLE_REDIRECT_URI", "GOOGLE_TOKEN_ENCRYPTION_KEY"]
    }
    assert configuration_problems(google_settings()) == {}


async def test_start_requires_encryption_key(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    with pytest.raises(IntegrationNotConfiguredError) as info:
        await service(db_session, google_settings(google_token_encryption_key=None)).start(user.id)
    assert info.value.details == {"missing": ["GOOGLE_TOKEN_ENCRYPTION_KEY"]}


# --- authorization URL, state and PKCE -----------------------------------------------------


async def test_authorization_url_parameters_are_exact(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    start = await service(db_session).start(user.id)

    parts = urlsplit(start.authorization_url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == GOOGLE_AUTH_URL
    params = url_params(start)
    assert all(len(v) == 1 for v in params.values())
    flat = {k: v[0] for k, v in params.items()}
    state = flat.pop("state")
    challenge = flat.pop("code_challenge")
    assert flat == {
        "response_type": "code",
        "client_id": "test-client-id.apps.googleusercontent.com",
        "redirect_uri": REDIRECT_URI,
        "scope": " ".join(scopes_for(list(ALL_SERVICES))),
        "code_challenge_method": "S256",
        "access_type": "offline",
        "include_granted_scopes": "false",
        "prompt": "consent",
    }
    assert start.scopes == scopes_for(list(ALL_SERVICES))
    assert start.expires_at == FIXED_NOW + timedelta(minutes=10)
    assert len(state) >= 43

    row = await state_row(db_session, state)
    verifier = CredentialCipher.from_settings(google_settings()).decrypt(
        row.encrypted_code_verifier
    )
    assert 43 <= len(verifier) <= 128
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    assert challenge == expected.rstrip(b"=").decode() == code_challenge(verifier)
    assert "=" not in challenge
    assert row.user_id == user.id
    assert row.used_at is None
    assert row.requested_scopes == start.scopes


async def test_state_and_verifier_never_stored_in_plaintext(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    start = await service(db_session).start(user.id)
    state = state_of(start)
    row = await state_row(db_session, state)
    assert row.state_hash == hashlib.sha256(state.encode()).hexdigest()
    verifier = CredentialCipher.from_settings(google_settings()).decrypt(
        row.encrypted_code_verifier
    )
    for column in (row.state_hash, row.encrypted_code_verifier, str(row.requested_scopes)):
        assert state not in column
        assert verifier not in column


async def test_start_with_selected_services(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    start = await service(db_session).start(user.id, ["calendar"])
    assert start.scopes == scopes_for(["calendar"])
    assert url_params(start)["scope"] == [" ".join(scopes_for(["calendar"]))]


async def test_new_start_replaces_previous_state(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    oauth = service(db_session)
    first = await oauth.start(user.id)
    second = await oauth.start(user.id)
    rows = (await db_session.scalars(select(OAuthState))).all()
    assert len(rows) == 1
    with use_google(google_http()) as http, pytest.raises(OAuthStateError):
        await oauth.complete(state=state_of(first), code=AUTH_CODE, error=None)
    assert http.requests == []
    with use_google(google_http()):
        await oauth.complete(state=state_of(second), code=AUTH_CODE, error=None)


# --- callback: success ----------------------------------------------------------------------


async def test_complete_exchanges_code_with_pkce_and_stores_encrypted(
    db_session: AsyncSession,
) -> None:
    user = await make_user(db_session)
    oauth = service(db_session)
    start = await oauth.start(user.id)
    state = state_of(start)
    row = await state_row(db_session, state)
    verifier = CredentialCipher.from_settings(google_settings()).decrypt(
        row.encrypted_code_verifier
    )

    with use_google(google_http()) as http:
        integration = await oauth.complete(state=state, code=AUTH_CODE, error=None)

    (token_call,) = http.calls("POST", "/token")
    form = FakeHttp.form(token_call)
    assert form["grant_type"] == "authorization_code"
    assert form["code"] == AUTH_CODE
    assert form["code_verifier"] == verifier
    assert code_challenge(form["code_verifier"]) == url_params(start)["code_challenge"][0]
    assert form["redirect_uri"] == REDIRECT_URI
    (userinfo_call,) = http.calls("GET", "/userinfo")
    assert userinfo_call.headers["Authorization"] == f"Bearer {ACCESS_TOKEN}"
    assert ACCESS_TOKEN not in str(userinfo_call.url)

    assert integration.user_id == user.id
    assert integration.status == IntegrationStatus.CONNECTED
    assert integration.account_label == "owner@example.com"
    assert integration.external_account_id == "google-sub-42"
    assert integration.scopes == scopes_for(list(ALL_SERVICES))
    assert integration.token_expires_at is not None

    raw = integration.encrypted_credentials or ""
    for secret in (ACCESS_TOKEN, REFRESH_TOKEN, AUTH_CODE):
        assert secret not in raw
    _, creds = await GoogleCredentialStore(db_session, google_settings()).load(user.id)
    assert creds.access_token == ACCESS_TOKEN
    assert creds.refresh_token == REFRESH_TOKEN
    assert creds.expires_at is not None
    assert creds.expires_at == FIXED_NOW + timedelta(seconds=3599)

    used = await state_row(db_session, state)
    assert used.used_at is not None


async def test_partial_grant_stores_only_granted_services(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    http = google_http(token_response(services=["calendar"]))
    integration, _ = await connect_via_flow(db_session, user, http)
    assert integration.scopes == scopes_for(["calendar"])
    assert granted_services(integration.scopes) == ["calendar"]


async def test_reconnect_without_refresh_token_keeps_old_one(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await connect_via_flow(db_session, user)
    new_access = "ya29.second-access-token"
    http = google_http(token_response(access_token=new_access, refresh_token=None))
    await connect_via_flow(db_session, user, http)
    _, creds = await GoogleCredentialStore(db_session, google_settings()).load(user.id)
    assert creds.access_token == new_access
    assert creds.refresh_token == REFRESH_TOKEN
    count = await db_session.scalar(select(func.count()).select_from(Integration))
    assert count == 1


async def test_userinfo_failure_still_connects_without_label(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    http = FakeHttp()
    http.add("POST", GOOGLE_TOKEN_URL, json=token_response())
    http.add("GET", GOOGLE_USERINFO_URL, json={"error": "x"}, status=500)
    integration, _ = await connect_via_flow(db_session, user, http)
    assert integration.status == IntegrationStatus.CONNECTED
    assert integration.account_label is None


# --- callback: failures ----------------------------------------------------------------------


@pytest.mark.parametrize("state", [None, "", "unknown-state-value", "x" * 5000])
async def test_unknown_or_missing_state_rejected(db_session: AsyncSession, state: Any) -> None:
    user = await make_user(db_session)
    await service(db_session).start(user.id)
    with use_google(google_http()) as http, pytest.raises(OAuthStateError) as info:
        await service(db_session).complete(state=state, code=AUTH_CODE, error=None)
    assert info.value.code == "invalid_oauth_state"
    assert http.requests == []
    assert await google_row(db_session, user) is None


async def test_expired_state_rejected_and_consumed(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    start = await service(db_session).start(user.id)
    late = service(db_session, now=FIXED_NOW + timedelta(minutes=10, seconds=1))
    with use_google(google_http()) as http, pytest.raises(OAuthStateError):
        await late.complete(state=state_of(start), code=AUTH_CODE, error=None)
    assert http.requests == []
    assert (await state_row(db_session, state_of(start))).used_at is not None
    assert await google_row(db_session, user) is None


async def test_state_is_single_use(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    oauth = service(db_session)
    start = await oauth.start(user.id)
    with use_google(google_http()):
        await oauth.complete(state=state_of(start), code=AUTH_CODE, error=None)
    with use_google(google_http()) as http, pytest.raises(OAuthStateError):
        await oauth.complete(state=state_of(start), code=AUTH_CODE, error=None)
    assert http.requests == []


async def test_state_marked_used_even_when_exchange_fails(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    oauth = service(db_session)
    start = await oauth.start(user.id)
    bad = google_http({"error": "invalid_grant"}, token_status=400)
    with use_google(bad), pytest.raises(OAuthCallbackError) as info:
        await oauth.complete(state=state_of(start), code=AUTH_CODE, error=None)
    assert info.value.code == "oauth_failed"
    assert (await state_row(db_session, state_of(start))).used_at is not None
    assert await google_row(db_session, user) is None

    with use_google(google_http()) as http, pytest.raises(OAuthStateError):
        await oauth.complete(state=state_of(start), code=AUTH_CODE, error=None)
    assert http.requests == []


async def test_google_access_denied(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    oauth = service(db_session)
    start = await oauth.start(user.id)
    with use_google(google_http()) as http, pytest.raises(OAuthCallbackError) as info:
        await oauth.complete(state=state_of(start), code=None, error="access_denied")
    assert info.value.code == "access_denied"
    assert http.requests == []
    assert (await state_row(db_session, state_of(start))).used_at is not None


async def test_unknown_google_error_is_not_reflected(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    oauth = service(db_session)
    start = await oauth.start(user.id)
    with pytest.raises(OAuthCallbackError) as info:
        await oauth.complete(state=state_of(start), code=None, error="<script>alert(1)</script>")
    assert info.value.code == "oauth_failed"
    assert "script" not in info.value.message


async def test_missing_code_fails(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    oauth = service(db_session)
    start = await oauth.start(user.id)
    with use_google(google_http()) as http, pytest.raises(OAuthCallbackError) as info:
        await oauth.complete(state=state_of(start), code=None, error=None)
    assert info.value.code == "oauth_failed"
    assert http.requests == []


async def test_unexpected_scope_revokes_token(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    body = token_response()
    body["scope"] += " https://www.googleapis.com/auth/gmail.send"
    http = google_http(body)
    http.add("POST", GOOGLE_REVOKE_URL, json={})
    oauth = service(db_session)
    start = await oauth.start(user.id)
    with use_google(http), pytest.raises(OAuthCallbackError) as info:
        await oauth.complete(state=state_of(start), code=AUTH_CODE, error=None)
    assert info.value.code == "unexpected_scope"
    (revoke_call,) = http.calls("POST", "/revoke")
    assert FakeHttp.form(revoke_call) == {"token": REFRESH_TOKEN}
    assert await google_row(db_session, user) is None


async def test_email_scope_alias_is_accepted(db_session: AsyncSession) -> None:
    """Google's real token response lists ``email`` next to ``userinfo.email`` (seen live)."""
    user = await make_user(db_session)
    body = token_response()
    body["scope"] = (
        "email https://www.googleapis.com/auth/classroom.student-submissions.me.readonly "
        + body["scope"]
    )
    oauth = service(db_session)
    start = await oauth.start(user.id)
    with use_google(google_http(body)) as http:
        integration = await oauth.complete(state=state_of(start), code=AUTH_CODE, error=None)
    assert http.calls("POST", "/revoke") == []
    assert "email" not in integration.scopes
    assert not any("student-submissions" in scope for scope in integration.scopes)
    assert "https://www.googleapis.com/auth/userinfo.email" in integration.scopes


async def test_cross_user_state_attaches_only_to_its_owner(db_session: AsyncSession) -> None:
    alice = await make_user(db_session, "alice@example.com")
    bob = await make_user(db_session, "bob@example.com")
    start = await service(db_session).start(alice.id)
    await service(db_session).start(bob.id)  # Bob's own pending state is untouched
    with use_google(google_http()):
        integration = await service(db_session).complete(
            state=state_of(start), code=AUTH_CODE, error=None
        )
    assert integration.user_id == alice.id
    assert await google_row(db_session, bob) is None
    bob_states = await db_session.scalar(
        select(func.count()).select_from(OAuthState).where(OAuthState.user_id == bob.id)
    )
    assert bob_states == 1


# --- disconnect / revoke -------------------------------------------------------------------


async def _sync_state(session: AsyncSession, integration: Integration) -> None:
    session.add(
        IntegrationSyncState(
            integration_id=integration.id, user_id=integration.user_id, resource="gmail"
        )
    )
    await session.commit()


async def test_disconnect_clears_locally_without_calling_google(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    integration = await connect_google(db_session, user)
    await _sync_state(db_session, integration)
    with use_google(FakeHttp()) as http:
        result = await service(db_session).disconnect(user.id, revoke=False)
    assert http.requests == []
    assert (result.revoked, result.revoke_error, result.data_purged) == (False, None, False)
    row = await google_row(db_session, user)
    assert row is not None
    assert row.status == IntegrationStatus.NOT_CONNECTED
    assert row.encrypted_credentials is None
    assert row.scopes == []
    assert row.account_label is None
    assert await db_session.scalar(select(func.count()).select_from(IntegrationSyncState)) == 0


async def test_disconnect_when_never_connected(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    with use_google(FakeHttp()) as http:
        result = await service(db_session).disconnect(user.id, revoke=True)
    assert http.requests == []
    assert (result.revoked, result.revoke_error) == (False, None)


@pytest.mark.parametrize(
    ("status", "body", "revoked", "error"),
    [
        (200, {}, True, None),
        (400, {"error": "invalid_token"}, True, None),
        (400, {"error": "unsupported_token_type"}, False, "external_service_error"),
        (503, {"error": "backend"}, False, "external_service_error"),
    ],
)
async def test_revoke_outcomes_always_clear(
    db_session: AsyncSession, status: int, body: Any, revoked: bool, error: str | None
) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user)
    http = FakeHttp().add("POST", GOOGLE_REVOKE_URL, json=body, status=status)
    with use_google(http):
        result = await service(db_session).disconnect(user.id, revoke=True)
    (call,) = http.calls("POST", "/revoke")
    assert FakeHttp.form(call) == {"token": REFRESH_TOKEN}
    assert result.revoked is revoked
    assert result.revoke_error == error
    row = await google_row(db_session, user)
    assert row is not None
    assert row.encrypted_credentials is None
    assert row.status == IntegrationStatus.NOT_CONNECTED


async def test_revoke_uses_access_token_without_refresh_token(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user, refresh_token=None)
    http = FakeHttp().add("POST", GOOGLE_REVOKE_URL, json={})
    with use_google(http):
        result = await service(db_session).disconnect(user.id, revoke=True)
    assert FakeHttp.form(http.calls("POST", "/revoke")[0]) == {"token": ACCESS_TOKEN}
    assert result.revoked is True


async def test_revoke_timeout_reported_and_cleared(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user)

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    http = FakeHttp().add("POST", GOOGLE_REVOKE_URL, handler=timeout)
    with use_google(http):
        result = await service(db_session).disconnect(user.id, revoke=True)
    assert (result.revoked, result.revoke_error) == (False, "external_timeout")
    row = await google_row(db_session, user)
    assert row is not None and row.encrypted_credentials is None


async def test_disconnect_only_affects_caller(db_session: AsyncSession) -> None:
    alice = await make_user(db_session)
    bob = await make_user(db_session)
    await connect_google(db_session, alice)
    bob_integration = await connect_google(db_session, bob)
    await _sync_state(db_session, bob_integration)
    await service(db_session).disconnect(alice.id, revoke=False)
    row = await google_row(db_session, bob)
    assert row is not None and row.status == IntegrationStatus.CONNECTED
    assert row.encrypted_credentials is not None
    assert await db_session.scalar(select(func.count()).select_from(IntegrationSyncState)) == 1


async def _seed_synced_data(session: AsyncSession, user: User, integration: Integration) -> None:
    record = ExternalRecord(
        user_id=user.id,
        integration_id=integration.id,
        source=DataSource.GOOGLE_CLASSROOM,
        record_type=ExternalRecordType.COURSEWORK,
        external_id="cw-1",
        title="Essay",
        first_seen_at=FIXED_NOW,
        last_seen_at=FIXED_NOW,
    )
    session.add(record)
    google_event = CalendarEvent(
        user_id=user.id,
        integration_id=integration.id,
        title="Lecture",
        starts_at=FIXED_NOW,
        ends_at=FIXED_NOW + timedelta(hours=1),
        source=DataSource.GOOGLE_CALENDAR,
        external_id="ev-1",
    )
    manual_event = CalendarEvent(
        user_id=user.id,
        title="Manual",
        starts_at=FIXED_NOW,
        ends_at=FIXED_NOW + timedelta(hours=1),
    )
    session.add_all([google_event, manual_event])
    await session.flush()
    session.add(
        ExtractedDeadline(
            user_id=user.id,
            source=DataSource.GOOGLE_CLASSROOM,
            source_external_id="cw-1",
            external_record_id=record.id,
            extractor="classroom_due_date",
            title="Essay",
            due_at=FIXED_NOW + timedelta(days=2),
            confidence=1.0,
            verification=DeadlineVerification.VERIFIED,
            extracted_at=FIXED_NOW,
        )
    )
    await session.commit()


async def _counts(session: AsyncSession, user: User) -> tuple[int, int, int, int]:
    async def count(model: Any, *where: Any) -> int:
        value = await session.scalar(
            select(func.count()).select_from(model).where(model.user_id == user.id, *where)
        )
        return int(value or 0)

    return (
        await count(ExternalRecord),
        await count(ExtractedDeadline),
        await count(CalendarEvent, CalendarEvent.source == DataSource.GOOGLE_CALENDAR),
        await count(CalendarEvent, CalendarEvent.source == DataSource.MANUAL),
    )


async def test_purge_data_deletes_only_callers_google_data(db_session: AsyncSession) -> None:
    alice = await make_user(db_session)
    bob = await make_user(db_session)
    alice_integration = await connect_google(db_session, alice)
    bob_integration = await connect_google(db_session, bob)
    await _seed_synced_data(db_session, alice, alice_integration)
    await _seed_synced_data(db_session, bob, bob_integration)

    result = await service(db_session).disconnect(alice.id, revoke=False, purge_data=True)

    assert result.data_purged is True
    assert await _counts(db_session, alice) == (0, 0, 0, 1)
    assert await _counts(db_session, bob) == (1, 1, 1, 1)


async def test_disconnect_without_purge_keeps_data(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    integration = await connect_google(db_session, user)
    await _seed_synced_data(db_session, user, integration)
    result = await service(db_session).disconnect(user.id, revoke=False)
    assert result.data_purged is False
    assert await _counts(db_session, user) == (1, 1, 1, 1)


# --- account allow-list (GOOGLE_ALLOWED_ACCOUNT_EMAILS / OWNER_EMAIL) -----------------------

OTHER_USERINFO = {"sub": "google-sub-evil", "email": "attacker@example.net", "email_verified": True}


def allow_list_http(userinfo: Any) -> FakeHttp:
    http = google_http(userinfo=userinfo)
    http.add("POST", GOOGLE_REVOKE_URL, json={})
    return http


async def test_allowed_accounts_setting_is_normalized() -> None:
    settings = google_settings(google_allowed_account_emails=" Owner@Example.com, ,b@x.io ")
    assert settings.google_allowed_account_emails == ["owner@example.com", "b@x.io"]
    assert settings.google_allowed_accounts == frozenset({"owner@example.com", "b@x.io"})
    assert google_settings(google_allowed_account_emails="  ").google_allowed_accounts is None
    assert google_settings().google_allowed_accounts is None
    owner = google_settings(owner_email="Owner@Example.com")
    assert owner.google_allowed_accounts == frozenset({"owner@example.com"})
    both = google_settings(owner_email="owner@example.com", google_allowed_account_emails="b@x.io")
    assert both.google_allowed_accounts == frozenset({"b@x.io"})


async def test_login_hint_only_for_a_single_allowed_account(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    one = google_settings(google_allowed_account_emails="Owner@Example.com")
    start = await service(db_session, one).start(user.id)
    assert url_params(start)["login_hint"] == ["owner@example.com"]

    two = google_settings(google_allowed_account_emails="owner@example.com,b@x.io")
    assert "login_hint" not in url_params(await service(db_session, two).start(user.id))
    assert "login_hint" not in url_params(await service(db_session).start(user.id))


async def test_wrong_account_rejected_and_revoked(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user)  # the owner's existing connection
    settings = google_settings(google_allowed_account_emails="owner@example.com")
    oauth = service(db_session, settings)
    start = await oauth.start(user.id)
    http = allow_list_http(OTHER_USERINFO)
    with use_google(http), pytest.raises(OAuthCallbackError) as info:
        await oauth.complete(state=state_of(start), code=AUTH_CODE, error=None)
    assert info.value.code == "google_account_not_allowed"
    assert "attacker" not in f"{info.value.message} {info.value.details}"
    (revoke_call,) = http.calls("POST", "/revoke")
    assert FakeHttp.form(revoke_call) == {"token": REFRESH_TOKEN}
    # The owner's connection is untouched.
    row = await google_row(db_session, user)
    assert row is not None and row.status == IntegrationStatus.CONNECTED
    assert row.account_label == "owner@example.com"
    assert row.external_account_id == "google-sub-123"


@pytest.mark.parametrize(
    "userinfo",
    [
        {"sub": "google-sub-42", "email": "owner@example.com", "email_verified": False},
        {"sub": "google-sub-42", "email": "owner@example.com"},
        {"sub": "google-sub-42", "email": "owner@example.com", "email_verified": "true"},
        {"sub": "google-sub-42"},
    ],
)
async def test_unverified_or_missing_email_rejected(
    db_session: AsyncSession, userinfo: dict[str, Any]
) -> None:
    user = await make_user(db_session)
    settings = google_settings(google_allowed_account_emails="owner@example.com")
    oauth = service(db_session, settings)
    start = await oauth.start(user.id)
    http = allow_list_http(userinfo)
    with use_google(http), pytest.raises(OAuthCallbackError) as info:
        await oauth.complete(state=state_of(start), code=AUTH_CODE, error=None)
    assert info.value.code == "google_account_not_allowed"
    assert len(http.calls("POST", "/revoke")) == 1
    assert await google_row(db_session, user) is None


async def test_userinfo_unavailable_rejected_with_allow_list(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    settings = google_settings(owner_email="owner@example.com")
    oauth = service(db_session, settings)
    start = await oauth.start(user.id)
    http = FakeHttp()
    http.add("POST", GOOGLE_TOKEN_URL, json=token_response())
    http.add("GET", GOOGLE_USERINFO_URL, json={"error": "x"}, status=500)
    http.add("POST", GOOGLE_REVOKE_URL, json={})
    with use_google(http), pytest.raises(OAuthCallbackError):
        await oauth.complete(state=state_of(start), code=AUTH_CODE, error=None)
    assert len(http.calls("POST", "/revoke")) == 1
    assert await google_row(db_session, user) is None


async def test_owner_email_is_the_fallback_allow_list(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    settings = google_settings(owner_email="OWNER@example.com")
    oauth = service(db_session, settings)
    start = await oauth.start(user.id)
    assert url_params(start)["login_hint"] == ["owner@example.com"]
    userinfo = {"sub": "google-sub-42", "email": "Owner@Example.COM", "email_verified": True}
    with use_google(google_http(userinfo=userinfo)) as http:
        integration = await oauth.complete(state=state_of(start), code=AUTH_CODE, error=None)
    assert integration.status == IntegrationStatus.CONNECTED
    assert http.calls("POST", "/revoke") == []

    start = await oauth.start(user.id)
    with use_google(allow_list_http(OTHER_USERINFO)), pytest.raises(OAuthCallbackError) as info:
        await oauth.complete(state=state_of(start), code=AUTH_CODE, error=None)
    assert info.value.code == "google_account_not_allowed"


async def test_verified_email_v2_field_accepted(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    settings = google_settings(google_allowed_account_emails="owner@example.com")
    oauth = service(db_session, settings)
    start = await oauth.start(user.id)
    userinfo = {"id": "1", "sub": "s", "email": "owner@example.com", "verified_email": True}
    with use_google(google_http(userinfo=userinfo)):
        integration = await oauth.complete(state=state_of(start), code=AUTH_CODE, error=None)
    assert integration.status == IntegrationStatus.CONNECTED


async def test_production_without_allow_list_refuses_to_start(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    settings = google_settings(environment="production")
    with pytest.raises(IntegrationNotConfiguredError) as info:
        await service(db_session, settings).start(user.id)
    assert info.value.details == {"missing": ["GOOGLE_ALLOWED_ACCOUNT_EMAILS"]}
    assert "GOOGLE_ALLOWED_ACCOUNT_EMAILS" in info.value.message
    assert await db_session.scalar(select(func.count()).select_from(OAuthState)) == 0

    for allowed in (
        google_settings(environment="production", owner_email="owner@example.com"),
        google_settings(environment="production", google_allowed_account_emails="a@x.io"),
    ):
        assert configuration_problems(allowed) == {}
        await service(db_session, allowed).start(user.id)


OTHER_ACCESS = "ya29.other-account-access"
SECOND_ACCESS = "ya29.second-access"
NEW_REFRESH = "1//replacement-refresh-token"


# --- reconnect: refresh tokens of different accounts never mix -----------------------------


async def test_reconnect_other_account_does_not_inherit_refresh_token(
    db_session: AsyncSession,
) -> None:
    user = await make_user(db_session)
    await connect_via_flow(db_session, user)  # google-sub-42 with REFRESH_TOKEN
    other = {"sub": "google-sub-99", "email": "second@example.com", "email_verified": True}
    http = google_http(
        token_response(access_token=OTHER_ACCESS, refresh_token=None), userinfo=other
    )
    http.add("POST", GOOGLE_REVOKE_URL, json={})
    await connect_via_flow(db_session, user, http)
    integration, creds = await GoogleCredentialStore(db_session, google_settings()).load(user.id)
    assert integration.external_account_id == "google-sub-99"
    assert creds.access_token == OTHER_ACCESS
    assert creds.refresh_token is None
    # The first account's refresh token is no longer stored: revoked at Google.
    (revoke_call,) = http.calls("POST", "/revoke")
    assert FakeHttp.form(revoke_call) == {"token": REFRESH_TOKEN}


async def test_reconnect_same_account_keeps_token_without_revoking(
    db_session: AsyncSession,
) -> None:
    user = await make_user(db_session)
    await connect_via_flow(db_session, user)
    http = google_http(token_response(access_token=SECOND_ACCESS, refresh_token=None))
    await connect_via_flow(db_session, user, http)
    _, creds = await GoogleCredentialStore(db_session, google_settings()).load(user.id)
    assert creds.refresh_token == REFRESH_TOKEN
    assert http.calls("POST", "/revoke") == []


@pytest.mark.parametrize("revoke_status", [200, 503])
async def test_replaced_refresh_token_is_revoked_best_effort(
    db_session: AsyncSession, revoke_status: int
) -> None:
    user = await make_user(db_session)
    await connect_via_flow(db_session, user)
    http = google_http(token_response(access_token=SECOND_ACCESS, refresh_token=NEW_REFRESH))
    http.add("POST", GOOGLE_REVOKE_URL, json={}, status=revoke_status)
    with capture_logs() as logs:
        integration, _ = await connect_via_flow(db_session, user, http)
    assert integration.status == IntegrationStatus.CONNECTED  # never blocked by the revoke
    (revoke_call,) = http.calls("POST", "/revoke")
    assert FakeHttp.form(revoke_call) == {"token": REFRESH_TOKEN}
    _, creds = await GoogleCredentialStore(db_session, google_settings()).load(user.id)
    assert creds.refresh_token == NEW_REFRESH
    assert_no_secrets(logs)
    assert NEW_REFRESH not in str(logs)
    failed = any(e["event"] == "google_replaced_token_revoke_failed" for e in logs)
    assert failed is (revoke_status != 200)


# --- disconnect: pending states and Google notifications -----------------------------------


@pytest.mark.parametrize("revoke", [False, True])
async def test_disconnect_invalidates_pending_oauth_states(
    db_session: AsyncSession, revoke: bool
) -> None:
    user = await make_user(db_session)
    other = await make_user(db_session)
    await connect_google(db_session, user)
    oauth = service(db_session)
    start = await oauth.start(user.id)
    await oauth.start(other.id)
    with use_google(FakeHttp().add("POST", GOOGLE_REVOKE_URL, json={})):
        await oauth.disconnect(user.id, revoke=revoke)
    with use_google(google_http()) as http, pytest.raises(OAuthStateError):
        await oauth.complete(state=state_of(start), code=AUTH_CODE, error=None)
    assert http.requests == []
    row = await google_row(db_session, user)
    assert row is not None and row.encrypted_credentials is None
    remaining = (await db_session.scalars(select(OAuthState))).all()
    assert [r.user_id for r in remaining] == [other.id]


async def _notify(session: AsyncSession, user: User, kind: NotificationType) -> None:
    session.add(
        Notification(
            user_id=user.id,
            channel=NotificationChannel.TELEGRAM,
            notification_type=kind,
            title=kind.value,
            message="m",
        )
    )
    await session.commit()


async def _notification_types(session: AsyncSession, user: User) -> set[NotificationType]:
    rows = await session.scalars(
        select(Notification.notification_type).where(Notification.user_id == user.id)
    )
    return set(rows.all())


GOOGLE_TYPES = {
    NotificationType.ASSIGNMENT,
    NotificationType.EMAIL,
    NotificationType.DEADLINE,
    NotificationType.CALENDAR_CHANGE,
}


@pytest.mark.parametrize("purge", [False, True])
async def test_purge_deletes_google_notifications(db_session: AsyncSession, purge: bool) -> None:
    alice = await make_user(db_session)
    bob = await make_user(db_session)
    await connect_google(db_session, alice)
    for user in (alice, bob):
        for kind in (*GOOGLE_TYPES, NotificationType.REMINDER, NotificationType.TASK):
            await _notify(db_session, user, kind)
    with use_google(FakeHttp().add("POST", GOOGLE_REVOKE_URL, json={})):
        await service(db_session).disconnect(alice.id, revoke=True, purge_data=purge)
    everything = GOOGLE_TYPES | {NotificationType.REMINDER, NotificationType.TASK}
    expected = {NotificationType.REMINDER, NotificationType.TASK} if purge else everything
    assert await _notification_types(db_session, alice) == expected
    assert await _notification_types(db_session, bob) == everything


# --- reconnect with another Google account drops the old account's data -------------------


async def _seed_old_account(session: AsyncSession, user: User, integration: Integration) -> None:
    await _seed_synced_data(session, user, integration)
    await _sync_state(session, integration)
    for kind in (NotificationType.EMAIL, NotificationType.REMINDER):
        await _notify(session, user, kind)


async def _sync_state_count(session: AsyncSession, user: User) -> int:
    value = await session.scalar(
        select(func.count())
        .select_from(IntegrationSyncState)
        .where(IntegrationSyncState.user_id == user.id)
    )
    return int(value or 0)


async def test_reconnect_with_other_account_purges_old_account_data(
    db_session: AsyncSession,
) -> None:
    user = await make_user(db_session)
    bystander = await make_user(db_session)
    integration, _ = await connect_via_flow(db_session, user)  # google-sub-42
    await _seed_old_account(db_session, user, integration)
    other_integration = await connect_google(db_session, bystander)
    await _seed_old_account(db_session, bystander, other_integration)

    other = {"sub": "google-sub-99", "email": "second@example.com", "email_verified": True}
    http = google_http(userinfo=other)
    http.add("POST", GOOGLE_REVOKE_URL, json={})
    with capture_logs() as logs:
        reconnected, _ = await connect_via_flow(db_session, user, http)

    assert reconnected.id == integration.id
    assert reconnected.external_account_id == "google-sub-99"
    assert reconnected.status == IntegrationStatus.CONNECTED
    assert await _counts(db_session, user) == (0, 0, 0, 1)  # manual event kept
    assert await _sync_state_count(db_session, user) == 0
    assert await _notification_types(db_session, user) == {NotificationType.REMINDER}
    assert any(e["event"] == "google_account_changed_data_purged" for e in logs)
    # Nobody else's data is touched.
    assert await _counts(db_session, bystander) == (1, 1, 1, 1)
    assert await _sync_state_count(db_session, bystander) == 1
    assert await _notification_types(db_session, bystander) == {
        NotificationType.EMAIL,
        NotificationType.REMINDER,
    }


async def test_reconnect_with_same_account_keeps_data(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    integration, _ = await connect_via_flow(db_session, user)
    await _seed_old_account(db_session, user, integration)
    http = google_http(token_response(access_token=SECOND_ACCESS, refresh_token=None))
    await connect_via_flow(db_session, user, http)
    assert await _counts(db_session, user) == (1, 1, 1, 1)
    assert await _sync_state_count(db_session, user) == 1
    assert await _notification_types(db_session, user) == {
        NotificationType.EMAIL,
        NotificationType.REMINDER,
    }


async def test_rejected_other_account_keeps_owner_data(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    integration, _ = await connect_via_flow(db_session, user)
    await _seed_old_account(db_session, user, integration)
    settings = google_settings(google_allowed_account_emails="owner@example.com")
    oauth = service(db_session, settings)
    start = await oauth.start(user.id)
    with use_google(allow_list_http(OTHER_USERINFO)), pytest.raises(OAuthCallbackError):
        await oauth.complete(state=state_of(start), code=AUTH_CODE, error=None)
    assert await _counts(db_session, user) == (1, 1, 1, 1)
    assert await _sync_state_count(db_session, user) == 1


async def test_disconnect_commits_status_before_dropping_sync_state(
    db_session: AsyncSession, session_factory: Any
) -> None:
    """A concurrent reader sees NOT_CONNECTED once the disconnect has run, and the sync-state
    rows are gone too (the status commit comes first, the row deletion after)."""
    user = await make_user(db_session)
    integration = await connect_google(db_session, user)
    await _sync_state(db_session, integration)
    await service(db_session).disconnect(user.id, revoke=False)
    async with session_factory() as other:
        row = await GoogleCredentialStore(other, google_settings()).get_integration(user.id)
        assert row is not None and row.status == IntegrationStatus.NOT_CONNECTED
        assert row.encrypted_credentials is None
        assert await _sync_state_count(other, user) == 0


# --- return URL validation -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "environment", "ok"),
    [
        (None, "production", True),
        ("https://admin.example.com/integrations?tab=google", "production", True),
        ("http://localhost:3000/cb", "development", True),
        ("http://127.0.0.1/cb", "test", True),
        ("http://localhost:3000/cb", "production", False),
        ("http://admin.example.com/cb", "development", False),
        ("https://user:pass@admin.example.com/cb", "development", False),
        ("https://user@admin.example.com/cb", "production", False),
        ("http://user@localhost/cb", "development", False),
        ("https:///no-host", "development", False),
        ("javascript:alert(1)", "development", False),
        ("//evil.example.com/cb", "development", False),
        ("/relative/path", "development", False),
        ("https://[::1/cb", "development", False),
    ],
)
def test_return_url_validation(url: str | None, environment: str, ok: bool) -> None:
    settings = google_settings(
        google_oauth_return_url=url, environment=environment, owner_email="owner@example.com"
    )
    assert settings.google_oauth_return_url_ok is ok
    problems = configuration_problems(settings)
    assert problems == ({} if ok else {"invalid": ["GOOGLE_OAUTH_RETURN_URL"]})


# --- secrets ---------------------------------------------------------------------------------


async def test_no_secrets_in_logs_or_errors(
    db_session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    user = await make_user(db_session)
    oauth = service(db_session)
    errors: list[str] = []
    with capture_logs() as logs, caplog.at_level(logging.DEBUG):
        start = await oauth.start(user.id)
        state = state_of(start)
        bad = google_http({"error": "invalid_grant"}, token_status=400)
        with use_google(bad), pytest.raises(OAuthCallbackError) as info:
            await oauth.complete(state=state, code=AUTH_CODE, error=None)
        errors.append(f"{info.value!r} {info.value.message} {info.value.details}")
        start = await oauth.start(user.id)
        with use_google(google_http()):
            integration = await oauth.complete(state=state_of(start), code=AUTH_CODE, error=None)
        http = FakeHttp().add("POST", GOOGLE_REVOKE_URL, json={}, status=500)
        with use_google(http):
            await oauth.disconnect(user.id, revoke=True)
    text = f"{logs} {caplog.text} {errors} {integration.settings}"
    assert any(entry["event"] == "google_oauth_connected" for entry in logs)
    assert_no_secrets(text)
    assert state not in text
    assert state_of(start) not in text


# --- edge cases ------------------------------------------------------------------------------


@pytest.mark.parametrize("access_token", [None, "", 123])
async def test_token_response_without_access_token_fails(
    db_session: AsyncSession, access_token: Any
) -> None:
    user = await make_user(db_session)
    oauth = service(db_session)
    start = await oauth.start(user.id)
    body = token_response()
    if access_token is None:
        del body["access_token"]
    else:
        body["access_token"] = access_token
    with use_google(google_http(body)) as http, pytest.raises(OAuthCallbackError) as info:
        await oauth.complete(state=state_of(start), code=AUTH_CODE, error=None)
    assert info.value.code == "oauth_failed"
    assert http.calls("GET", "/userinfo") == []
    assert await google_row(db_session, user) is None
    assert_no_secrets(info.value, info.value.message)


async def test_userinfo_network_error_still_connects_without_label(
    db_session: AsyncSession,
) -> None:
    user = await make_user(db_session)

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    http = FakeHttp()
    http.add("POST", GOOGLE_TOKEN_URL, json=token_response())
    http.add("GET", GOOGLE_USERINFO_URL, handler=refused)
    integration, _ = await connect_via_flow(db_session, user, http)
    assert integration.status == IntegrationStatus.CONNECTED
    assert integration.account_label is None and integration.external_account_id is None


async def test_userinfo_network_error_is_rejected_with_allow_list(
    db_session: AsyncSession,
) -> None:
    user = await make_user(db_session)
    settings = google_settings(google_allowed_account_emails="owner@example.com")
    oauth = service(db_session, settings)
    start = await oauth.start(user.id)

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    http = FakeHttp()
    http.add("POST", GOOGLE_TOKEN_URL, json=token_response())
    http.add("GET", GOOGLE_USERINFO_URL, handler=refused)
    http.add("POST", GOOGLE_REVOKE_URL, json={})
    with use_google(http), pytest.raises(OAuthCallbackError) as info:
        await oauth.complete(state=state_of(start), code=AUTH_CODE, error=None)
    assert info.value.code == "google_account_not_allowed"
    assert len(http.calls("POST", "/revoke")) == 1
    row = await google_row(db_session, user)
    assert row is None or row.encrypted_credentials is None


async def test_revoke_with_undecryptable_credentials_still_clears(
    db_session: AsyncSession,
) -> None:
    user = await make_user(db_session)
    integration = await connect_google(db_session, user)
    integration.encrypted_credentials = "not-a-fernet-token"
    await db_session.commit()
    with use_google(FakeHttp()) as http:
        result = await service(db_session).disconnect(user.id, revoke=True)
    assert http.requests == []  # nothing to revoke with
    assert (result.revoked, result.revoke_error) == (False, "credential_decryption_failed")
    row = await google_row(db_session, user)
    assert row is not None
    assert row.encrypted_credentials is None
    assert row.status == IntegrationStatus.NOT_CONNECTED


async def test_revoke_with_credentials_from_another_key_still_clears(
    db_session: AsyncSession,
) -> None:
    user = await make_user(db_session)
    await connect_google(
        db_session, user, google_settings(google_token_encryption_key=TEST_FERNET_KEY_2)
    )
    with use_google(FakeHttp()) as http:
        result = await service(db_session).disconnect(user.id, revoke=True)
    assert http.requests == []
    assert result.revoke_error == "credential_decryption_failed"
    row = await google_row(db_session, user)
    assert row is not None and row.encrypted_credentials is None


async def test_revoke_connect_error_reported_and_cleared(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await connect_google(db_session, user)

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    http = FakeHttp().add("POST", GOOGLE_REVOKE_URL, handler=refused)
    with use_google(http):
        result = await service(db_session).disconnect(user.id, revoke=True)
    assert (result.revoked, result.revoke_error) == (False, "external_service_error")
    row = await google_row(db_session, user)
    assert row is not None and row.encrypted_credentials is None
    assert row.status == IntegrationStatus.NOT_CONNECTED

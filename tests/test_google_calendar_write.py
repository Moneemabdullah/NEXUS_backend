"""Phase 6 Google Calendar writes: the calendar_write capability, JSON write requests and
their error mapping, CalendarWriteService (idempotent create, If-Match patch/delete,
recurring insert), sync of etag/organizer/nexus_key, freeBusy, and the approval-gated agent
tools with their previews.

Every Google request goes through ``FakeHttp``; nothing reaches the network.
"""

import json
import re
import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from app.agent.approvals import ApprovalService, create_approval
from app.agent.policy import Decision, PermissionPolicy
from app.agent.tools import calendar_write as tools
from app.agent.tools.base import PermissionLevel, ToolContext, ToolError
from app.agent.tools.registry import ToolRegistry
from app.core.config import Settings
from app.integrations.errors import (
    ExternalConflictError,
    ExternalGoneError,
    ExternalServiceError,
    ExternalTimeoutError,
    InsufficientScopeError,
    PreconditionFailedError,
)
from app.integrations.google.calendar import CALENDAR_API, FREE_BUSY_URL, CalendarService
from app.integrations.google.calendar_write import (
    PRIMARY_CALENDAR_KEY,
    CalendarWriteService,
    EventPatch,
    EventSpec,
    EventTimes,
    event_id_for,
    nexus_key_for,
)
from app.integrations.google.credentials import GoogleCredentials, GoogleCredentialStore
from app.integrations.google.http import GOOGLE_TOKEN_URL, GoogleApiClient
from app.integrations.google.oauth import GoogleOAuthService
from app.integrations.google.scopes import (
    ALL_SERVICES,
    ALLOWED_SCOPES,
    CAPABILITY_SCOPES,
    GoogleService,
    granted_capabilities,
    has_capability,
    scopes_for,
)
from app.models import (
    ApprovalStatus,
    AutonomyLevel,
    CalendarEvent,
    DataSource,
    Integration,
    ScheduleItem,
    ScheduleItemKind,
    User,
)
from tests.fakes import FIXED_NOW, fixed_now, make_user
from tests.google_fakes import (
    ACCESS_TOKEN,
    REFRESH_TOKEN,
    FakeHttp,
    assert_no_secrets,
    google_settings,
    token_response,
    use_google,
)

PRIMARY = "owner@example.com"
EVENTS_OWNED = "https://www.googleapis.com/auth/calendar.events.owned"
DHAKA = ZoneInfo("Asia/Dhaka")
PRIMARY_URL = CALENDAR_API + "/calendars/primary"
EVENTS = f"{CALENDAR_API}/calendars/{PRIMARY}/events"
PRIVATE_TITLE = "Dentist PRIVATE-TITLE-XYZ"
PRIVATE_DESCRIPTION = "private notes PRIVATE-DESC-XYZ"


def event_url(event_id: str) -> str:
    return f"{EVENTS}/{event_id}"


def g_event(
    event_id: str,
    *,
    summary: str = "Dentist",
    start: str = "2026-12-24T10:00:00+06:00",
    end: str = "2026-12-24T11:00:00+06:00",
    etag: str = '"3000000000000000"',
    key: str | None = None,
    status: str = "confirmed",
    organizer_self: bool | None = True,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "id": event_id,
        "etag": etag,
        "status": status,
        "summary": summary,
        "start": {"dateTime": start, "timeZone": "Asia/Dhaka"},
        "end": {"dateTime": end, "timeZone": "Asia/Dhaka"},
        "updated": "2026-12-22T06:00:00.000Z",
        "htmlLink": f"https://calendar.google.com/event?eid={event_id}",
    }
    if organizer_self is not None:
        event["organizer"] = (
            {"email": PRIMARY, "self": True} if organizer_self else {"email": "someone@example.com"}
        )
    if key is not None:
        event["extendedProperties"] = {"private": {"nexus_key": key}}
    return event


def echo(status: int = 200, **overrides: Any) -> Any:
    """Responds with the posted body as a Google event (id, etag, organizer added)."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        event = {
            "etag": '"1000000000000000"',
            "status": "confirmed",
            "organizer": {"email": PRIMARY, "self": True},
            "htmlLink": "https://calendar.google.com/event?eid=x",
            "updated": "2026-12-22T06:30:00.000Z",
            **body,
            **overrides,
        }
        return httpx.Response(status, json=event)

    return handler


def google_error(status: int, reason: str) -> dict[str, Any]:
    return {"error": {"code": status, "errors": [{"reason": reason}], "message": "nope"}}


@pytest.fixture
def settings() -> Settings:
    return google_settings()


@pytest.fixture
async def user(db_session: AsyncSession) -> User:
    return await make_user(db_session)


async def connect(
    session: AsyncSession,
    user: User,
    settings: Settings,
    *,
    write: bool = True,
    services: tuple[GoogleService, ...] = ALL_SERVICES,
    primary_cached: bool = True,
) -> Integration:
    store = GoogleCredentialStore(session, settings)
    integration = await store.save(
        user.id,
        GoogleCredentials(
            access_token=ACCESS_TOKEN,
            refresh_token=REFRESH_TOKEN,
            expires_at=FIXED_NOW + timedelta(hours=1),
            scopes=scopes_for(list(services), ["calendar_write"] if write else []),
        ),
        account_label=PRIMARY,
        external_account_id="google-sub-123",
    )
    if primary_cached:
        integration.settings = {**(integration.settings or {}), PRIMARY_CALENDAR_KEY: PRIMARY}
    await session.commit()
    return integration


def ctx_for(
    session: AsyncSession,
    user: User,
    settings: Settings,
    *,
    approval_id: uuid.UUID | None = None,
) -> ToolContext:
    return ToolContext(
        session=session,
        user_id=user.id,
        settings=settings,
        timezone="Asia/Dhaka",
        now=fixed_now,
        approval_id=approval_id,
    )


def times(day: int = 24, start: int = 10, end: int = 11) -> EventTimes:
    return EventTimes(
        timezone="Asia/Dhaka",
        start=datetime(2026, 12, day, start, tzinfo=DHAKA),
        end=datetime(2026, 12, day, end, tzinfo=DHAKA),
    )


async def stored_event(
    session: AsyncSession,
    user: User,
    integration: Integration,
    event_id: str = "abc123",
    *,
    organizer_self: bool | None = True,
    etag: str | None = '"3000000000000000"',
    start: datetime = datetime(2026, 12, 24, 4, 0, tzinfo=UTC),
    minutes: int = 60,
    title: str = "Dentist",
    all_day: bool = False,
) -> CalendarEvent:
    row = CalendarEvent(
        user_id=user.id,
        integration_id=integration.id,
        source=DataSource.GOOGLE_CALENDAR,
        external_id=f"{PRIMARY}/{event_id}",
        calendar_id=PRIMARY,
        title=title,
        starts_at=start,
        ends_at=start + timedelta(minutes=minutes),
        is_all_day=all_day,
        timezone="Asia/Dhaka",
        status="confirmed",
        etag=etag,
        organizer_self=organizer_self,
    )
    session.add(row)
    await session.commit()
    return row


async def writer_for(
    session: AsyncSession, user: User, settings: Settings
) -> tuple[GoogleApiClient, CalendarWriteService]:
    client = GoogleApiClient(session, settings, user.id, now=fixed_now)
    return client, CalendarWriteService(session, settings, user.id, client, now=fixed_now)


# --- scopes ----------------------------------------------------------------------------------


def test_calendar_write_capability_scopes() -> None:
    assert CAPABILITY_SCOPES == {"calendar_write": (EVENTS_OWNED,)}
    assert EVENTS_OWNED in ALLOWED_SCOPES
    assert EVENTS_OWNED not in scopes_for(list(ALL_SERVICES))
    with_write = scopes_for(["calendar"], ["calendar_write"])
    assert with_write[-1] == EVENTS_OWNED
    assert "https://www.googleapis.com/auth/calendar.readonly" in with_write
    assert has_capability(with_write, "calendar_write")
    assert granted_capabilities(with_write) == ["calendar_write"]
    assert not has_capability(scopes_for(list(ALL_SERVICES)), "calendar_write")
    # Still nothing that sends mail, changes Classroom or reaches Drive.
    assert not any(
        re.search(r"gmail\.(send|modify|compose)|drive|classroom\.[a-z.]*(?<!readonly)$", s)
        for s in ALLOWED_SCOPES
    )


async def test_oauth_start_merges_granted_services_and_capabilities(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    await connect(db_session, user, settings, write=True, services=("calendar", "gmail"))
    started = await GoogleOAuthService(db_session, settings, now=fixed_now).start(
        user.id, ["classroom"]
    )
    # Re-consent for Classroom keeps Calendar, Gmail and the write capability.
    assert started.scopes == scopes_for(list(ALL_SERVICES), ["calendar_write"])


async def test_oauth_start_requests_capability_only_when_asked(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    service = GoogleOAuthService(db_session, settings, now=fixed_now)
    plain = await service.start(user.id, ["calendar"])
    assert EVENTS_OWNED not in plain.scopes
    write = await service.start(user.id, ["calendar"], capabilities=["calendar_write"])
    assert write.scopes == scopes_for(["calendar"], ["calendar_write"])


# --- http write methods ----------------------------------------------------------------------


async def test_write_requests_send_json_and_headers_without_leaking(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    await connect(db_session, user, settings)
    http = FakeHttp()
    http.add("POST", EVENTS, handler=echo())
    http.add("PATCH", event_url("e1"), handler=echo())
    http.add("DELETE", event_url("e1"), handler=lambda r: httpx.Response(204))
    with use_google(http), capture_logs() as logs:
        async with GoogleApiClient(db_session, settings, user.id, now=fixed_now) as client:
            created = await client.post_json(
                EVENTS, {"summary": PRIVATE_TITLE}, {"sendUpdates": "none"}
            )
            await client.patch_json(
                event_url("e1"),
                {"summary": "x"},
                headers={"If-Match": '"etag-1"', "Authorization": "Bearer forged"},
            )
            deleted = await client.delete(event_url("e1"), headers={"If-Match": '"etag-2"'})
    assert created["summary"] == PRIVATE_TITLE
    assert deleted == {}
    post, patch, delete = http.requests
    assert post.headers["content-type"] == "application/json"
    assert FakeHttp.json_body(post) == {"summary": PRIVATE_TITLE}
    assert FakeHttp.params(post) == {"sendUpdates": "none"}
    assert patch.headers["if-match"] == '"etag-1"'
    # A caller can never replace the Authorization header.
    assert patch.headers["authorization"] == f"Bearer {ACCESS_TOKEN}"
    assert delete.headers["if-match"] == '"etag-2"'
    assert PRIVATE_TITLE not in str(logs)
    assert_no_secrets(logs)


@pytest.mark.parametrize(
    ("method", "status", "reason", "error", "code"),
    [
        ("POST", 409, "duplicate", ExternalConflictError, "duplicate_event"),
        ("POST", 409, "conflict", ExternalConflictError, "external_conflict"),
        ("PATCH", 412, "conditionNotMet", PreconditionFailedError, "event_changed"),
        ("DELETE", 412, "conditionNotMet", PreconditionFailedError, "event_changed"),
        ("DELETE", 410, "deleted", ExternalGoneError, "external_gone"),
        ("PATCH", 403, "insufficientPermissions", InsufficientScopeError, "insufficient_scope"),
        ("POST", 500, "backendError", ExternalServiceError, "external_service_error"),
    ],
)
async def test_write_error_mapping_never_retries(
    db_session: AsyncSession,
    user: User,
    settings: Settings,
    method: str,
    status: int,
    reason: str,
    error: type[Exception],
    code: str,
) -> None:
    await connect(db_session, user, settings)
    http = FakeHttp().add(method, EVENTS, status=status, json=google_error(status, reason))
    with use_google(http):
        async with GoogleApiClient(db_session, settings, user.id, now=fixed_now) as client:
            with pytest.raises(error) as raised:
                if method == "POST":
                    await client.post_json(EVENTS, {"summary": "x"})
                elif method == "PATCH":
                    await client.patch_json(EVENTS, {"summary": "x"})
                else:
                    await client.delete(EVENTS)
    assert getattr(raised.value, "code", None) == code
    assert len(http.requests) == 1  # never retried


async def test_get_410_still_means_sync_token_expired(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    await connect(db_session, user, settings)
    http = FakeHttp().add("GET", EVENTS, status=410, json=google_error(410, "fullSyncRequired"))
    with use_google(http):
        async with GoogleApiClient(db_session, settings, user.id, now=fixed_now) as client:
            with pytest.raises(ExternalServiceError) as raised:
                await client.get_json(EVENTS)
    assert raised.value.code == "sync_token_expired"


async def test_write_resent_once_after_401_refresh(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    await connect(db_session, user, settings)
    http = FakeHttp()
    http.add("POST", EVENTS, status=401, json=google_error(401, "authError"))
    http.add("POST", EVENTS, handler=echo())
    fresh = token_response(access_token="ya29.fresh-token-1234")  # noqa: S106 (fake)
    http.add("POST", GOOGLE_TOKEN_URL, json=fresh)
    with use_google(http):
        async with GoogleApiClient(db_session, settings, user.id, now=fixed_now) as client:
            await client.post_json(EVENTS, {"summary": "x"})
    posts = http.calls("POST", "/events")
    assert len(posts) == 2
    assert FakeHttp.json_body(posts[1]) == {"summary": "x"}
    assert posts[1].headers["authorization"] == "Bearer ya29.fresh-token-1234"


# --- sync: etag, organizer_self, nexus_key; freeBusy ------------------------------------------


async def test_upsert_event_stores_write_metadata(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    integration = await connect(db_session, user, settings)
    service = CalendarService(db_session, settings, user.id, now=fixed_now)
    ours = await service.upsert_event(integration, PRIMARY, g_event("a1", key="nxkey1"))
    theirs = await service.upsert_event(
        integration, PRIMARY, g_event("a2", organizer_self=False, etag='"9"')
    )
    unknown = await service.upsert_event(integration, PRIMARY, g_event("a3", organizer_self=None))
    await db_session.commit()
    assert ours is not None and theirs is not None and unknown is not None
    assert (ours.etag, ours.organizer_self, ours.nexus_key) == (
        '"3000000000000000"',
        True,
        "nxkey1",
    )
    assert (theirs.etag, theirs.organizer_self, theirs.nexus_key) == ('"9"', False, None)
    assert unknown.organizer_self is None
    # Updating keeps one row; cancellation marks it.
    again = await service.upsert_event(
        integration, PRIMARY, g_event("a1", key="nxkey1", status="cancelled", etag='"4"')
    )
    assert again is ours and ours.status == "cancelled" and ours.etag == '"4"'
    hostile = g_event("a4")
    hostile["extendedProperties"] = {"private": {"nexus_key": "x" * 200}}
    hostile["etag"] = "e" * 100
    row = await service.upsert_event(integration, PRIMARY, hostile)
    assert row is not None and row.nexus_key is None and row.etag is None


async def test_sync_page_stores_etag_and_organizer(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    await connect(db_session, user, settings)
    http = FakeHttp()
    http.add(
        "GET",
        CALENDAR_API + "/users/me/calendarList",
        json={"items": [{"id": PRIMARY, "primary": True, "timeZone": "Asia/Dhaka"}]},
    )
    http.add(
        "GET",
        EVENTS,
        json={
            "items": [g_event("s1", key="nxk"), g_event("s2", organizer_self=False)],
            "nextSyncToken": "t",
        },
    )
    with use_google(http):
        async with GoogleApiClient(db_session, settings, user.id, now=fixed_now) as client:
            results = await CalendarService(db_session, settings, user.id, now=fixed_now).sync(
                client, deadline=float("inf")
            )
    assert [r.outcome for r in results] == ["succeeded"]
    rows = {r.external_id: r for r in (await db_session.scalars(select(CalendarEvent))).all()}
    assert rows[f"{PRIMARY}/s1"].nexus_key == "nxk"
    assert rows[f"{PRIMARY}/s1"].organizer_self is True
    assert rows[f"{PRIMARY}/s2"].organizer_self is False
    assert rows[f"{PRIMARY}/s2"].etag == '"3000000000000000"'


async def test_free_busy(db_session: AsyncSession, user: User, settings: Settings) -> None:
    await connect(db_session, user, settings)
    http = FakeHttp().add(
        "POST",
        FREE_BUSY_URL,
        json={
            "calendars": {
                "primary": {
                    "busy": [
                        {"start": "2027-04-01T05:00:00Z", "end": "2027-04-01T06:00:00Z"},
                        {"start": "2027-04-01T03:00:00Z", "end": "2027-04-01T04:00:00Z"},
                        {"start": "bad", "end": "2027-04-01T04:00:00Z"},
                    ]
                }
            }
        },
    )
    service = CalendarService(db_session, settings, user.id, now=fixed_now)
    start = datetime(2027, 4, 1, tzinfo=UTC)
    with use_google(http):
        async with GoogleApiClient(db_session, settings, user.id, now=fixed_now) as client:
            busy = await service.free_busy(client, start, start + timedelta(days=1))
    assert busy == [
        (datetime(2027, 4, 1, 3, tzinfo=UTC), datetime(2027, 4, 1, 4, tzinfo=UTC)),
        (datetime(2027, 4, 1, 5, tzinfo=UTC), datetime(2027, 4, 1, 6, tzinfo=UTC)),
    ]
    sent = FakeHttp.json_body(http.requests[0])
    assert sent == {
        "timeMin": "2027-04-01T00:00:00Z",
        "timeMax": "2027-04-02T00:00:00Z",
        "items": [{"id": "primary"}],
    }
    http2 = FakeHttp().add(
        "POST", FREE_BUSY_URL, json={"calendars": {"primary": {"errors": [{"reason": "x"}]}}}
    )
    with use_google(http2):
        async with GoogleApiClient(db_session, settings, user.id, now=fixed_now) as client:
            with pytest.raises(ExternalServiceError):
                await service.free_busy(client, start, start + timedelta(days=1))


# --- CalendarWriteService --------------------------------------------------------------------


def test_deterministic_ids() -> None:
    first = event_id_for("approval:1")
    assert first == event_id_for("approval:1") != event_id_for("approval:2")
    assert re.fullmatch(r"[0-9a-v]{52}", first)
    assert event_id_for("approval:1", attempt=1) != first
    assert re.fullmatch(r"nx[0-9a-f]{30}", nexus_key_for("approval:1"))


def test_spec_validation() -> None:
    with pytest.raises(ValueError):
        EventSpec(title="x", times=times(), reminder_minutes=(1, 2, 3, 4, 5, 6))
    with pytest.raises(ValueError):
        EventSpec(title="x", times=times(), reminder_minutes=(40321,))
    with pytest.raises(ValueError):
        EventTimes(
            timezone="Asia/Dhaka", start=datetime(2026, 12, 24, 10), end=datetime(2026, 12, 24, 11)
        )
    with pytest.raises(ValueError):
        times(start=11, end=10)
    with pytest.raises(ValueError):
        EventTimes(timezone="Nowhere/Zone", start_date=date(2026, 1, 1), end_date=date(2026, 1, 2))
    EventSpec(title="x", times=times(), reminder_minutes=(0, 40320))


async def test_create_builds_safe_body_and_stores_row(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    await connect(db_session, user, settings, primary_cached=False)
    http = FakeHttp()
    http.add("GET", PRIMARY_URL, json={"id": PRIMARY, "timeZone": "Asia/Dhaka"})
    http.add("POST", EVENTS, handler=echo())
    spec = EventSpec(
        title=PRIVATE_TITLE,
        times=times(),
        location="Room 4",
        description=PRIVATE_DESCRIPTION,
        reminder_minutes=(30, 10, 30),
    )
    with use_google(http), capture_logs() as logs:
        client, writer = await writer_for(db_session, user, settings)
        async with client:
            result = await writer.create(spec, seed="approval:A")
            second = await writer.create(spec, seed="approval:B")
    assert result.outcome == "created" and second.outcome == "created"
    assert len(http.calls("GET", "/calendars/primary")) == 1  # cached afterwards
    body = FakeHttp.json_body(http.calls("POST", "/events")[0])
    assert body == {
        "id": event_id_for("approval:A"),
        "summary": PRIVATE_TITLE,
        "start": {"dateTime": "2026-12-24T10:00:00+06:00", "timeZone": "Asia/Dhaka"},
        "end": {"dateTime": "2026-12-24T11:00:00+06:00", "timeZone": "Asia/Dhaka"},
        "location": "Room 4",
        "description": PRIVATE_DESCRIPTION,
        "reminders": {
            "useDefault": False,
            "overrides": [{"method": "popup", "minutes": 10}, {"method": "popup", "minutes": 30}],
        },
        "extendedProperties": {"private": {"nexus_key": nexus_key_for("approval:A")}},
    }
    assert not {"attendees", "conferenceData", "recurrence"} & set(body)
    assert FakeHttp.params(http.calls("POST", "/events")[0]) == {"sendUpdates": "none"}
    row = result.row
    assert row is not None
    assert row.external_id == f"{PRIMARY}/{event_id_for('approval:A')}"
    assert row.nexus_key == nexus_key_for("approval:A")
    assert row.organizer_self is True
    assert row.starts_at.astimezone(UTC) == datetime(2026, 12, 24, 4, tzinfo=UTC)
    integration = await GoogleCredentialStore(db_session, settings).get_integration(user.id)
    assert integration is not None
    assert integration.settings[PRIMARY_CALENDAR_KEY] == PRIMARY
    for text in (PRIVATE_TITLE, PRIVATE_DESCRIPTION):
        assert text not in str(logs)
    assert_no_secrets(logs)


async def test_create_all_day_body(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    await connect(db_session, user, settings)
    http = FakeHttp().add("POST", EVENTS, handler=echo())
    spec = EventSpec(
        title="Trip",
        times=EventTimes(
            timezone="Asia/Dhaka", start_date=date(2026, 12, 24), end_date=date(2026, 12, 27)
        ),
    )
    with use_google(http):
        client, writer = await writer_for(db_session, user, settings)
        async with client:
            result = await writer.create(spec, seed="s")
    body = FakeHttp.json_body(http.requests[0])
    assert body["start"] == {"date": "2026-12-24"} and body["end"] == {"date": "2026-12-27"}
    assert "reminders" not in body  # calendar defaults
    assert result.row is not None and result.row.is_all_day


async def test_create_duplicate_live_event_is_already_existed(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    await connect(db_session, user, settings)
    eid, key = event_id_for("seed"), nexus_key_for("seed")
    http = FakeHttp()
    http.add("POST", EVENTS, status=409, json=google_error(409, "duplicate"))
    http.add("GET", event_url(eid), json=g_event(eid, key=key))
    with use_google(http):
        client, writer = await writer_for(db_session, user, settings)
        async with client:
            result = await writer.create(EventSpec(title="Dentist", times=times()), seed="seed")
    assert result.outcome == "already_existed"
    assert result.row is not None and result.row.nexus_key == key
    assert len(http.calls("POST", "/events")) == 1


async def test_create_duplicate_cancelled_event_is_reconfirmed(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    await connect(db_session, user, settings)
    eid, key = event_id_for("seed"), nexus_key_for("seed")
    http = FakeHttp()
    http.add("POST", EVENTS, status=409, json=google_error(409, "duplicate"))
    http.add("GET", event_url(eid), json=g_event(eid, key=key, status="cancelled", etag='"7"'))
    http.add("PATCH", event_url(eid), handler=echo(id=eid))
    with use_google(http):
        client, writer = await writer_for(db_session, user, settings)
        async with client:
            result = await writer.create(EventSpec(title="Dentist", times=times()), seed="seed")
    assert result.outcome == "reconfirmed"
    patch = http.calls("PATCH", "/events/")[0]
    assert patch.headers["if-match"] == '"7"'
    body = FakeHttp.json_body(patch)
    assert body["status"] == "confirmed" and "id" not in body
    assert FakeHttp.params(patch) == {"sendUpdates": "none"}
    assert result.row is not None and result.row.status == "confirmed"


async def test_create_duplicate_unreadable_id_uses_key_then_fresh_id(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    await connect(db_session, user, settings)
    eid, key = event_id_for("seed"), nexus_key_for("seed")
    fresh = event_id_for("seed", attempt=1)
    http = FakeHttp()
    http.add("POST", EVENTS, status=409, json=google_error(409, "duplicate"))
    http.add("POST", EVENTS, handler=echo())
    http.add("GET", event_url(eid), status=404, json=google_error(404, "notFound"))
    http.add("GET", EVENTS, json={"items": []})
    with use_google(http):
        client, writer = await writer_for(db_session, user, settings)
        async with client:
            result = await writer.create(EventSpec(title="Dentist", times=times()), seed="seed")
    assert result.outcome == "created" and result.event_id == fresh
    lookup = next(r for r in http.calls("GET", "/events") if r.url.path.endswith("/events"))
    assert FakeHttp.params(lookup)["privateExtendedProperty"] == f"nexus_key={key}"
    assert FakeHttp.json_body(http.calls("POST", "/events")[1])["id"] == fresh


async def test_create_ambiguous_timeout_confirms_with_one_get(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    await connect(db_session, user, settings)
    eid, key = event_id_for("seed"), nexus_key_for("seed")

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    http = FakeHttp()
    http.add("POST", EVENTS, handler=timeout)
    http.add("GET", event_url(eid), json=g_event(eid, key=key))
    with use_google(http):
        client, writer = await writer_for(db_session, user, settings)
        async with client:
            result = await writer.create(EventSpec(title="Dentist", times=times()), seed="seed")
    assert result.outcome == "created" and result.row is not None
    assert len(http.calls("POST", "/events")) == 1 and len(http.calls("GET", eid)) == 1

    missing = FakeHttp()
    missing.add("POST", EVENTS, handler=timeout)
    missing.add("GET", event_url(eid), status=404, json=google_error(404, "notFound"))
    with use_google(missing):
        client, writer = await writer_for(db_session, user, settings)
        async with client:
            with pytest.raises(ExternalTimeoutError):
                await writer.create(EventSpec(title="Dentist", times=times()), seed="seed")
    assert len(missing.calls("POST", "/events")) == 1  # never re-sent


async def test_write_requires_capability_before_any_request(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    await connect(db_session, user, settings, write=False)
    http = FakeHttp()
    with use_google(http):
        client, writer = await writer_for(db_session, user, settings)
        async with client:
            with pytest.raises(InsufficientScopeError) as raised:
                await writer.create(EventSpec(title="x", times=times()), seed="s")
    assert raised.value.details == {"capability": "calendar_write"}
    assert http.requests == []


async def test_patch_and_delete_use_if_match(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    integration = await connect(db_session, user, settings)
    row = await stored_event(db_session, user, integration)
    http = FakeHttp()
    http.add("PATCH", event_url("abc123"), handler=echo(id="abc123", etag='"5"'))
    http.add("DELETE", event_url("abc123"), handler=lambda r: httpx.Response(204))
    with use_google(http):
        client, writer = await writer_for(db_session, user, settings)
        async with client:
            patched = await writer.patch(row, EventPatch(times=times(25, 9, 10)), etag='"3"')
            deleted = await writer.delete(row, etag='"5"')
    patch, delete = http.requests
    assert patch.headers["if-match"] == '"3"' and delete.headers["if-match"] == '"5"'
    assert FakeHttp.json_body(patch) == {
        "start": {"dateTime": "2026-12-25T09:00:00+06:00", "timeZone": "Asia/Dhaka"},
        "end": {"dateTime": "2026-12-25T10:00:00+06:00", "timeZone": "Asia/Dhaka"},
    }
    assert FakeHttp.params(delete) == {"sendUpdates": "none"}
    assert patched.outcome == "updated" and deleted.outcome == "deleted"
    assert row.status == "cancelled"


async def test_patch_412_and_delete_410(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    integration = await connect(db_session, user, settings)
    row = await stored_event(db_session, user, integration)
    http = FakeHttp()
    http.add("PATCH", event_url("abc123"), status=412, json=google_error(412, "conditionNotMet"))
    http.add("DELETE", event_url("abc123"), status=410, json=google_error(410, "deleted"))
    with use_google(http):
        client, writer = await writer_for(db_session, user, settings)
        async with client:
            with pytest.raises(PreconditionFailedError):
                await writer.patch(row, EventPatch(title="New"), etag='"3"')
            assert row.status == "confirmed"
            gone = await writer.delete(row, etag='"3"')
    assert gone.outcome == "already_deleted" and row.status == "cancelled"


async def test_insert_recurring(db_session: AsyncSession, user: User, settings: Settings) -> None:
    await connect(db_session, user, settings)
    http = FakeHttp().add("POST", EVENTS, handler=echo())
    spec = EventSpec(title="CSE 101", times=times(), reminder_minutes=(15,))
    with use_google(http):
        client, writer = await writer_for(db_session, user, settings)
        async with client:
            with pytest.raises(ValueError):
                await writer.insert_recurring(spec, "FREQ=WEEKLY;X-EVIL=a b", seed="r")
            result = await writer.insert_recurring(
                spec, "RRULE:FREQ=WEEKLY;BYDAY=TH;UNTIL=20270430T235959Z", seed="r"
            )
    body = FakeHttp.json_body(http.requests[0])
    assert body["recurrence"] == ["RRULE:FREQ=WEEKLY;BYDAY=TH;UNTIL=20270430T235959Z"]
    assert body["start"]["timeZone"] == "Asia/Dhaka"
    assert result.row is None  # instances arrive with the next sync
    assert (await db_session.scalars(select(CalendarEvent))).all() == []


# --- tools -----------------------------------------------------------------------------------


def test_tool_specs() -> None:
    specs = {spec.name: spec for spec in tools.TOOLS}
    assert set(specs) == {"create_calendar_event", "update_calendar_event", "delete_calendar_event"}
    for name in ("create_calendar_event", "update_calendar_event"):
        assert specs[name].permission is PermissionLevel.WRITE
        assert specs[name].requires_approval is True
    assert specs["delete_calendar_event"].permission is PermissionLevel.SENSITIVE
    policy = PermissionPolicy()
    for spec in specs.values():
        assert spec.access == "write"
        assert spec.approval_preview is not None
        assert spec.persist_output is False
        props = spec.args_model.model_json_schema()["properties"]
        assert not {"attendees", "conference", "conferenceData", "recurrence", "user_id"} & set(
            props
        )
        assert policy.evaluate(spec, AutonomyLevel.AUTONOMOUS).decision is Decision.REQUIRE_APPROVAL
    summary = tools.write_output_summary(
        {
            "status": "created",
            "event_id": "x",
            "title": PRIVATE_TITLE,
            "when": "w",
            "start_local": "s",
        }
    )
    assert summary == {"outcome": "created", "event_id": "x", "start_local": "s"}


@pytest.mark.parametrize(
    "args",
    [
        {"title": "x", "date": "2026-12-24", "start_time": "10:00"},  # no duration
        {"title": "x", "date": "2026-12-24", "start_time": "10:00", "end_time": "09:00"},
        {
            "title": "x",
            "date": "2026-12-24",
            "start_time": "10:00",
            "end_time": "11:00",
            "duration_minutes": 30,
        },
        {"title": "x", "date": "2026-12-24", "all_day": True, "start_time": "10:00"},
        {
            "title": "x",
            "date": "2026-12-24",
            "start_time": "10:00",
            "duration_minutes": 60,
            "reminder_minutes": [1, 2, 3, 4, 5, 6],
        },
        {
            "title": "x",
            "date": "2026-12-24",
            "start_time": "10:00",
            "duration_minutes": 60,
            "reminder_minutes": [40321],
        },
        {
            "title": "x",
            "date": "2026-12-24",
            "start_time": "10:00",
            "duration_minutes": 60,
            "attendees": ["a@b.c"],
        },
        {
            "title": "x",
            "date": "2026-12-24",
            "start_time": "10:00",
            "duration_minutes": 60,
            "timezone": "Mars/Base",
        },
        {"title": "   ", "date": "2026-12-24", "all_day": True},
    ],
)
def test_create_args_validation(args: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        tools.CreateCalendarEventArgs.model_validate(args)


def test_update_args_need_a_change() -> None:
    with pytest.raises(ValidationError):
        tools.UpdateCalendarEventArgs.model_validate({"event_id": str(uuid.uuid4())})


async def test_create_preview_local_times_and_conflicts(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    integration = await connect(db_session, user, settings)
    # 10:30-11:30 Dhaka overlaps; 11:00-12:00 only touches 10:00-11:00.
    await stored_event(
        db_session,
        user,
        integration,
        "c1",
        start=datetime(2026, 12, 24, 4, 30, tzinfo=UTC),
        title="Standup",
    )
    await stored_event(
        db_session, user, integration, "c2", start=datetime(2026, 12, 24, 5, 0, tzinfo=UTC)
    )
    args = tools.CreateCalendarEventArgs.model_validate(
        {
            "title": "Dentist",
            "date": "2026-12-24",
            "start_time": "10:00",
            "duration_minutes": 60,
            "reminder_minutes": [30],
        }
    )
    http = FakeHttp()
    with use_google(http):
        preview = await tools.preview_create(ctx_for(db_session, user, settings), args)
    assert http.requests == []  # the preview needs no Google call within the synced window
    assert preview["when"] == "Thu 24 Dec 2026 10:00-11:00 (Asia/Dhaka)"
    assert preview["start_local"] == "2026-12-24T10:00:00+06:00"
    assert preview["calendar"] == "primary"
    assert preview["reminders"] == "30 min before"
    assert preview["conflicts_checked"] is True
    assert preview["conflict_count"] == 1
    assert preview["conflicts"][0]["title"] == "Standup"
    assert preview["conflicts"][0]["when"] == "Thu 24 Dec 2026 10:30-11:30"


async def test_create_preview_beyond_horizon_asks_free_busy(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    await connect(db_session, user, settings)
    http = FakeHttp().add(
        "POST",
        FREE_BUSY_URL,
        json={
            "calendars": {
                "primary": {
                    "busy": [{"start": "2027-06-01T04:30:00Z", "end": "2027-06-01T05:30:00Z"}]
                }
            }
        },
    )
    args = tools.CreateCalendarEventArgs.model_validate(
        {"title": "Exam", "date": "2027-06-01", "start_time": "10:00", "end_time": "12:00"}
    )
    with use_google(http):
        preview = await tools.preview_create(ctx_for(db_session, user, settings), args)
    assert preview["conflict_count"] == 1
    assert preview["conflicts"][0] == {
        "kind": "busy",
        "title": None,
        "when": "Tue 01 Jun 2027 10:30-11:30",
    }


async def test_preview_refuses_without_write_scope(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    await connect(db_session, user, settings, write=False)
    args = tools.CreateCalendarEventArgs.model_validate(
        {"title": "Dentist", "date": "2026-12-24", "start_time": "10:00", "duration_minutes": 60}
    )
    with pytest.raises(ToolError) as raised:
        await tools.preview_create(ctx_for(db_session, user, settings), args)
    assert str(raised.value).startswith("insufficient_scope")
    assert "calendar changes enabled" in str(raised.value)


async def test_preview_refuses_when_not_connected(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    args = tools.CreateCalendarEventArgs.model_validate(
        {"title": "Dentist", "date": "2026-12-24", "all_day": True}
    )
    with pytest.raises(ToolError, match="integration_not_connected"):
        await tools.preview_create(ctx_for(db_session, user, settings), args)


@pytest.mark.parametrize("organizer_self", [False, None])
async def test_update_and_delete_refuse_events_not_organized_by_user(
    db_session: AsyncSession, user: User, settings: Settings, organizer_self: bool | None
) -> None:
    integration = await connect(db_session, user, settings)
    row = await stored_event(db_session, user, integration, organizer_self=organizer_self)
    ctx = ctx_for(db_session, user, settings)
    with pytest.raises(ToolError, match="organized by someone else"):
        await tools.preview_update(ctx, tools.UpdateCalendarEventArgs(event_id=row.id, title="x"))
    with pytest.raises(ToolError, match="organized by someone else"):
        await tools.update_calendar_event(
            ctx, tools.UpdateCalendarEventArgs(event_id=row.id, title="x")
        )
    with pytest.raises(ToolError, match="organized by someone else"):
        await tools.preview_delete(ctx, tools.DeleteCalendarEventArgs(event_id=row.id))


async def test_tools_scope_events_to_the_user(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    other = await make_user(db_session)
    integration = await connect(db_session, other, settings)
    row = await stored_event(db_session, other, integration)
    await connect(db_session, user, settings)
    with pytest.raises(ToolError, match="not found"):
        await tools.preview_delete(
            ctx_for(db_session, user, settings), tools.DeleteCalendarEventArgs(event_id=row.id)
        )


async def test_update_preview_before_after_and_etag(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    integration = await connect(db_session, user, settings)
    row = await stored_event(db_session, user, integration)
    args = tools.UpdateCalendarEventArgs(
        event_id=row.id, date=date(2026, 12, 25), start_time=time(15)
    )
    preview = await tools.preview_update(ctx_for(db_session, user, settings), args)
    assert preview["before"]["when"] == "Thu 24 Dec 2026 10:00-11:00 (Asia/Dhaka)"
    assert preview["after"]["when"] == "Fri 25 Dec 2026 15:00-16:00 (Asia/Dhaka)"
    assert preview["changes"] == ["time"]
    assert preview["etag"] == '"3000000000000000"'
    assert preview["conflicts_checked"] is True


async def test_update_preview_reads_live_etag_when_missing(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    integration = await connect(db_session, user, settings)
    row = await stored_event(db_session, user, integration, etag=None)
    http = FakeHttp().add("GET", event_url("abc123"), json=g_event("abc123", etag='"live"'))
    with use_google(http):
        preview = await tools.preview_delete(
            ctx_for(db_session, user, settings), tools.DeleteCalendarEventArgs(event_id=row.id)
        )
    assert preview["etag"] == '"live"'
    assert preview["when"] == "Thu 24 Dec 2026 10:00-11:00 (Asia/Dhaka)"


async def test_update_sends_the_approved_etag_and_reports_event_changed(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    integration = await connect(db_session, user, settings)
    row = await stored_event(db_session, user, integration, etag='"synced-later"')
    spec = next(t for t in tools.TOOLS if t.name == "update_calendar_event")
    args = tools.UpdateCalendarEventArgs(event_id=row.id, title="Dentist (moved)")
    approval = await create_approval(
        db_session,
        user_id=user.id,
        conversation_id=None,
        tool=spec,
        arguments=args.model_dump(mode="json"),
        ttl=timedelta(hours=1),
        now=FIXED_NOW,
        preview={"etag": '"approved"'},
    )
    http = FakeHttp()
    http.add("PATCH", event_url("abc123"), status=412, json=google_error(412, "conditionNotMet"))
    with use_google(http):
        with pytest.raises(ToolError, match="event_changed"):
            await tools.update_calendar_event(
                ctx_for(db_session, user, settings, approval_id=approval.id), args
            )
    assert http.requests[0].headers["if-match"] == '"approved"'
    assert FakeHttp.json_body(http.requests[0]) == {"summary": "Dentist (moved)"}


async def test_all_day_event_only_moves_by_date(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    integration = await connect(db_session, user, settings)
    row = await stored_event(
        db_session,
        user,
        integration,
        start=datetime(2026, 12, 23, 18, 0, tzinfo=UTC),  # 24 Dec 00:00 Dhaka
        minutes=2 * 24 * 60,
        all_day=True,
    )
    ctx = ctx_for(db_session, user, settings)
    with pytest.raises(ToolError, match="all-day"):
        await tools.preview_update(
            ctx, tools.UpdateCalendarEventArgs(event_id=row.id, start_time=time(9))
        )
    preview = await tools.preview_update(
        ctx, tools.UpdateCalendarEventArgs(event_id=row.id, date=date(2026, 12, 30))
    )
    assert preview["before"]["when"] == "Thu 24 Dec 2026 - Fri 25 Dec 2026 (all day)"
    assert preview["after"]["when"] == "Wed 30 Dec 2026 - Thu 31 Dec 2026 (all day)"


async def test_approved_create_end_to_end_is_idempotent(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    await connect(db_session, user, settings)
    item = ScheduleItem(
        user_id=user.id,
        kind=ScheduleItemKind.MEETING,
        title="Dentist",
        starts_at=datetime(2026, 12, 24, 4, tzinfo=UTC),
        ends_at=datetime(2026, 12, 24, 5, tzinfo=UTC),
        timezone="Asia/Dhaka",
        dedupe_key="k" * 64,
    )
    db_session.add(item)
    await db_session.commit()
    registry = ToolRegistry(tools.TOOLS)
    spec = registry.get("create_calendar_event")
    assert spec is not None
    args = tools.CreateCalendarEventArgs.model_validate(
        {
            "title": PRIVATE_TITLE,
            "date": "2026-12-24",
            "start_time": "10:00",
            "end_time": "11:00",
            "schedule_item_id": str(item.id),
        }
    )
    ctx = ctx_for(db_session, user, settings)
    preview = await tools.preview_create(ctx, args)
    approval = await create_approval(
        db_session,
        user_id=user.id,
        conversation_id=None,
        tool=spec,
        arguments=args.model_dump(mode="json"),
        ttl=timedelta(hours=1),
        now=FIXED_NOW,
        preview=preview,
    )
    await db_session.commit()
    eid = event_id_for(f"approval:{approval.id}")
    http = FakeHttp().add("POST", EVENTS, handler=echo())
    with use_google(http), capture_logs() as logs:
        done = await ApprovalService(
            db_session, user.id, settings, registry, PermissionPolicy(), now=fixed_now
        ).approve(approval.id)
    assert done.status is ApprovalStatus.EXECUTED, done.error_message
    assert done.result is not None
    assert done.result["outcome"] == "created"
    assert done.result["event_id"]
    assert PRIVATE_TITLE not in json.dumps(done.result)  # stored stub: ids and times only
    assert FakeHttp.json_body(http.requests[0])["id"] == eid
    row = await db_session.scalar(select(CalendarEvent).where(CalendarEvent.user_id == user.id))
    assert row is not None and row.external_id == f"{PRIMARY}/{eid}"
    await db_session.refresh(item)
    assert item.calendar_event_id == row.id
    assert PRIVATE_TITLE not in str(logs)
    assert_no_secrets(logs, done.result)

    # Running the same approved call again (e.g. a retried request) finds the same event.
    again = FakeHttp()
    again.add("POST", EVENTS, status=409, json=google_error(409, "duplicate"))
    again.add(
        "GET", event_url(eid), json=g_event(eid, key=nexus_key_for(f"approval:{approval.id}"))
    )
    with use_google(again):
        result = await tools.create_calendar_event(
            ctx_for(db_session, user, settings, approval_id=approval.id), args
        )
    assert result["status"] == "already_existed"
    assert result["event_id"] == str(row.id)


async def test_delete_tool_marks_row_cancelled(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    integration = await connect(db_session, user, settings)
    row = await stored_event(db_session, user, integration)
    http = FakeHttp().add("DELETE", event_url("abc123"), handler=lambda r: httpx.Response(204))
    with use_google(http):
        result = await tools.delete_calendar_event(
            ctx_for(db_session, user, settings), tools.DeleteCalendarEventArgs(event_id=row.id)
        )
    assert result["status"] == "deleted"
    assert http.requests[0].headers["if-match"] == '"3000000000000000"'
    assert row.status == "cancelled"
    with pytest.raises(ToolError, match="already deleted"):
        await tools.preview_delete(
            ctx_for(db_session, user, settings), tools.DeleteCalendarEventArgs(event_id=row.id)
        )


# --- conflict fallback (no scheduling checker) -------------------------------------------------


@pytest.fixture
def no_checker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run ``find_conflicts`` through ``_fallback_conflicts`` (stored events + freeBusy)."""
    monkeypatch.setattr(tools, "_scheduling_checker", lambda: None)


@pytest.mark.usefixtures("no_checker")
async def test_fallback_conflicts_use_stored_timed_overlaps(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    integration = await connect(db_session, user, settings)
    # Against 10:00-11:00 Dhaka (04:00-05:00 UTC) on 24 Dec:
    await stored_event(  # overlaps
        db_session,
        user,
        integration,
        "o1",
        start=datetime(2026, 12, 24, 4, 30, tzinfo=UTC),
        title="Standup",
    )
    await stored_event(  # only touches the end
        db_session, user, integration, "t1", start=datetime(2026, 12, 24, 5, 0, tzinfo=UTC)
    )
    await stored_event(  # all-day events are never conflicts
        db_session,
        user,
        integration,
        "a1",
        start=datetime(2026, 12, 23, 18, 0, tzinfo=UTC),
        minutes=1440,
        all_day=True,
    )
    moved = await stored_event(  # the event being changed is excluded
        db_session, user, integration, "x1", start=datetime(2026, 12, 24, 4, 0, tzinfo=UTC)
    )
    http = FakeHttp()
    with use_google(http):
        found = await tools.find_conflicts(
            ctx_for(db_session, user, settings), times(), exclude_event_id=moved.id
        )
    assert http.requests == []  # inside the synced window: no freeBusy call
    assert found == {
        "conflicts": [
            {"kind": "calendar_event", "title": "Standup", "when": "Thu 24 Dec 2026 10:30-11:30"}
        ],
        "conflict_count": 1,
        "conflicts_checked": True,
    }


@pytest.mark.usefixtures("no_checker")
async def test_fallback_conflicts_ask_free_busy_beyond_the_horizon(
    db_session: AsyncSession, user: User
) -> None:
    # Horizon = FIXED_NOW + 1 day = 23 Dec 06:30 UTC (12:30 Dhaka).
    cfg = google_settings(calendar_sync_future_days=1)
    integration = await connect(db_session, user, cfg)
    await stored_event(
        db_session,
        user,
        integration,
        "s1",
        start=datetime(2026, 12, 23, 4, 30, tzinfo=UTC),
        title="Stored",
    )
    http = FakeHttp().add(
        "POST",
        FREE_BUSY_URL,
        json={
            "calendars": {
                "primary": {
                    "busy": [{"start": "2026-12-23T07:00:00Z", "end": "2026-12-23T07:30:00Z"}]
                }
            }
        },
    )
    # 10:00-14:00 Dhaka = 04:00-08:00 UTC: straddles the horizon.
    span = EventTimes(
        timezone="Asia/Dhaka",
        start=datetime(2026, 12, 23, 10, tzinfo=DHAKA),
        end=datetime(2026, 12, 23, 14, tzinfo=DHAKA),
    )
    with use_google(http):
        found = await tools.find_conflicts(ctx_for(db_session, user, cfg), span)
    assert found["conflicts_checked"] is True
    assert found["conflicts"] == [
        {"kind": "calendar_event", "title": "Stored", "when": "Wed 23 Dec 2026 10:30-11:30"},
        {"kind": "busy", "title": None, "when": "Wed 23 Dec 2026 13:00-13:30"},
    ]
    (request,) = http.calls("POST", "freeBusy")
    body = FakeHttp.json_body(request)
    # Only the part beyond the synced window is asked from Google.
    assert body["timeMin"] == "2026-12-23T06:30:00Z"
    assert body["timeMax"] == "2026-12-23T08:00:00Z"


@pytest.mark.usefixtures("no_checker")
async def test_fallback_free_busy_failure_is_unchecked_not_fatal(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    await connect(db_session, user, settings)
    http = FakeHttp().add("POST", FREE_BUSY_URL, status=500, json=google_error(500, "backendError"))
    args = tools.CreateCalendarEventArgs.model_validate(
        {"title": "Exam", "date": "2027-06-01", "start_time": "10:00", "end_time": "12:00"}
    )
    with use_google(http), capture_logs() as logs:
        preview = await tools.preview_create(ctx_for(db_session, user, settings), args)
    assert preview["conflicts_checked"] is False
    assert preview["conflicts"] == [] and preview["conflict_count"] == 0
    assert preview["when"] == "Tue 01 Jun 2027 10:00-12:00 (Asia/Dhaka)"
    assert any(e["event"] == "calendar_write.conflict_check_failed" for e in logs)


async def test_conflict_checker_exception_does_not_block_the_preview(
    db_session: AsyncSession, user: User, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    integration = await connect(db_session, user, settings)
    await stored_event(db_session, user, integration, "o1")

    async def broken(*_args: Any, **_kwargs: Any) -> list[Any]:
        raise RuntimeError("checker down PRIVATE-DETAIL")

    monkeypatch.setattr(tools, "_scheduling_checker", lambda: broken)
    args = tools.CreateCalendarEventArgs.model_validate(
        {"title": "Dentist", "date": "2026-12-24", "start_time": "10:00", "duration_minutes": 60}
    )
    with use_google(FakeHttp()), capture_logs() as logs:
        found = await tools.find_conflicts(ctx_for(db_session, user, settings), times())
        preview = await tools.preview_create(ctx_for(db_session, user, settings), args)
    assert found == {"conflicts": [], "conflict_count": 0, "conflicts_checked": False}
    assert preview["conflicts_checked"] is False
    assert preview["conflict_count"] == 0
    assert preview["start_local"] == "2026-12-24T10:00:00+06:00"
    failures = [e for e in logs if e["event"] == "calendar_write.conflict_check_failed"]
    assert failures and all(e["error_type"] == "RuntimeError" for e in failures)
    assert "PRIVATE-DETAIL" not in repr(logs)
    # The failed check ran in a SAVEPOINT: the turn's session is still usable.
    assert await db_session.scalar(select(CalendarEvent.id).limit(1)) is not None

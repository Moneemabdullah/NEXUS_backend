"""Google Calendar sync, categorization and read queries (Phase 5, workstream C).

Every Google request goes through ``FakeHttp``; nothing reaches the network.
"""

import asyncio
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import NotFoundError
from app.integrations.errors import IntegrationNotConnectedError
from app.integrations.google import calendar as calendar_module
from app.integrations.google.calendar import (
    CALENDAR_API,
    CalendarService,
    categorize,
    clean_description,
    external_event_id,
)
from app.integrations.google.http import GoogleApiClient
from app.integrations.sync_state import SyncStateRepository
from app.integrations.types import MAX_DESCRIPTION_CHARS, SyncResult
from app.models import (
    CalendarEvent,
    DataSource,
    EventCategory,
    Integration,
    IntegrationSyncState,
    User,
    UserProfile,
)
from tests.fakes import FIXED_NOW, fixed_now, make_user
from tests.google_fakes import (
    FakeHttp,
    assert_no_secrets,
    connect_google,
    google_settings,
    use_google,
)

LIST_URL = CALENDAR_API + "/users/me/calendarList"
TEAM = "team@group.calendar.google.com"


def events_url(calendar_id: str) -> str:
    # FakeHttp matches the decoded path.
    return f"{CALENDAR_API}/calendars/{calendar_id}/events"


def cal_entry(
    calendar_id: str,
    *,
    primary: bool = False,
    selected: bool | None = True,
    tz: str = "Asia/Dhaka",
    summary: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": calendar_id,
        "summary": summary or calendar_id,
        "timeZone": tz,
        "accessRole": "owner" if primary else "reader",
    }
    if primary:
        entry["primary"] = True
    if selected is not None:
        entry["selected"] = selected
    return entry


def timed(
    event_id: str,
    summary: str | None,
    start: str,
    end: str,
    **extra: Any,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "id": event_id,
        "status": "confirmed",
        "start": {"dateTime": start},
        "end": {"dateTime": end},
        "updated": "2026-12-20T10:00:00.000Z",
        "htmlLink": f"https://calendar.google.com/event?eid={event_id}",
    }
    if summary is not None:
        event["summary"] = summary
    event.update(extra)
    return event


def all_day(
    event_id: str, summary: str, start: str, end: str, *, start_tz: str | None = None
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "id": event_id,
        "status": "confirmed",
        "summary": summary,
        "start": {"date": start},
        "end": {"date": end},
    }
    if start_tz:
        event["start"]["timeZone"] = start_tz
    return event


def cancelled(event_id: str) -> dict[str, Any]:
    return {"id": event_id, "status": "cancelled"}


def page(
    items: list[dict[str, Any]],
    *,
    next_page: str | None = None,
    cursor: str | None = None,
    tz: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"kind": "calendar#events", "items": items}
    if next_page:
        body["nextPageToken"] = next_page
    if cursor:
        body["nextSyncToken"] = cursor
    if tz:
        body["timeZone"] = tz
    return body


@pytest.fixture
def settings() -> Settings:
    return google_settings()


@pytest.fixture
async def user(db_session: AsyncSession) -> User:
    return await make_user(db_session)


@pytest.fixture
async def integration(db_session: AsyncSession, user: User, settings: Settings) -> Integration:
    return await connect_google(db_session, user, settings)


def service(session: AsyncSession, settings: Settings, user: User) -> CalendarService:
    return CalendarService(session, settings, user.id, now=fixed_now)


async def run_sync(
    session: AsyncSession,
    settings: Settings,
    user: User,
    http: FakeHttp,
    *,
    deadline: float | None = None,
) -> list[SyncResult]:
    with use_google(http):
        async with GoogleApiClient(session, settings, user.id, now=fixed_now) as client:
            return await service(session, settings, user).sync(
                client, deadline=deadline if deadline is not None else time.monotonic() + 60
            )


async def stored(session: AsyncSession, user: User) -> dict[str, CalendarEvent]:
    rows = await session.scalars(
        select(CalendarEvent)
        .where(CalendarEvent.user_id == user.id)
        .execution_options(populate_existing=True)
    )
    return {str(r.external_id): r for r in rows.all()}


def utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def sync_state(session: AsyncSession, integration: Integration, resource: str) -> Any:
    return await SyncStateRepository(session, fixed_now).get(integration.id, resource)


# --- categorize (pure) --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "description", "expected", "source"),
    [
        ("Assignment 3 deadline", None, EventCategory.DEADLINE, "keyword"),
        ("Report due", None, EventCategory.DEADLINE, "keyword"),
        ("Thesis submission", None, EventCategory.DEADLINE, "keyword"),
        ("Physics lecture", None, EventCategory.UNIVERSITY, "keyword"),
        ("Chemistry Lab", None, EventCategory.UNIVERSITY, "keyword"),
        ("Tutorial session", None, EventCategory.UNIVERSITY, "keyword"),
        ("CSE 101", None, EventCategory.UNIVERSITY, "keyword"),
        ("MATH-2010 review", None, EventCategory.UNIVERSITY, "keyword"),
        ("Yoga class", None, EventCategory.UNIVERSITY, "keyword"),
        ("Team meeting", None, EventCategory.WORK, "keyword"),
        ("Daily standup", None, EventCategory.WORK, "keyword"),
        ("Weekly sync", None, EventCategory.WORK, "keyword"),
        ("1:1 with Sam", None, EventCategory.WORK, "keyword"),
        ("Interview: backend role", None, EventCategory.WORK, "keyword"),
        ("Client call", None, EventCategory.WORK, "keyword"),
        ("Dinner with family", None, EventCategory.OTHER, "default"),
        ("Exam prep", None, EventCategory.OTHER, "default"),  # exam alone is not a deadline
        ("Label printing", None, EventCategory.OTHER, "default"),  # "lab" needs a word boundary
        ("Async thoughts", None, EventCategory.OTHER, "default"),
        ("Gym at 11:15", None, EventCategory.OTHER, "default"),
        ("Untitled", "Agenda: client meeting notes", EventCategory.WORK, "keyword"),
    ],
)
def test_categorize_keywords(
    title: str, description: str | None, expected: EventCategory, source: str
) -> None:
    assert categorize(title, description, calendar_category=None) == (expected, source)


def test_categorize_calendar_setting_beats_keywords() -> None:
    assert categorize("Project deadline", None, calendar_category=EventCategory.PERSONAL) == (
        EventCategory.PERSONAL,
        "calendar",
    )


def test_categorize_title_beats_description() -> None:
    category, _ = categorize("Team meeting", "the deadline is due", calendar_category=None)
    assert category is EventCategory.WORK


def test_categorize_never_assumes_university() -> None:
    for title in ("Coffee", "Doctor", "Flight to Dhaka", "Birthday", "(no title)"):
        assert categorize(title, None, calendar_category=None)[0] is not EventCategory.UNIVERSITY


def test_clean_description_strips_html_and_truncates() -> None:
    assert (
        clean_description("<b>Bring</b> laptop<br>Room&nbsp;4 &amp; 5")
        == "Bring laptop\nRoom\xa04 & 5"
    )
    assert clean_description("   ") is None
    assert clean_description(None) is None
    long = clean_description("x" * (MAX_DESCRIPTION_CHARS + 500))
    assert long is not None
    assert len(long) == MAX_DESCRIPTION_CHARS


def test_external_event_id_hashes_long_ids() -> None:
    assert external_event_id("primary", "abc") == "primary/abc"
    long_id = external_event_id("c" * 200, "e" * 100)
    assert long_id.startswith("sha256:")
    assert len(long_id) == len("sha256:") + 64
    assert long_id == external_event_id("c" * 200, "e" * 100)


# --- list calendars -----------------------------------------------------------------------------


async def test_list_calendars_with_categories(
    db_session: AsyncSession, settings: Settings, user: User, integration: Integration
) -> None:
    integration.settings = {"calendar_categories": {TEAM: "work", "bad": "nonsense"}}
    await db_session.commit()
    http = FakeHttp()
    http.add(
        "GET",
        LIST_URL,
        json={
            "items": [cal_entry("primary", primary=True, selected=None)],
            "nextPageToken": "p2",
        },
    )
    http.add(
        "GET",
        LIST_URL,
        json={
            "items": [
                cal_entry(TEAM, tz="Europe/London", summary="Team"),
                cal_entry("holidays", selected=None),
            ]
        },
    )
    with use_google(http):
        async with GoogleApiClient(db_session, settings, user.id, now=fixed_now) as client:
            calendars = await service(db_session, settings, user).list_calendars(client)

    by_id = {c.id: c for c in calendars}
    assert list(by_id) == ["primary", TEAM, "holidays"]
    assert by_id["primary"].primary and by_id["primary"].selected
    assert by_id[TEAM].category is EventCategory.WORK
    assert by_id[TEAM].time_zone == "Europe/London"
    assert by_id["holidays"].selected is False
    assert by_id["primary"].category is None
    assert len(http.calls("GET", "/calendarList")) == 2
    assert http.params(http.requests[1])["pageToken"] == "p2"


# --- sync ----------------------------------------------------------------------------------------


async def test_first_full_sync_paginates_and_stores_sync_token(
    db_session: AsyncSession, settings: Settings, user: User, integration: Integration
) -> None:
    http = FakeHttp()
    http.add(
        "GET",
        LIST_URL,
        json={"items": [cal_entry("primary", primary=True), cal_entry("hidden", selected=False)]},
    )
    http.add(
        "GET",
        events_url("primary"),
        json=page(
            [
                timed(
                    "e1",
                    "CSE 101 Lecture",
                    "2026-12-22T09:00:00+06:00",
                    "2026-12-22T10:30:00+06:00",
                    location="Room 301",
                    description="<p>Bring <b>notes</b></p>",
                ),
                timed(
                    "e2",
                    None,
                    "2026-12-23T08:00:00Z",
                    "2026-12-23T09:00:00Z",
                    recurringEventId="series1",
                ),
            ],
            next_page="page2",
        ),
    )
    http.add(
        "GET",
        events_url("primary"),
        json=page(
            [timed("e3", "Team meeting", "2026-12-24T10:00:00Z", "2026-12-24T11:00:00Z")],
            cursor="sync-1",
        ),
    )

    results = await run_sync(db_session, settings, user, http)

    assert len(results) == 1
    result = results[0]
    assert result.outcome == "succeeded"
    assert result.resource == "calendar:primary"
    assert result.source == "google_calendar"
    assert result.items_upserted == 3
    assert result.incremental is False
    assert len(result.new_item_ids) == 3
    assert result.changed_item_ids == []
    assert not http.calls("GET", "/calendars/hidden/")

    calls = http.calls("GET", "/calendars/primary/events")
    assert len(calls) == 2
    first = http.params(calls[0])
    assert first["singleEvents"] == "true"
    assert first["showDeleted"] == "true"
    assert first["maxResults"] == "250"
    assert first["timeMin"] == "2026-12-15T06:30:00Z"
    assert first["timeMax"] == "2027-02-20T06:30:00Z"
    assert "syncToken" not in first
    assert http.params(calls[1])["pageToken"] == "page2"

    state = await sync_state(db_session, integration, "calendar:primary")
    assert state.cursor == "sync-1"
    assert state.items_synced == 3
    assert state.lease_expires_at is None
    assert state.last_success_at is not None

    rows = await stored(db_session, user)
    assert set(rows) == {"primary/e1", "primary/e2", "primary/e3"}
    lecture = rows["primary/e1"]
    assert lecture.source is DataSource.GOOGLE_CALENDAR
    assert utc(lecture.starts_at) == datetime(2026, 12, 22, 3, 0, tzinfo=UTC)
    assert utc(lecture.ends_at) == datetime(2026, 12, 22, 4, 30, tzinfo=UTC)
    assert lecture.category is EventCategory.UNIVERSITY
    assert lecture.category_source == "keyword"
    assert lecture.location == "Room 301"
    assert lecture.description == "Bring notes"
    assert lecture.calendar_id == "primary"
    assert lecture.integration_id == integration.id
    assert lecture.html_link == "https://calendar.google.com/event?eid=e1"
    assert utc(lecture.external_updated_at or FIXED_NOW) == datetime(2026, 12, 20, 10, tzinfo=UTC)
    assert rows["primary/e2"].title == "(no title)"
    assert rows["primary/e2"].recurring_event_id == "series1"
    assert rows["primary/e2"].category is EventCategory.OTHER
    assert rows["primary/e3"].category is EventCategory.WORK
    assert {rows[k].id for k in rows} == set(result.new_item_ids)
    assert_no_secrets(results, [r.model_dump() for r in results])


async def test_incremental_sync_uses_only_sync_token_and_applies_changes(
    db_session: AsyncSession, settings: Settings, user: User, integration: Integration
) -> None:
    http = FakeHttp()
    http.add("GET", LIST_URL, json={"items": [cal_entry("primary", primary=True)]})
    http.add(
        "GET",
        events_url("primary"),
        json=page(
            [
                timed("e1", "Standup", "2026-12-22T09:00:00Z", "2026-12-22T09:15:00Z"),
                timed("e2", "Lunch", "2026-12-22T12:00:00Z", "2026-12-22T13:00:00Z"),
                timed("e3", "Gym", "2026-12-23T12:00:00Z", "2026-12-23T13:00:00Z"),
            ],
            cursor="sync-1",
        ),
    )
    http.add(
        "GET",
        events_url("primary"),
        json=page(
            [
                timed("e1", "Standup", "2026-12-22T10:00:00Z", "2026-12-22T10:15:00Z"),  # moved
                cancelled("e2"),
                timed("e3", "Gym", "2026-12-23T12:00:00Z", "2026-12-23T13:00:00Z"),  # same
                timed("e4", "Dentist", "2026-12-24T12:00:00Z", "2026-12-24T13:00:00Z"),  # new
                cancelled("never-seen"),
            ],
            cursor="sync-2",
        ),
    )

    first = await run_sync(db_session, settings, user, http)
    assert first[0].outcome == "succeeded"
    rows = await stored(db_session, user)
    ids = {key: row.id for key, row in rows.items()}

    second = (await run_sync(db_session, settings, user, http))[0]

    assert second.outcome == "succeeded"
    assert second.incremental is True
    calls = http.calls("GET", "/calendars/primary/events")
    params = http.params(calls[-1])
    assert params["syncToken"] == "sync-1"
    assert "timeMin" not in params
    assert "timeMax" not in params
    assert "updatedMin" not in params
    assert second.items_upserted == 3
    assert second.items_removed == 1
    rows = await stored(db_session, user)
    assert "primary/never-seen" not in rows
    assert set(second.new_item_ids) == {rows["primary/e4"].id}
    assert set(second.changed_item_ids) == {ids["primary/e1"], ids["primary/e2"]}
    assert utc(rows["primary/e1"].starts_at) == datetime(2026, 12, 22, 10, tzinfo=UTC)
    assert rows["primary/e2"].status == "cancelled"
    state = await sync_state(db_session, integration, "calendar:primary")
    assert state.cursor == "sync-2"


async def test_expired_sync_token_triggers_full_resync(
    db_session: AsyncSession, settings: Settings, user: User, integration: Integration
) -> None:
    http = FakeHttp()
    http.add("GET", LIST_URL, json={"items": [cal_entry("primary", primary=True)]})
    http.add(
        "GET",
        events_url("primary"),
        json=page(
            [
                timed("keep", "Keep", "2026-12-22T09:00:00Z", "2026-12-22T10:00:00Z"),
                timed("gone", "Gone", "2026-12-23T09:00:00Z", "2026-12-23T10:00:00Z"),
            ],
            cursor="old",
        ),
    )
    http.add("GET", events_url("primary"), status=410, json={"error": {"code": 410}})
    http.add(
        "GET",
        events_url("primary"),
        json=page(
            [timed("keep", "Keep", "2026-12-22T09:00:00Z", "2026-12-22T10:00:00Z")],
            cursor="fresh",
        ),
    )

    await run_sync(db_session, settings, user, http)
    rows = await stored(db_session, user)
    gone_id = rows["primary/gone"].id

    result = (await run_sync(db_session, settings, user, http))[0]

    assert result.outcome == "succeeded"
    assert result.incremental is False
    calls = http.calls("GET", "/calendars/primary/events")
    assert len(calls) == 3
    assert http.params(calls[1])["syncToken"] == "old"
    assert "syncToken" not in http.params(calls[2])
    assert "timeMin" in http.params(calls[2])
    state = await sync_state(db_session, integration, "calendar:primary")
    assert state.cursor == "fresh"
    rows = await stored(db_session, user)
    assert len(rows) == 2  # no duplicates
    assert rows["primary/gone"].status == "cancelled"
    assert result.items_removed == 1
    assert result.changed_item_ids == [gone_id]
    assert result.new_item_ids == []


async def test_expired_token_twice_fails_and_resets_cursor(
    db_session: AsyncSession, settings: Settings, user: User, integration: Integration
) -> None:
    repo = SyncStateRepository(db_session, fixed_now)
    state = await repo.acquire(integration, "calendar:primary")
    assert state is not None
    await repo.succeed(state, cursor="old", items=0)
    http = FakeHttp()
    http.add("GET", LIST_URL, json={"items": [cal_entry("primary", primary=True)]})
    http.add("GET", events_url("primary"), status=410, json={})

    result = (await run_sync(db_session, settings, user, http))[0]

    assert result.outcome == "failed"
    assert result.error_code == "sync_token_expired"
    state = await sync_state(db_session, integration, "calendar:primary")
    assert state.cursor is None
    assert state.lease_expires_at is None


async def test_all_day_events_use_calendar_time_zone(
    db_session: AsyncSession, settings: Settings, user: User, integration: Integration
) -> None:
    http = FakeHttp()
    http.add(
        "GET",
        LIST_URL,
        json={
            "items": [
                cal_entry("primary", primary=True, tz="America/New_York"),
                cal_entry(TEAM, tz="Not/AZone"),
            ]
        },
    )
    http.add(
        "GET",
        events_url("primary"),
        json=page(
            [
                all_day("holiday", "Holiday", "2026-12-25", "2026-12-26"),
                all_day(
                    "trip",
                    "Trip",
                    "2026-12-27",
                    "2026-12-30",
                    start_tz="Asia/Tokyo",
                ),
            ],
            cursor="s1",
        ),
    )
    # The events response carries no zone and the calendar's zone is invalid: user zone.
    http.add(
        "GET",
        events_url(TEAM),
        json=page([all_day("offsite", "Offsite", "2026-12-28", "2026-12-29")], cursor="s2"),
    )

    results = await run_sync(db_session, settings, user, http)

    assert [r.outcome for r in results] == ["succeeded", "succeeded"]
    raw = http.calls("GET", "/events")[1].url.raw_path
    assert b"/calendars/team%40group.calendar.google.com/events" in raw
    rows = await stored(db_session, user)
    holiday = rows["primary/holiday"]
    assert holiday.is_all_day is True
    assert utc(holiday.starts_at) == datetime(2026, 12, 25, 5, tzinfo=UTC)  # NY midnight
    assert utc(holiday.ends_at) == datetime(2026, 12, 26, 5, tzinfo=UTC)
    assert holiday.timezone == "America/New_York"
    trip = rows["primary/trip"]
    assert utc(trip.starts_at) == datetime(2026, 12, 26, 15, tzinfo=UTC)  # Tokyo midnight
    assert trip.timezone == "Asia/Tokyo"
    offsite = rows[f"{TEAM}/offsite"]
    assert utc(offsite.starts_at) == datetime(2026, 12, 27, 18, tzinfo=UTC)  # Dhaka midnight
    assert offsite.timezone == "Asia/Dhaka"


async def test_all_day_falls_back_to_user_profile_time_zone(
    db_session: AsyncSession, settings: Settings, user: User, integration: Integration
) -> None:
    db_session.add(UserProfile(user_id=user.id, timezone="Europe/Berlin"))
    await db_session.commit()
    http = FakeHttp()
    http.add("GET", LIST_URL, json={"items": [{"id": "primary", "primary": True}]})
    http.add(
        "GET",
        events_url("primary"),
        json=page([all_day("x", "X", "2026-12-25", "2026-12-26")], cursor="s"),
    )
    await run_sync(db_session, settings, user, http)
    rows = await stored(db_session, user)
    assert utc(rows["primary/x"].starts_at) == datetime(2026, 12, 24, 23, tzinfo=UTC)


async def test_timed_events_with_offsets_stored_as_utc_and_clamped(
    db_session: AsyncSession, settings: Settings, user: User, integration: Integration
) -> None:
    http = FakeHttp()
    http.add("GET", LIST_URL, json={"items": [cal_entry("primary", primary=True)]})
    http.add(
        "GET",
        events_url("primary"),
        json=page(
            [
                timed("a", "A", "2026-12-22T18:00:00-05:00", "2026-12-22T19:00:00-05:00"),
                timed("b", "B", "2026-12-23T10:00:00+05:30", "2026-12-23T09:00:00+05:30"),
                {
                    "id": "c",
                    "summary": "No offset",
                    "start": {"dateTime": "2026-12-24T10:00:00", "timeZone": "Europe/Paris"},
                    "end": {"dateTime": "2026-12-24T11:00:00", "timeZone": "Europe/Paris"},
                },
                {"id": "broken", "summary": "Broken", "start": {"dateTime": "garbage"}},
            ],
            cursor="s",
        ),
    )
    result = (await run_sync(db_session, settings, user, http))[0]
    rows = await stored(db_session, user)
    assert utc(rows["primary/a"].starts_at) == datetime(2026, 12, 22, 23, tzinfo=UTC)
    assert utc(rows["primary/a"].ends_at) == datetime(2026, 12, 23, 0, tzinfo=UTC)
    b = rows["primary/b"]
    assert utc(b.starts_at) == datetime(2026, 12, 23, 4, 30, tzinfo=UTC)
    assert utc(b.ends_at) == utc(b.starts_at)  # clamped
    assert utc(rows["primary/c"].starts_at) == datetime(2026, 12, 24, 9, tzinfo=UTC)
    assert "primary/broken" not in rows
    assert result.items_upserted == 3

    items = await service(db_session, settings, user).events_between(
        datetime(2026, 12, 22, tzinfo=UTC), datetime(2026, 12, 23, tzinfo=UTC)
    )
    assert items[0].starts_at.tzinfo is not None
    assert items[0].starts_at == datetime(2026, 12, 22, 23, tzinfo=UTC)


async def test_long_external_ids_are_hashed(
    db_session: AsyncSession, settings: Settings, user: User, integration: Integration
) -> None:
    long_event = "e" * 300
    http = FakeHttp()
    http.add("GET", LIST_URL, json={"items": [cal_entry("primary", primary=True)]})
    body = page(
        [timed(long_event, "Long", "2026-12-22T09:00:00Z", "2026-12-22T10:00:00Z")],
        cursor="s",
    )
    http.add("GET", events_url("primary"), json=body)
    await run_sync(db_session, settings, user, http)
    # Resync the same event: still one row.
    await db_session.execute(
        IntegrationSyncState.__table__.update().values(cursor=None)  # type: ignore[attr-defined]
    )
    await db_session.commit()
    await run_sync(db_session, settings, user, http)
    rows = await stored(db_session, user)
    assert list(rows) == [external_event_id("primary", long_event)]
    assert next(iter(rows)).startswith("sha256:")


async def test_idempotent_full_resync_creates_no_duplicates(
    db_session: AsyncSession, settings: Settings, user: User, integration: Integration
) -> None:
    http = FakeHttp()
    http.add("GET", LIST_URL, json={"items": [cal_entry("primary", primary=True)]})
    http.add(
        "GET",
        events_url("primary"),
        json=page(
            [
                timed("e1", "A", "2026-12-22T09:00:00Z", "2026-12-22T10:00:00Z"),
                all_day("e2", "B", "2026-12-25", "2026-12-26"),
            ],
            cursor="s",
        ),
    )
    await run_sync(db_session, settings, user, http)
    for _ in range(2):
        await db_session.execute(
            IntegrationSyncState.__table__.update().values(cursor=None)  # type: ignore[attr-defined]
        )
        await db_session.commit()
        again = (await run_sync(db_session, settings, user, http))[0]
        assert again.outcome == "succeeded"
        assert again.new_item_ids == []
        assert again.changed_item_ids == []
        assert again.items_removed == 0
    count = await db_session.scalar(
        select(func.count()).select_from(CalendarEvent).where(CalendarEvent.user_id == user.id)
    )
    assert count == 2


async def test_cancelled_events_excluded_from_queries_by_default(
    db_session: AsyncSession, settings: Settings, user: User, integration: Integration
) -> None:
    http = FakeHttp()
    http.add("GET", LIST_URL, json={"items": [cal_entry("primary", primary=True)]})
    http.add(
        "GET",
        events_url("primary"),
        json=page(
            [
                timed("live", "Live", "2026-12-22T09:00:00Z", "2026-12-22T10:00:00Z"),
                timed("dead", "Dead", "2026-12-22T09:00:00Z", "2026-12-22T10:00:00Z"),
            ],
            cursor="s1",
        ),
    )
    http.add("GET", events_url("primary"), json=page([cancelled("dead")], cursor="s2"))
    await run_sync(db_session, settings, user, http)
    await run_sync(db_session, settings, user, http)

    svc = service(db_session, settings, user)
    start, end = datetime(2026, 12, 22, tzinfo=UTC), datetime(2026, 12, 23, tzinfo=UTC)
    assert [e.title for e in await svc.events_between(start, end)] == ["Live"]
    everything = await svc.events_between(start, end, include_cancelled=True)
    assert sorted(e.title for e in everything) == ["Dead", "Live"]
    assert {e.status for e in everything} == {"confirmed", "cancelled"}
    assert [e.title for e in await svc.upcoming()] == ["Live"]  # FIXED_NOW is 06:30 UTC


async def test_set_calendar_category_recategorizes(
    db_session: AsyncSession, settings: Settings, user: User, integration: Integration
) -> None:
    http = FakeHttp()
    http.add("GET", LIST_URL, json={"items": [cal_entry("primary", primary=True), cal_entry(TEAM)]})
    http.add(
        "GET",
        events_url("primary"),
        json=page(
            [timed("p", "Team meeting", "2026-12-22T09:00:00Z", "2026-12-22T10:00:00Z")],
            cursor="s",
        ),
    )
    http.add(
        "GET",
        events_url(TEAM),
        json=page(
            [
                timed("t1", "Team meeting", "2026-12-22T11:00:00Z", "2026-12-22T12:00:00Z"),
                timed("t2", "Dinner", "2026-12-22T13:00:00Z", "2026-12-22T14:00:00Z"),
            ],
            cursor="s",
        ),
    )
    # Responses of the second sync.
    http.add(
        "GET",
        events_url(TEAM),
        json=page(
            [timed("t3", "CSE 101", "2026-12-23T11:00:00Z", "2026-12-23T12:00:00Z")],
            cursor="s2",
        ),
    )
    http.add("GET", events_url("primary"), json=page([], cursor="s2"))
    await run_sync(db_session, settings, user, http)
    svc = service(db_session, settings, user)

    updated = await svc.set_calendar_category(TEAM, EventCategory.PERSONAL)

    assert updated == 2
    rows = await stored(db_session, user)
    assert rows[f"{TEAM}/t1"].category is EventCategory.PERSONAL
    assert rows[f"{TEAM}/t1"].category_source == "calendar"
    assert rows[f"{TEAM}/t2"].category is EventCategory.PERSONAL
    assert rows["primary/p"].category is EventCategory.WORK  # other calendar untouched
    await db_session.refresh(integration)
    assert integration.settings["calendar_categories"] == {TEAM: "personal"}

    # A later sync keeps the user's category.
    await run_sync(db_session, settings, user, http)
    rows = await stored(db_session, user)
    assert rows[f"{TEAM}/t3"].category is EventCategory.PERSONAL

    # Clearing goes back to keywords.
    assert await svc.set_calendar_category(TEAM, None) == 3
    rows = await stored(db_session, user)
    assert rows[f"{TEAM}/t1"].category is EventCategory.WORK
    assert rows[f"{TEAM}/t2"].category is EventCategory.OTHER
    assert rows[f"{TEAM}/t2"].category_source == "default"
    assert rows[f"{TEAM}/t3"].category is EventCategory.UNIVERSITY
    await db_session.refresh(integration)
    assert integration.settings["calendar_categories"] == {}


async def test_set_calendar_category_requires_connection(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    with pytest.raises(IntegrationNotConnectedError):
        await service(db_session, settings, user).set_calendar_category(
            "primary", EventCategory.WORK
        )


# --- read queries ---------------------------------------------------------------------------------


async def add_event(
    session: AsyncSession,
    user: User,
    title: str,
    start: datetime,
    end: datetime,
    **extra: Any,
) -> CalendarEvent:
    row = CalendarEvent(user_id=user.id, title=title, starts_at=start, ends_at=end, **extra)
    session.add(row)
    await session.commit()
    return row


def at(hour: int, minute: int = 0, day: int = 22) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


async def test_events_between_upcoming_and_get_event(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    before = await add_event(db_session, user, "Before", at(1), at(2))
    spanning = await add_event(db_session, user, "Spanning", at(5), at(8))
    manual = await add_event(db_session, user, "Manual", at(9), at(10))
    work = await add_event(
        db_session,
        user,
        "Work",
        at(11),
        at(12),
        source=DataSource.GOOGLE_CALENDAR,
        external_id="primary/w",
        category=EventCategory.WORK,
        category_source="keyword",
        calendar_id="primary",
    )
    await add_event(db_session, user, "Far", at(9, day=31), at(10, day=31))

    svc = service(db_session, settings, user)
    window = await svc.events_between(at(6), at(12))
    assert [e.title for e in window] == ["Spanning", "Manual", "Work"]
    assert window[1].source == "manual"
    assert window[2].source == "google_calendar"
    assert [e.id for e in await svc.events_between(at(0), at(23), category=EventCategory.WORK)] == [
        work.id
    ]
    assert len(await svc.events_between(at(0), at(23), limit=2)) == 2

    upcoming = await svc.upcoming(days=1)
    assert [e.id for e in upcoming] == [spanning.id, manual.id, work.id]
    assert before.id not in {e.id for e in await svc.upcoming(days=30)}

    item = await svc.get_event(work.id)
    assert item.title == "Work"
    assert item.category is EventCategory.WORK
    assert item.starts_at == at(11)
    with pytest.raises(NotFoundError):
        await svc.get_event(uuid.uuid4())


async def test_user_isolation(
    db_session: AsyncSession, settings: Settings, user: User, integration: Integration
) -> None:
    other = await make_user(db_session)
    await connect_google(db_session, other, settings)
    theirs = await add_event(
        db_session,
        other,
        "Their meeting",
        at(9),
        at(10),
        source=DataSource.GOOGLE_CALENDAR,
        external_id="primary/e1",
        calendar_id="primary",
    )
    await add_event(db_session, other, "Their overlap", at(9, 30), at(10, 30))

    # Same Google external id for this user: a separate row, theirs untouched.
    http = FakeHttp()
    http.add("GET", LIST_URL, json={"items": [cal_entry("primary", primary=True)]})
    http.add(
        "GET",
        events_url("primary"),
        json=page(
            [timed("e1", "Mine", "2026-12-22T09:00:00Z", "2026-12-22T10:00:00Z")],
            cursor="s",
        ),
    )
    result = (await run_sync(db_session, settings, user, http))[0]
    assert len(result.new_item_ids) == 1

    svc = service(db_session, settings, user)
    assert [e.title for e in await svc.events_between(at(0), at(23))] == ["Mine"]
    assert await svc.conflicts(at(0), at(23)) == []
    with pytest.raises(NotFoundError):
        await svc.get_event(theirs.id)
    assert await svc.set_calendar_category("primary", EventCategory.PERSONAL) == 1
    await db_session.refresh(theirs)
    assert theirs.title == "Their meeting"
    assert theirs.category is EventCategory.OTHER


async def test_conflicts(db_session: AsyncSession, settings: Settings, user: User) -> None:
    a = await add_event(db_session, user, "A", at(9), at(10))
    b = await add_event(db_session, user, "B", at(9, 30), at(11))
    c = await add_event(db_session, user, "C", at(10, 45), at(11, 15))
    await add_event(db_session, user, "Adjacent", at(11, 15), at(12))  # touches C only
    await add_event(db_session, user, "All day", at(0), at(0, day=23), is_all_day=True)
    await add_event(db_session, user, "Cancelled", at(9), at(12), status="cancelled")

    conflicts = await service(db_session, settings, user).conflicts(at(0), at(23, 59))

    pairs = {(x.first.id, x.second.id): x.overlap_minutes for x in conflicts}
    assert pairs == {(a.id, b.id): 30, (b.id, c.id): 15}


# --- failures, leases and budgets ----------------------------------------------------------------


async def test_lease_held_is_skipped(
    db_session: AsyncSession, settings: Settings, user: User, integration: Integration
) -> None:
    held = await SyncStateRepository(db_session, fixed_now).acquire(integration, "calendar:primary")
    assert held is not None
    http = FakeHttp()
    http.add("GET", LIST_URL, json={"items": [cal_entry("primary", primary=True)]})

    result = (await run_sync(db_session, settings, user, http))[0]

    assert result.outcome == "skipped"
    assert result.error_code == "sync_in_progress"
    assert not http.calls("GET", "/events")


async def test_rate_limit_records_retry_after(
    db_session: AsyncSession, settings: Settings, user: User, integration: Integration
) -> None:
    http = FakeHttp()
    http.add("GET", LIST_URL, json={"items": [cal_entry("primary", primary=True)]})
    http.add(
        "GET",
        events_url("primary"),
        status=429,
        headers={"Retry-After": "120"},
        json={"error": {"code": 429, "errors": [{"reason": "rateLimitExceeded"}]}},
    )

    result = (await run_sync(db_session, settings, user, http))[0]

    assert result.outcome == "failed"
    assert result.error_code == "external_rate_limited"
    assert result.retry_after_seconds == 120
    state = await sync_state(db_session, integration, "calendar:primary")
    assert utc(state.retry_after) == FIXED_NOW + timedelta(seconds=120)
    assert state.consecutive_failures == 1
    assert state.lease_expires_at is None
    assert state.last_error.startswith("external_rate_limited")

    # While retry_after is in the future the calendar is skipped without calling Google.
    again = (await run_sync(db_session, settings, user, http))[0]
    assert again.outcome == "skipped"
    assert again.error_code == "external_rate_limited"
    assert again.retry_after_seconds == 120
    assert len(http.calls("GET", "/events")) == 1


async def test_server_error_is_a_failed_result(
    db_session: AsyncSession, settings: Settings, user: User, integration: Integration
) -> None:
    http = FakeHttp()
    http.add("GET", LIST_URL, json={"items": [cal_entry("primary", primary=True), cal_entry(TEAM)]})
    http.add("GET", events_url("primary"), status=500, json={"error": "boom"})
    http.add("GET", events_url(TEAM), json=page([], cursor="ok"))

    results = await run_sync(db_session, settings, user, http)

    assert [(r.outcome, r.error_code) for r in results] == [
        ("failed", "external_service_error"),
        ("succeeded", None),
    ]
    state = await sync_state(db_session, integration, "calendar:primary")
    assert state.consecutive_failures == 1
    assert state.lease_expires_at is None
    assert state.cursor is None
    assert_no_secrets(state.last_error, results)


async def test_calendar_list_failure_is_a_failed_result(
    db_session: AsyncSession, settings: Settings, user: User, integration: Integration
) -> None:
    http = FakeHttp()
    http.add("GET", LIST_URL, status=503, json={})
    results = await run_sync(db_session, settings, user, http)
    assert [(r.resource, r.outcome, r.error_code) for r in results] == [
        ("calendar", "failed", "external_service_error")
    ]


async def test_missing_calendar_scope_is_a_failed_result(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    await connect_google(db_session, user, settings, services=("gmail",))
    http = FakeHttp()
    results = await run_sync(db_session, settings, user, http)
    assert results[0].error_code == "insufficient_scope"
    assert http.requests == []


@pytest.fixture
def fake_clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[float]]:
    readings: list[float] = []

    def monotonic() -> float:
        return readings.pop(0) if len(readings) > 1 else readings[0]

    monkeypatch.setattr(calendar_module, "time", SimpleNamespace(monotonic=monotonic))
    yield readings


async def test_deadline_exhausted_skips_remaining_calendars(
    db_session: AsyncSession,
    settings: Settings,
    user: User,
    integration: Integration,
    fake_clock: list[float],
) -> None:
    fake_clock.extend([0.0, 200.0])
    http = FakeHttp()
    http.add(
        "GET",
        LIST_URL,
        json={"items": [cal_entry("primary", primary=True), cal_entry(TEAM), cal_entry("x")]},
    )
    http.add("GET", events_url("primary"), json=page([], cursor="s"))

    results = await run_sync(db_session, settings, user, http, deadline=100.0)

    assert [(r.resource, r.outcome) for r in results] == [
        ("calendar:primary", "succeeded"),
        (f"calendar:{TEAM}", "skipped"),
        ("calendar:x", "skipped"),
    ]
    assert results[1].error_code == "deadline_exceeded"
    assert len(http.calls("GET", "/events")) == 1


async def test_deadline_mid_pagination_is_partial_and_keeps_cursor(
    db_session: AsyncSession,
    settings: Settings,
    user: User,
    integration: Integration,
    fake_clock: list[float],
) -> None:
    fake_clock.extend([0.0, 200.0])
    http = FakeHttp()
    http.add("GET", LIST_URL, json={"items": [cal_entry("primary", primary=True)]})
    http.add(
        "GET",
        events_url("primary"),
        json=page(
            [timed("e1", "A", "2026-12-22T09:00:00Z", "2026-12-22T10:00:00Z")], next_page="p2"
        ),
    )

    result = (await run_sync(db_session, settings, user, http, deadline=100.0))[0]

    assert result.outcome == "partial"
    assert result.items_upserted == 1
    assert len(http.calls("GET", "/events")) == 1
    state = await sync_state(db_session, integration, "calendar:primary")
    assert state.cursor is None
    assert state.lease_expires_at is None
    assert "primary/e1" in await stored(db_session, user)


async def test_reauthorization_stops_remaining_calendars(
    db_session: AsyncSession, settings: Settings, user: User, integration: Integration
) -> None:
    http = FakeHttp()
    http.add("GET", LIST_URL, json={"items": [cal_entry("primary", primary=True), cal_entry(TEAM)]})
    http.add("GET", events_url("primary"), status=401, json={})
    http.add(
        "POST",
        "https://oauth2.googleapis.com/token",
        status=400,
        json={"error": "invalid_grant"},
    )

    results = await run_sync(db_session, settings, user, http)

    assert [(r.outcome, r.error_code) for r in results] == [
        ("failed", "reauthorization_required"),
        ("failed", "reauthorization_required"),
    ]
    assert not http.calls("GET", f"/calendars/{TEAM}/")
    # The token endpoint is asked once; the dead token is not retried for the next calendar.
    assert len(http.calls("POST", "/token")) == 1
    assert_no_secrets(results, [str(r) for r in http.requests if r.method == "GET"])


def _two_pages(http: FakeHttp) -> None:
    http.add("GET", LIST_URL, json={"items": [cal_entry("primary", primary=True)]})
    http.add(
        "GET",
        events_url("primary"),
        json=page(
            [timed("e1", "A", "2026-12-22T09:00:00Z", "2026-12-22T10:00:00Z")], next_page="p2"
        ),
    )
    http.add(
        "GET",
        events_url("primary"),
        json=page(
            [timed("e2", "B", "2026-12-22T11:00:00Z", "2026-12-22T12:00:00Z")], cursor="tok-1"
        ),
    )


async def test_lease_is_renewed_between_pages(
    db_session: AsyncSession,
    settings: Settings,
    user: User,
    integration: Integration,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    renewals: list[float] = []
    original = SyncStateRepository.renew

    async def counting(
        self: SyncStateRepository, state: IntegrationSyncState, *, lease_seconds: float
    ) -> bool:
        renewals.append(lease_seconds)
        return await original(self, state, lease_seconds=lease_seconds)

    monkeypatch.setattr(SyncStateRepository, "renew", counting)
    http = FakeHttp()
    _two_pages(http)
    (result,) = await run_sync(db_session, settings, user, http)
    assert result.outcome == "succeeded"
    assert len(renewals) == 1
    state = await sync_state(db_session, integration, "calendar:primary")
    assert state.cursor == "tok-1" and state.lease_expires_at is None


async def test_lost_lease_stops_without_writing_the_state(
    db_session: AsyncSession,
    settings: Settings,
    user: User,
    integration: Integration,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def lost(
        self: SyncStateRepository, state: IntegrationSyncState, *, lease_seconds: float
    ) -> bool:
        return False

    monkeypatch.setattr(SyncStateRepository, "renew", lost)
    http = FakeHttp()
    _two_pages(http)
    (result,) = await run_sync(db_session, settings, user, http)
    assert (result.outcome, result.error_code) == ("partial", "lease_lost")
    assert result.items_upserted == 1
    assert len(http.calls("GET", "/events")) == 1
    assert "primary/e1" in await stored(db_session, user)  # the applied page is kept
    state = await sync_state(db_session, integration, "calendar:primary")
    assert state.cursor is None and state.last_success_at is None and state.last_error is None
    assert state.lease_expires_at is not None


async def test_unexpected_error_is_a_failed_result_and_releases_the_lease(
    db_session: AsyncSession, settings: Settings, user: User, integration: Integration
) -> None:
    def explode(_request: Any) -> Any:
        raise RuntimeError("unexpected")

    http = FakeHttp()
    http.add("GET", LIST_URL, json={"items": [cal_entry("primary", primary=True), cal_entry(TEAM)]})
    http.add("GET", events_url("primary"), handler=explode)
    http.add("GET", events_url(TEAM), json=page([], cursor="ok"))

    results = await run_sync(db_session, settings, user, http)

    assert [(r.outcome, r.error_code) for r in results] == [
        ("failed", "internal_error"),
        ("succeeded", None),
    ]
    state = await sync_state(db_session, integration, "calendar:primary")
    assert state.lease_expires_at is None and state.last_error == "internal_error"
    assert "unexpected" not in str(results)


async def test_cancellation_mid_sync_releases_the_lease_and_propagates(
    db_session: AsyncSession, settings: Settings, user: User, integration: Integration
) -> None:
    def cancel(_request: Any) -> Any:
        raise asyncio.CancelledError

    http = FakeHttp()
    _two_pages(http)
    http.routes[-1].responses = [http.routes[-1].responses[0], cancel]
    with pytest.raises(asyncio.CancelledError):
        await run_sync(db_session, settings, user, http)
    state = await sync_state(db_session, integration, "calendar:primary")
    assert state.lease_expires_at is None
    assert state.cursor is None and state.last_success_at is None
    # The lease is free: the next run starts at once and completes.
    http = FakeHttp()
    _two_pages(http)
    (result,) = await run_sync(db_session, settings, user, http)
    assert result.outcome == "succeeded"

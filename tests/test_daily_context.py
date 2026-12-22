"""Unified daily context, relations and source freshness (SQLite and, with
$TEST_DATABASE_URL, PostgreSQL). Weather goes through FakeHttp or a stub; no network."""

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.integrations.context.daily import (
    DailyContextService,
    freshness_of,
    relate,
    source_statuses,
)
from app.integrations.errors import ExternalServiceError, InvalidLocationError
from app.integrations.types import (
    AnnouncementItem,
    AssignmentItem,
    CalendarEventItem,
    EmailItem,
    WeatherDay,
    WeatherLocation,
    WeatherReport,
)
from app.integrations.weather.service import FORECAST_URL, WeatherService
from app.models import (
    EventCategory,
    ExternalRecordType,
    IntegrationStatus,
    IntegrationSyncState,
    User,
    UserProfile,
)
from tests.fakes import FIXED_NOW, fixed_now, make_user
from tests.google_fakes import FakeHttp, connect_google, google_settings, use_weather
from tests.test_deadlines import (
    add_coursework,
    add_email,
    add_event,
    add_record,
    local,
)

TODAY = date(2026, 12, 22)


class StubWeather(WeatherService):
    """Returns a canned report (or raises) without any HTTP."""

    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        *,
        rain: int | None = 10,
        error: Exception | None = None,
        stale: bool = False,
    ) -> None:
        super().__init__(session, settings, now=fixed_now)
        self.rain = rain
        self.error = error
        self.stale = stale
        self.calls: list[int] = []

    async def forecast(self, *, location: str | None = None, days: int = 7) -> WeatherReport:
        self.calls.append(days)
        if self.error is not None:
            raise self.error
        return WeatherReport(
            location=WeatherLocation(
                name="Dhaka", latitude=23.81, longitude=90.41, timezone="Asia/Dhaka"
            ),
            daily=[
                WeatherDay(date=TODAY + timedelta(days=i), precipitation_probability_max=self.rain)
                for i in range(days)
            ],
            fetched_at=FIXED_NOW,
            stale=self.stale,
        )


@pytest.fixture
def settings() -> Settings:
    return google_settings()


@pytest.fixture
async def user(db_session: AsyncSession) -> User:
    return await make_user(db_session)


def daily(
    session: AsyncSession, settings: Settings, user: User, **weather: Any
) -> DailyContextService:
    return DailyContextService(
        session,
        settings,
        user.id,
        now=fixed_now,
        weather=StubWeather(session, settings, **weather),
    )


# --- day boundaries ----------------------------------------------------------------------------


async def test_events_use_local_day_boundaries(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    await add_event(
        db_session,
        user,
        "late-yesterday",
        "Late yesterday",
        local(2026, 12, 21, 23, 0),
        ends_at=local(2026, 12, 21, 23, 45),
    )
    early = await add_event(db_session, user, "early", "Early today", local(2026, 12, 22, 0, 15))
    overnight = await add_event(
        db_session,
        user,
        "overnight",
        "Overnight",
        local(2026, 12, 21, 23, 0),
        ends_at=local(2026, 12, 22, 1, 0),
    )
    late = await add_event(
        db_session,
        user,
        "late",
        "Late today",
        local(2026, 12, 22, 23, 30),
        ends_at=local(2026, 12, 22, 23, 59),
    )
    await add_event(db_session, user, "tomorrow", "Tomorrow", local(2026, 12, 23, 0, 30))
    await add_event(
        db_session, user, "cancelled", "Cancelled", local(2026, 12, 22, 10, 0), status="cancelled"
    )

    context = await daily(db_session, settings, user).build()

    assert context.date == TODAY
    assert context.timezone == "Asia/Dhaka"
    # "Early today" starts on Dec 21 in UTC but on Dec 22 in Dhaka
    assert [e.id for e in context.events] == [overnight.id, early.id, late.id]
    assert all(e.starts_at.tzinfo is not None for e in context.events)
    tomorrow = await daily(db_session, settings, user).build(TODAY + timedelta(days=1))
    assert [e.title for e in tomorrow.events] == ["Tomorrow"]


async def test_profile_timezone_changes_the_day(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    db_session.add(UserProfile(user_id=user.id, timezone="UTC"))
    await db_session.commit()
    await add_event(db_session, user, "early", "Early Dhaka", local(2026, 12, 22, 0, 15))
    context = await daily(db_session, settings, user).build()
    assert context.timezone == "UTC"
    assert context.events == []  # 2026-12-21 18:15 UTC


async def test_deadlines_overdue_and_conflicts(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    from app.integrations.context.deadlines import DeadlineService

    await add_coursework(
        db_session, user, "cw-today", "Due today", due_at=local(2026, 12, 22, 20, 0)
    )
    await add_coursework(
        db_session, user, "cw-tomorrow", "Due tomorrow", due_at=local(2026, 12, 23, 9, 0)
    )
    await add_coursework(
        db_session, user, "cw-later", "Due later", due_at=local(2026, 12, 26, 9, 0)
    )
    await add_coursework(
        db_session, user, "cw-late", "Late work", due_at=FIXED_NOW - timedelta(days=2)
    )
    await add_coursework(
        db_session,
        user,
        "cw-late-done",
        "Done",
        due_at=FIXED_NOW - timedelta(days=2),
        submission_state="TURNED_IN",
    )
    await DeadlineService(db_session, settings, user.id, now=fixed_now).refresh()
    await add_event(
        db_session,
        user,
        "a",
        "Meeting A",
        local(2026, 12, 22, 14, 0),
        ends_at=local(2026, 12, 22, 15, 0),
    )
    await add_event(
        db_session,
        user,
        "b",
        "Meeting B",
        local(2026, 12, 22, 14, 30),
        ends_at=local(2026, 12, 22, 15, 30),
    )

    context = await daily(db_session, settings, user).build()

    assert [d.title for d in context.deadlines] == ["Due today", "Due tomorrow"]
    assert [a.title for a in context.overdue_assignments] == ["Late work"]
    assert context.overdue_assignments[0].state == "overdue"
    assert len(context.conflicts) == 1
    assert context.conflicts[0].overlap_minutes == 30
    assert "1 overdue assignment" in context.notes
    assert any("Meeting A" in n and "Meeting B" in n for n in context.notes)


# --- examples --------------------------------------------------------------------------------


async def test_example_a_class_coursework_and_email_are_related(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    await add_record(
        db_session,
        user,
        ExternalRecordType.COURSE,
        "course-1",
        "CSE 101 - Introduction to Programming",
        data={"section": "Section A"},
    )
    lecture = await add_event(
        db_session,
        user,
        "lec",
        "CSE 101 Lecture",
        local(2026, 12, 22, 10, 0),
        category=EventCategory.UNIVERSITY,
        category_source="keyword",
    )
    coursework = await add_coursework(
        db_session,
        user,
        "cw-1",
        "Problem set 4",
        course="CSE 101 - Introduction to Programming",
        due_at=local(2026, 12, 24, 23, 59),
    )
    await add_email(
        db_session,
        user,
        "m1",
        "CSE101: quiz moved to Thursday",
        important=True,
    )
    await add_email(db_session, user, "m2", "Newsletter", important=False)
    await add_record(
        db_session,
        user,
        ExternalRecordType.ANNOUNCEMENT,
        "ann-1",
        "Bring laptops",
        summary="Bring laptops",
        parent="course-1",
        occurs_at=FIXED_NOW - timedelta(hours=3),
        data={"course_name": "CSE 101 - Introduction to Programming"},
    )

    context = await daily(db_session, settings, user).build()

    assert [m.message_id for m in context.important_emails] == ["m1"]
    assert [a.external_id for a in context.new_announcements] == ["ann-1"]
    [group] = context.related
    assert group.key == "cse 101"
    assert group.label == "CSE 101"
    assert group.event_ids == [lecture.id]
    assert group.assignment_ids == [coursework.id]
    assert group.email_message_ids == ["m1"]
    assert len(group.announcement_ids) == 1
    assert "event title" in group.reason and "email" in group.reason


async def test_example_b_work_meeting_and_important_email(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    meeting = await add_event(
        db_session,
        user,
        "m",
        "Client meeting",
        local(2026, 12, 22, 15, 0),
        category=EventCategory.WORK,
        category_source="keyword",
    )
    await add_email(
        db_session, user, "e1", "Contract review needed", important=True, needs_response=True
    )
    await add_email(
        db_session,
        user,
        "e-old",
        "Old important",
        important=True,
        received_at=FIXED_NOW - timedelta(days=5),
    )

    context = await daily(db_session, settings, user).build()

    assert [e.id for e in context.events] == [meeting.id]
    assert context.events[0].category == EventCategory.WORK
    assert [m.message_id for m in context.important_emails] == ["e1"]
    email = context.important_emails[0]
    assert email.is_important and email.needs_response
    assert email.sender == "Teacher <teacher@example.edu>"
    assert context.related == []


async def test_example_c_rain_note_from_open_meteo(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    body = {
        "latitude": 23.81,
        "longitude": 90.41,
        "timezone": "Asia/Dhaka",
        "current": {"time": "2026-12-22T12:30", "temperature_2m": 24.0, "weather_code": 61},
        "daily": {
            "time": ["2026-12-22"],
            "weather_code": [61],
            "temperature_2m_max": [26.0],
            "temperature_2m_min": [15.0],
            "precipitation_probability_max": [80],
            "precipitation_sum": [3.4],
            "sunrise": ["2026-12-22T06:36"],
            "sunset": ["2026-12-22T17:17"],
        },
    }
    http = FakeHttp().add("GET", FORECAST_URL, json=body)
    service = DailyContextService(db_session, settings, user.id, now=fixed_now)
    with use_weather(http):
        context = await service.build()
    assert context.weather is not None
    assert context.weather.daily[0].precipitation_probability_max == 80
    assert "High chance of rain (80%) — take an umbrella" in context.notes
    assert len(http.requests) == 1


async def test_low_rain_has_no_note(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    context = await daily(db_session, settings, user, rain=30).build()
    assert context.weather is not None
    assert not any("rain" in n for n in context.notes)


async def test_weather_failure_gives_none_and_a_note(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    context = await daily(
        db_session, settings, user, error=ExternalServiceError("Open-Meteo unavailable")
    ).build()
    assert context.weather is None
    assert "Weather is unavailable right now" in context.notes

    http = FakeHttp().add("GET", FORECAST_URL, status=500, json={"error": True})
    with use_weather(http):
        context = await DailyContextService(db_session, settings, user.id, now=fixed_now).build()
    assert context.weather is None
    assert "Weather is unavailable right now" in context.notes


async def test_missing_weather_location_note(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    context = await daily(
        db_session, settings, user, error=InvalidLocationError("No weather location configured")
    ).build()
    assert context.weather is None
    assert "Weather unavailable: no location configured" in context.notes


async def test_weather_days_requested_for_future_day(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    stub = StubWeather(db_session, settings)
    service = DailyContextService(db_session, settings, user.id, now=fixed_now, weather=stub)
    await service.build(TODAY + timedelta(days=2))
    assert stub.calls == [3]
    context = await service.build(TODAY + timedelta(days=40))
    assert context.weather is None and stub.calls == [3]


# --- sources ---------------------------------------------------------------------------------


def by_source(statuses: list[Any]) -> dict[str, Any]:
    return {s.source: s for s in statuses}


async def test_sources_not_connected(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    statuses = by_source(await source_statuses(db_session, settings, user.id, FIXED_NOW))
    assert [statuses[s].freshness for s in ("google_calendar", "google_classroom", "gmail")] == [
        "not_connected"
    ] * 3
    assert statuses["open_meteo"].freshness == "fresh"
    no_location = google_settings(weather_default_location=None)
    statuses = by_source(await source_statuses(db_session, no_location, user.id, FIXED_NOW))
    assert statuses["open_meteo"].freshness == "not_connected"
    context = await daily(db_session, settings, user).build()
    assert "Google is not connected" in context.notes


async def test_sources_missing_scope_and_never_synced(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    await connect_google(db_session, user, settings, services=["calendar"])
    statuses = by_source(await source_statuses(db_session, settings, user.id, FIXED_NOW))
    assert statuses["google_calendar"].freshness == "never_synced"
    assert statuses["google_classroom"].freshness == "missing_scope"
    assert statuses["gmail"].freshness == "missing_scope"


async def test_sources_fresh_stale_error(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    integration = await connect_google(db_session, user, settings)
    for resource, success, error in [
        ("calendar:primary", FIXED_NOW - timedelta(minutes=5), None),
        ("calendar:work", FIXED_NOW - timedelta(minutes=10), None),
        ("classroom", FIXED_NOW - timedelta(hours=2), None),
        ("gmail", FIXED_NOW - timedelta(minutes=1), "external_service_error: upstream 503"),
    ]:
        db_session.add(
            IntegrationSyncState(
                integration_id=integration.id,
                user_id=user.id,
                resource=resource,
                last_success_at=success,
                last_error=error,
            )
        )
    await db_session.commit()

    statuses = by_source(await source_statuses(db_session, settings, user.id, FIXED_NOW))
    assert statuses["google_calendar"].freshness == "fresh"
    assert statuses["google_calendar"].last_success_at == FIXED_NOW - timedelta(minutes=10)
    assert statuses["google_classroom"].freshness == "stale"
    assert statuses["gmail"].freshness == "error"
    assert statuses["gmail"].error_code == "external_service_error"

    context = await daily(db_session, settings, user).build()
    assert "Google Classroom data may be out of date" in context.notes
    assert "Gmail sync failed (external_service_error)" in context.notes

    integration.status = IntegrationStatus.ERROR
    integration.last_error = "reauthorization_required"
    await db_session.commit()
    statuses = by_source(await source_statuses(db_session, settings, user.id, FIXED_NOW))
    assert statuses["google_calendar"].freshness == "error"
    assert statuses["google_calendar"].error_code == "reauthorization_required"


async def test_context_is_scoped_to_user(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    other = await make_user(db_session)
    await add_event(db_session, other, "x", "Their event", local(2026, 12, 22, 10, 0))
    await add_email(db_session, other, "m", "Their email", important=True)
    await add_coursework(
        db_session, other, "cw", "Their late work", due_at=FIXED_NOW - timedelta(days=1)
    )
    context = await daily(db_session, settings, user).build()
    assert context.events == [] and context.important_emails == []
    assert context.overdue_assignments == []


# --- relate (pure) ---------------------------------------------------------------------------


def _event(title: str) -> CalendarEventItem:
    return CalendarEventItem(
        id=uuid.uuid4(), title=title, starts_at=FIXED_NOW, ends_at=FIXED_NOW + timedelta(hours=1)
    )


def _assignment(course: str) -> AssignmentItem:
    return AssignmentItem(
        id=uuid.uuid4(),
        external_id="a",
        course_external_id="c",
        course_name=course,
        title="Homework",
        state="upcoming",
    )


def _email(subject: str, snippet: str = "") -> EmailItem:
    return EmailItem(message_id=uuid.uuid4().hex, subject=subject, snippet=snippet)


def test_relate_matches_course_codes_flexibly() -> None:
    events = [_event("cse-101 lab"), _event("CSE 1010 seminar"), _event("Lunch")]
    emails = [_email("Re: notes", "for CSE101 tomorrow"), _email("CSE 102 results")]
    groups = relate(
        course_names=["CSE 101", "cse101"],  # same key, de-duplicated
        events=events,
        assignments=[_assignment("CSE 101")],
        announcements=[],
        emails=emails,
    )
    [group] = groups
    assert group.event_ids == [events[0].id]
    assert group.email_message_ids == [emails[0].message_id]
    assert len(group.assignment_ids) == 1


def test_relate_needs_two_kinds_and_handles_plain_names() -> None:
    assert (
        relate(
            course_names=["CSE 101"],
            events=[_event("CSE 101 Lecture")],
            assignments=[],
            announcements=[],
            emails=[],
        )
        == []
    )
    announcement = AnnouncementItem(
        id=uuid.uuid4(),
        external_id="x",
        course_external_id="c",
        course_name="Data Structures",
        text="Exam room changed",
    )
    groups = relate(
        course_names=["Data Structures", ""],
        events=[_event("Data structures tutorial")],
        assignments=[],
        announcements=[announcement],
        emails=[],
    )
    assert [g.key for g in groups] == ["data structures"]
    assert groups[0].announcement_ids == [announcement.id]


def test_day_window_is_dhaka_midnight() -> None:
    # sanity check of the helper used above: Dhaka midnight is 18:00 UTC the day before
    assert local(2026, 12, 22, 0, 0) == datetime(2026, 12, 21, 18, 0, tzinfo=UTC)


def _state(**values: Any) -> IntegrationSyncState:
    return IntegrationSyncState(
        integration_id=uuid.uuid4(), user_id=uuid.uuid4(), resource="classroom", **values
    )


def test_partial_run_codes_are_not_errors() -> None:
    stale_minutes = 30
    partial = _state(last_success_at=FIXED_NOW, last_error="budget_exhausted")
    assert freshness_of([partial], FIXED_NOW + timedelta(minutes=1), stale_minutes) == (
        "fresh",
        FIXED_NOW,
        "budget_exhausted",
    )
    assert freshness_of([partial], FIXED_NOW + timedelta(minutes=31), stale_minutes) == (
        "stale",
        FIXED_NOW,
        "budget_exhausted",
    )
    # A real failure (even after an earlier success) is still an error.
    failed = _state(last_success_at=FIXED_NOW, last_error="external_service_error: boom")
    assert freshness_of([failed], FIXED_NOW, stale_minutes)[0] == "error"
    # An informational code without any success is not "fresh" either.
    never = _state(last_error="budget_exhausted")
    assert freshness_of([never], FIXED_NOW, stale_minutes)[0] == "error"

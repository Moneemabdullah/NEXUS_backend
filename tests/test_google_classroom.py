"""Google Classroom sync and read queries (SQLite and, with $TEST_DATABASE_URL, PostgreSQL).

Every Google request goes through ``FakeHttp``; nothing reaches the network."""

import asyncio
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

import app.integrations.google.classroom as classroom_module
from app.core.config import Settings
from app.integrations.google.classroom import (
    CLASSROOM_API,
    ClassroomService,
    _course_record,
    assignment_state,
    due_from_classroom,
    resume_order,
)
from app.integrations.google.http import GOOGLE_TOKEN_URL, GoogleApiClient
from app.integrations.sync_state import SyncStateRepository
from app.integrations.types import MAX_DESCRIPTION_CHARS, SyncResult
from app.models import (
    DataSource,
    ExternalRecord,
    ExternalRecordType,
    Integration,
    IntegrationSyncState,
    User,
)
from app.utils.time import ensure_aware
from tests.fakes import FIXED_NOW, make_user
from tests.google_fakes import FakeHttp, connect_google, google_settings, use_google

DHAKA_OFFSET = timedelta(hours=6)
TOKEN_EXPIRY = FIXED_NOW + timedelta(days=30)  # no refresh while the test clock advances


@dataclass
class Clock:
    value: datetime = FIXED_NOW

    def __call__(self) -> datetime:
        return self.value

    def advance(self, **kwargs: float) -> None:
        self.value = self.value + timedelta(**kwargs)


# --- payload builders ---------------------------------------------------------------------


def course(course_id: str, name: str) -> dict[str, Any]:
    return {
        "id": course_id,
        "name": name,
        "section": "Section A",
        "room": "R-101",
        "descriptionHeading": f"{name} heading",
        "description": f"About {name}",
        "courseState": "ACTIVE",
        "alternateLink": f"https://classroom.google.com/c/{course_id}",
        "updateTime": "2026-12-01T00:00:00Z",
    }


def work(
    work_id: str,
    title: str,
    *,
    due: tuple[int, int, int] | None = None,
    due_time: dict[str, int] | None = None,
    description: str | None = None,
    updated: str = "2026-12-10T00:00:00Z",
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": work_id,
        "title": title,
        "state": "PUBLISHED",
        "workType": "ASSIGNMENT",
        "maxPoints": 100,
        "alternateLink": f"https://classroom.google.com/w/{work_id}",
        "creationTime": "2026-12-01T00:00:00Z",
        "updateTime": updated,
    }
    if description is not None:
        item["description"] = description
    if due is not None:
        item["dueDate"] = {"year": due[0], "month": due[1], "day": due[2]}
    if due_time is not None:
        item["dueTime"] = due_time
    return item


def submission(work_id: str, state: str) -> dict[str, Any]:
    return {"id": f"sub-{work_id}", "courseWorkId": work_id, "state": state}


def announcement(
    ann_id: str, text: str, created: str, updated: str | None = None
) -> dict[str, Any]:
    return {
        "id": ann_id,
        "text": text,
        "state": "PUBLISHED",
        "alternateLink": f"https://classroom.google.com/a/{ann_id}",
        "creationTime": created,
        "updateTime": updated or created,
    }


@dataclass
class CourseData:
    course: dict[str, Any]
    works: list[dict[str, Any]] = field(default_factory=list)
    submissions: list[dict[str, Any]] = field(default_factory=list)
    announcements: list[dict[str, Any]] = field(default_factory=list)


def build_http(*courses: CourseData) -> FakeHttp:
    http = FakeHttp()
    http.add("GET", CLASSROOM_API + "/courses", json={"courses": [c.course for c in courses]})
    for data in courses:
        base = f"{CLASSROOM_API}/courses/{data.course['id']}"
        http.add("GET", base + "/courseWork", json={"courseWork": data.works})
        http.add(
            "GET",
            base + "/courseWork/-/studentSubmissions",
            json={"studentSubmissions": data.submissions},
        )
        http.add("GET", base + "/announcements", json={"announcements": data.announcements})
    return http


def math_course() -> CourseData:
    return CourseData(
        course=course("c1", "Mathematics"),
        works=[
            work("w1", "Lab report", due=(2026, 12, 20), due_time={"hours": 10}),
            work("w2", "Essay", due=(2026, 12, 25), description="Write 2 pages."),
            work("w3", "Reading"),
            work("w4", "Quiz", due=(2026, 12, 21)),
            work("w5", "Project", due=(2026, 12, 30), due_time={"hours": 5, "minutes": 15}),
        ],
        submissions=[
            submission("w1", "NEW"),
            submission("w2", "CREATED"),
            submission("w4", "TURNED_IN"),
            submission("w5", "RECLAIMED_BY_STUDENT"),
        ],
        announcements=[
            announcement("a2", "Exam moved\nDetails follow", "2026-12-22T05:00:00Z"),
            announcement("a1", "Welcome to the course", "2026-12-21T09:00:00Z"),
        ],
    )


def physics_course() -> CourseData:
    return CourseData(
        course=course("c2", "Physics"),
        works=[work("p1", "Problem set", due=(2026, 12, 23), due_time={"hours": 12})],
        submissions=[submission("p1", "NEW")],
        announcements=[announcement("pa1", "Bring calculators", "2026-12-20T08:00:00Z")],
    )


# --- harness ------------------------------------------------------------------------------


@dataclass
class Env:
    session: AsyncSession
    settings: Settings
    user: User
    integration: Integration
    clock: Clock

    def service(self) -> ClassroomService:
        return ClassroomService(self.session, self.settings, self.user.id, now=self.clock)

    async def sync(self, http: FakeHttp, *, budget: float = 30.0) -> SyncResult:
        with use_google(http):
            async with GoogleApiClient(
                self.session, self.settings, self.user.id, now=self.clock
            ) as client:
                results = await self.service().sync(client, deadline=time.monotonic() + budget)
        assert len(results) == 1
        assert_only_get(http)
        return results[0]


async def make_env(session: AsyncSession, **settings: Any) -> Env:
    cfg = google_settings(**settings)
    user = await make_user(session)
    integration = await connect_google(session, user, cfg, expires_at=TOKEN_EXPIRY)
    return Env(session, cfg, user, integration, Clock())


def assert_only_get(http: FakeHttp) -> None:
    assert http.requests, "expected Google requests"
    assert all(r.method == "GET" for r in http.requests)
    assert all(r.url.host == "classroom.googleapis.com" for r in http.requests)


async def record(env: Env, record_type: ExternalRecordType, external_id: str) -> ExternalRecord:
    row = await env.session.scalar(
        select(ExternalRecord)
        .where(
            ExternalRecord.user_id == env.user.id,
            ExternalRecord.record_type == record_type,
            ExternalRecord.external_id == external_id,
        )
        .execution_options(populate_existing=True)
    )
    assert row is not None
    return row


async def state_of(env: Env) -> IntegrationSyncState:
    state = await SyncStateRepository(env.session).get(env.integration.id, "classroom")
    assert state is not None
    return state


# --- pure helpers -------------------------------------------------------------------------


def test_assignment_state_rules() -> None:
    past = FIXED_NOW - timedelta(hours=1)
    future = FIXED_NOW + timedelta(hours=1)
    assert assignment_state(past, "TURNED_IN", FIXED_NOW) == "turned_in"
    assert assignment_state(None, "RETURNED", FIXED_NOW) == "turned_in"
    assert assignment_state(None, "NEW", FIXED_NOW) == "no_due_date"
    assert assignment_state(None, None, FIXED_NOW) == "no_due_date"
    assert assignment_state(past, "NEW", FIXED_NOW) == "overdue"
    assert assignment_state(past, "RECLAIMED_BY_STUDENT", FIXED_NOW) == "overdue"
    assert assignment_state(future, "CREATED", FIXED_NOW) == "upcoming"
    assert assignment_state(future.replace(tzinfo=None), None, FIXED_NOW) == "upcoming"


def test_due_date_conversion() -> None:
    from zoneinfo import ZoneInfo

    dhaka = ZoneInfo("Asia/Dhaka")
    exact, has_time = due_from_classroom(
        {"year": 2026, "month": 12, "day": 25}, {"hours": 18, "minutes": 30}, dhaka
    )
    assert exact == datetime(2026, 12, 25, 18, 30, tzinfo=UTC)
    assert has_time is True
    # An empty dueTime is midnight UTC (Google omits zero fields).
    midnight, has_time = due_from_classroom({"year": 2026, "month": 12, "day": 25}, {}, dhaka)
    assert midnight == datetime(2026, 12, 25, tzinfo=UTC) and has_time is True
    # Date only: 23:59 in Asia/Dhaka (+06:00) == 17:59 UTC.
    local, has_time = due_from_classroom({"year": 2026, "month": 12, "day": 25}, None, dhaka)
    assert local == datetime(2026, 12, 25, 17, 59, tzinfo=UTC)
    assert has_time is False
    assert due_from_classroom(None, None, dhaka) == (None, False)
    assert due_from_classroom({"year": 2026, "month": 2, "day": 31}, None, dhaka) == (None, False)


# --- sync ---------------------------------------------------------------------------------


async def test_courses_are_paginated_with_read_only_params(db_session: AsyncSession) -> None:
    env = await make_env(db_session)
    http = FakeHttp()
    http.add(
        "GET",
        CLASSROOM_API + "/courses",
        json={"courses": [course("c1", "Mathematics")], "nextPageToken": "page-2"},
    )
    http.add("GET", CLASSROOM_API + "/courses", json={"courses": [course("c2", "Physics")]})
    for cid in ("c1", "c2"):
        base = f"{CLASSROOM_API}/courses/{cid}"
        http.add("GET", base + "/courseWork", json={})
        http.add("GET", base + "/courseWork/-/studentSubmissions", json={})
        http.add("GET", base + "/announcements", json={})

    result = await env.sync(http)

    assert result.outcome == "succeeded"
    assert result.source == "google_classroom" and result.resource == "classroom"
    course_calls = [r for r in http.requests if r.url.path == "/v1/courses"]
    assert len(course_calls) == 2
    first, second = (FakeHttp.params(r) for r in course_calls)
    assert first["studentId"] == "me" and first["courseStates"] == "ACTIVE"
    assert first["pageSize"] == "100" and "pageToken" not in first
    assert second["pageToken"] == "page-2"
    subs = http.calls("GET", "/studentSubmissions")
    assert len(subs) == 2 and all(FakeHttp.params(r)["userId"] == "me" for r in subs)
    anns = http.calls("GET", "/announcements")
    assert FakeHttp.params(anns[0])["orderBy"] == "updateTime desc"

    courses = await env.service().courses()
    assert [(c.external_id, c.name) for c in courses] == [("c1", "Mathematics"), ("c2", "Physics")]
    math = courses[0]
    assert math.section == "Section A" and math.room == "R-101" and math.state == "ACTIVE"
    assert math.url == "https://classroom.google.com/c/c1"
    assert math.description == "About Mathematics"
    # New courses are not "new items" (only coursework and announcements are).
    assert result.new_item_ids == []


async def test_coursework_due_dates_and_states(db_session: AsyncSession) -> None:
    env = await make_env(db_session)
    result = await env.sync(build_http(math_course()))
    assert result.outcome == "succeeded"

    items = {a.external_id: a for a in await env.service().assignments()}
    assert set(items) == {"w1", "w2", "w3", "w4", "w5"}

    lab = items["w1"]
    assert lab.due_at == datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    assert lab.due_has_time is True
    assert lab.state == "overdue" and lab.submission_state == "NEW"
    assert lab.course_external_id == "c1" and lab.course_name == "Mathematics"
    assert lab.work_type == "ASSIGNMENT" and lab.max_points == 100.0
    assert lab.url == "https://classroom.google.com/w/w1"

    essay = items["w2"]
    # Date only: 23:59 Asia/Dhaka on the 25th.
    assert essay.due_at is not None
    assert essay.due_at == datetime(2026, 12, 25, 17, 59, tzinfo=UTC)
    assert (essay.due_at + DHAKA_OFFSET).replace(tzinfo=None) == datetime(2026, 12, 25, 23, 59)
    assert essay.due_has_time is False
    assert essay.state == "upcoming" and essay.description == "Write 2 pages."

    reading = items["w3"]
    assert reading.due_at is None and reading.due_has_time is False
    assert reading.state == "no_due_date" and reading.submission_state is None

    assert items["w4"].state == "turned_in"
    assert items["w5"].due_at == datetime(2026, 12, 30, 5, 15, tzinfo=UTC)
    assert items["w5"].state == "upcoming"

    # Stored row: no invented due date.
    row = await record(env, ExternalRecordType.COURSEWORK, "w3")
    assert row.due_at is None and row.source == DataSource.GOOGLE_CLASSROOM
    assert row.content_hash is not None and len(row.content_hash) == 64
    assert ensure_aware(row.first_seen_at) == FIXED_NOW == ensure_aware(row.last_seen_at)


async def test_user_profile_timezone_is_used_for_date_only_due(db_session: AsyncSession) -> None:
    from app.models import UserProfile

    env = await make_env(db_session)
    db_session.add(UserProfile(user_id=env.user.id, timezone="America/New_York"))
    await db_session.commit()
    await env.sync(
        build_http(CourseData(course("c1", "Math"), works=[work("w", "E", due=(2026, 12, 25))]))
    )
    (item,) = await env.service().assignments()
    # 23:59 EST (-05:00) == 04:59 UTC next day.
    assert item.due_at == datetime(2026, 12, 26, 4, 59, tzinfo=UTC)


async def test_assignment_filters_and_ordering(db_session: AsyncSession) -> None:
    env = await make_env(db_session)
    await env.sync(build_http(math_course(), physics_course()))
    service = env.service()

    every = await service.assignments()
    # Ordered by due_at, nulls last.
    assert [a.external_id for a in every] == ["w1", "w4", "p1", "w2", "w5", "w3"]

    async def ids(**kwargs: Any) -> list[str]:
        return [a.external_id for a in await service.assignments(**kwargs)]

    assert await ids(status="upcoming") == ["p1", "w2", "w5"]
    assert await ids(status="overdue") == ["w1"]
    assert await ids(status="no_due_date") == ["w3"]
    assert await ids(status="turned_in") == ["w4"]
    assert await ids(course_external_id="c2") == ["p1"]
    assert await ids(course_external_id="c1", status="upcoming") == ["w2", "w5"]
    assert await ids(due_before=datetime(2026, 12, 24, tzinfo=UTC)) == ["w1", "w4", "p1"]
    assert await ids(due_after=datetime(2026, 12, 24, tzinfo=UTC)) == ["w2", "w5"]
    assert await ids(
        due_after=datetime(2026, 12, 21, tzinfo=UTC), due_before=datetime(2026, 12, 26, tzinfo=UTC)
    ) == ["w4", "p1", "w2"]
    assert await ids(limit=2) == ["w1", "w4"]
    assert await ids(status="upcoming", limit=1) == ["p1"]


async def test_long_text_is_truncated(db_session: AsyncSession) -> None:
    env = await make_env(db_session)
    long_text = "x" * (MAX_DESCRIPTION_CHARS * 3)
    data = CourseData(
        course("c1", "Math"),
        works=[work("w1", "T" * 900, description=long_text)],
        announcements=[announcement("a1", "H" * 400 + "\n" + long_text, "2026-12-21T00:00:00Z")],
    )
    await env.sync(build_http(data))
    (item,) = await env.service().assignments()
    assert item.description is not None and len(item.description) <= MAX_DESCRIPTION_CHARS
    assert len(item.title) <= 500
    (ann,) = await env.service().announcements()
    assert len(ann.text) <= MAX_DESCRIPTION_CHARS
    row = await record(env, ExternalRecordType.ANNOUNCEMENT, "a1")
    assert len(row.title) <= 120


async def test_announcements_newest_first_since_and_window(db_session: AsyncSession) -> None:
    env = await make_env(db_session)
    data = math_course()
    http = build_http(data)
    # Second page would be fetched only if the 60-day window were not reached.
    base = f"{CLASSROOM_API}/courses/c1/announcements"
    http.routes = [r for r in http.routes if r.url != base]
    http.add(
        "GET",
        base,
        json={
            "announcements": [
                *data.announcements,
                announcement("old", "Ancient news", "2026-09-01T00:00:00Z"),
            ],
            "nextPageToken": "more",
        },
    )
    http.add(
        "GET", base, json={"announcements": [announcement("older", "x", "2026-08-01T00:00:00Z")]}
    )

    await env.sync(http)
    assert len(http.calls("GET", "/announcements")) == 1

    service = env.service()
    anns = await service.announcements()
    assert [a.external_id for a in anns] == ["a2", "a1"]
    assert anns[0].text == "Exam moved\nDetails follow"
    assert anns[0].created_at == datetime(2026, 12, 22, 5, 0, tzinfo=UTC)
    assert anns[0].course_name == "Mathematics" and anns[0].course_external_id == "c1"
    row = await record(env, ExternalRecordType.ANNOUNCEMENT, "a2")
    assert row.title == "Exam moved"
    since = await service.announcements(since=datetime(2026, 12, 22, tzinfo=UTC))
    assert [a.external_id for a in since] == ["a2"]
    assert await service.announcements(course_external_id="nope") == []
    assert [a.external_id for a in await service.announcements(limit=1)] == ["a2"]


async def test_is_new_marks_items_first_seen_by_last_successful_sync(
    db_session: AsyncSession,
) -> None:
    env = await make_env(db_session)
    service = env.service()
    data = math_course()
    assert await service.announcements() == []

    first = await env.sync(build_http(data))
    assert all(a.is_new for a in await service.announcements())
    first_new = set(first.new_item_ids)
    assert len(first_new) == 7  # 5 coursework + 2 announcements

    env.clock.advance(minutes=30)
    data.announcements.insert(0, announcement("a3", "Holiday", "2026-12-22T06:45:00Z"))
    data.works.append(work("w6", "Bonus", due=(2027, 1, 5)))
    second = await env.sync(build_http(data))
    a3 = await record(env, ExternalRecordType.ANNOUNCEMENT, "a3")
    w6 = await record(env, ExternalRecordType.COURSEWORK, "w6")
    assert set(second.new_item_ids) == {a3.id, w6.id}
    assert second.changed_item_ids == []

    anns = await service.announcements()
    assert [(a.external_id, a.is_new) for a in anns] == [
        ("a3", True),
        ("a2", False),
        ("a1", False),
    ]

    # A later failed attempt does not hide what the last success found.
    env.clock.advance(minutes=30)
    failing = FakeHttp().add("GET", CLASSROOM_API + "/courses", status=500, json={})
    failed = await env.sync(failing)
    assert failed.outcome == "failed" and failed.error_code == "external_service_error"
    assert [a.is_new for a in await service.announcements()] == [True, False, False]


async def test_changed_coursework_is_detected_by_hash(db_session: AsyncSession) -> None:
    env = await make_env(db_session)
    data = math_course()
    await env.sync(build_http(data))
    essay = await record(env, ExternalRecordType.COURSEWORK, "w2")
    old_hash = essay.content_hash

    env.clock.advance(hours=1)
    data.works[1] = work("w2", "Essay (revised)", due=(2026, 12, 26), description="Write 3 pages.")
    data.announcements[0] = announcement(
        "a2", "Exam moved again", "2026-12-22T05:00:00Z", "2026-12-22T07:00:00Z"
    )
    result = await env.sync(build_http(data))
    a2 = await record(env, ExternalRecordType.ANNOUNCEMENT, "a2")

    assert result.outcome == "succeeded"
    assert result.new_item_ids == []
    assert set(result.changed_item_ids) == {essay.id, a2.id}
    assert result.items_upserted == 2
    essay = await record(env, ExternalRecordType.COURSEWORK, "w2")
    assert essay.content_hash != old_hash
    assert essay.title == "Essay (revised)"
    assert ensure_aware(essay.first_seen_at) == FIXED_NOW
    assert ensure_aware(essay.last_seen_at) == FIXED_NOW + timedelta(hours=1)

    # A submission state change is a content change too.
    env.clock.advance(hours=1)
    data.submissions[1] = submission("w2", "TURNED_IN")
    result = await env.sync(build_http(data))
    assert result.changed_item_ids == [essay.id]
    items = {a.external_id: a for a in await env.service().assignments()}
    assert items["w2"].state == "turned_in"


async def test_idempotent_resync(db_session: AsyncSession) -> None:
    env = await make_env(db_session)
    data = math_course()
    first = await env.sync(build_http(data, physics_course()))
    assert first.items_upserted == 2 + 6 + 3  # courses + coursework + announcements
    count = await db_session.scalar(select(func.count()).select_from(ExternalRecord))

    env.clock.advance(minutes=10)
    second = await env.sync(build_http(data, physics_course()))
    assert second.outcome == "succeeded"
    assert second.new_item_ids == [] and second.changed_item_ids == []
    assert second.items_upserted == 0 and second.items_removed == 0
    assert await db_session.scalar(select(func.count()).select_from(ExternalRecord)) == count
    state = await state_of(env)
    assert state.items_synced == 11 and state.last_error is None
    assert ensure_aware(state.last_success_at) == FIXED_NOW + timedelta(minutes=10)  # type: ignore[arg-type]


async def test_removed_coursework_is_flagged_and_restored(db_session: AsyncSession) -> None:
    env = await make_env(db_session)
    data = math_course()
    await env.sync(build_http(data))

    env.clock.advance(hours=1)
    reading = data.works.pop(2)  # w3
    gone_ann = data.announcements.pop()  # a1
    result = await env.sync(build_http(data))
    assert result.items_removed == 2
    row = await record(env, ExternalRecordType.COURSEWORK, "w3")
    assert ensure_aware(row.removed_at) == FIXED_NOW + timedelta(hours=1)  # type: ignore[arg-type]
    assert "w3" not in {a.external_id for a in await env.service().assignments()}
    assert [a.external_id for a in await env.service().announcements()] == ["a2"]

    env.clock.advance(hours=1)
    data.works.append(reading)
    data.announcements.append(gone_ann)
    result = await env.sync(build_http(data))
    assert result.items_removed == 0
    assert result.new_item_ids == []  # reappearing items are not "new"
    row = await record(env, ExternalRecordType.COURSEWORK, "w3")
    assert row.removed_at is None
    assert "w3" in {a.external_id for a in await env.service().assignments()}
    assert len(await env.service().announcements()) == 2


async def test_course_no_longer_active_is_removed_with_its_items(db_session: AsyncSession) -> None:
    env = await make_env(db_session)
    await env.sync(build_http(math_course(), physics_course()))
    env.clock.advance(hours=1)
    result = await env.sync(build_http(math_course()))
    assert result.items_removed == 3  # course c2, p1, pa1
    service = env.service()
    assert [c.external_id for c in await service.courses()] == ["c1"]
    archived = {c.external_id: c for c in await service.courses(include_archived=True)}
    assert archived["c2"].state == "ARCHIVED"
    assert "p1" not in {a.external_id for a in await service.assignments()}
    assert "pa1" not in {a.external_id for a in await service.announcements()}


async def test_one_course_failing_gives_partial(db_session: AsyncSession) -> None:
    env = await make_env(db_session)
    await env.sync(build_http(math_course(), physics_course()))

    env.clock.advance(hours=1)
    math = math_course()
    math.works.pop()  # w5 is gone: c1 is fully fetched, so it is marked removed
    physics = physics_course()
    physics.works = []  # would be removed if c2 had been fully fetched
    http = build_http(physics, math)  # failing course first: the others still run
    http.routes = [r for r in http.routes if r.url != f"{CLASSROOM_API}/courses/c2/courseWork"]
    http.add(
        "GET",
        f"{CLASSROOM_API}/courses/c2/courseWork",
        status=403,
        json={"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "denied"}},
    )

    result = await env.sync(http)
    assert result.outcome == "partial"
    assert result.error_code == "google_access_denied"
    assert result.items_removed == 1
    assert (await record(env, ExternalRecordType.COURSEWORK, "w5")).removed_at is not None
    assert (await record(env, ExternalRecordType.COURSEWORK, "p1")).removed_at is None
    assert http.calls("GET", "/courses/c1/announcements")
    state = await state_of(env)
    assert state.last_error == "google_access_denied"
    assert ensure_aware(state.last_success_at) == env.clock.value  # type: ignore[arg-type]
    assert state.lease_expires_at is None


async def test_rate_limit_fails_with_retry_after(db_session: AsyncSession) -> None:
    env = await make_env(db_session)
    http = FakeHttp().add(
        "GET",
        CLASSROOM_API + "/courses",
        status=429,
        headers={"Retry-After": "30"},
        json={"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}},
    )
    result = await env.sync(http)
    assert result.outcome == "failed"
    assert result.error_code == "external_rate_limited"
    assert result.retry_after_seconds == 30
    state = await state_of(env)
    assert state.retry_after is not None
    assert ensure_aware(state.retry_after) == FIXED_NOW + timedelta(seconds=30)
    assert state.consecutive_failures == 1 and state.lease_expires_at is None

    # While retry_after is in the future the resource is not synced again.
    retry = build_http(math_course())
    with use_google(retry):
        async with GoogleApiClient(db_session, env.settings, env.user.id, now=env.clock) as client:
            (again,) = await env.service().sync(client, deadline=time.monotonic() + 30)
    assert again.outcome == "skipped" and retry.requests == []
    # Same contract as Calendar: the backoff is reported with the remaining seconds.
    assert again.error_code == "external_rate_limited"
    assert again.retry_after_seconds == 30


async def test_rate_limit_on_a_course_fails_whole_sync(db_session: AsyncSession) -> None:
    env = await make_env(db_session)
    http = build_http(math_course(), physics_course())
    url = f"{CLASSROOM_API}/courses/c2/announcements"
    http.routes = [r for r in http.routes if r.url != url]
    http.add("GET", url, status=429, headers={"Retry-After": "12"}, json={})
    result = await env.sync(http)
    assert result.outcome == "failed" and result.retry_after_seconds == 12
    # What was completely fetched before the limit was hit stays stored (c1, and c2's
    # coursework); c2's announcements were never received.
    assert len(await env.service().assignments(course_external_id="c1")) == 5
    assert [a.external_id for a in await env.service().assignments(course_external_id="c2")] == [
        "p1"
    ]
    assert await env.service().announcements(course_external_id="c2") == []
    state = await state_of(env)
    assert state.last_success_at is None and state.consecutive_failures == 1


async def test_user_isolation(db_session: AsyncSession) -> None:
    alice = await make_env(db_session)
    await alice.sync(build_http(math_course()))

    bob_user = await make_user(db_session)
    bob_integration = await connect_google(
        db_session, bob_user, alice.settings, expires_at=TOKEN_EXPIRY
    )
    bob = Env(db_session, alice.settings, bob_user, bob_integration, Clock())
    # Same external ids for another user are separate rows.
    bob_math = math_course()
    bob_math.works = [work("w1", "Bob's lab", due=(2026, 12, 28))]
    bob_math.announcements = []
    await bob.sync(build_http(bob_math))

    alice_items = await alice.service().assignments()
    bob_items = await bob.service().assignments()
    assert len(alice_items) == 5
    assert [(a.external_id, a.title) for a in bob_items] == [("w1", "Bob's lab")]
    assert await bob.service().announcements() == []
    assert len(await alice.service().announcements()) == 2
    # Bob's sync did not mark Alice's rows removed.
    assert (await record(alice, ExternalRecordType.COURSEWORK, "w2")).removed_at is None
    assert len(await alice.service().courses()) == 1 == len(await bob.service().courses())


async def test_lease_held_is_skipped(db_session: AsyncSession) -> None:
    env = await make_env(db_session)
    held = await SyncStateRepository(db_session, env.clock).acquire(env.integration, "classroom")
    assert held is not None
    http = build_http(math_course())
    with use_google(http):
        async with GoogleApiClient(db_session, env.settings, env.user.id, now=env.clock) as client:
            (result,) = await env.service().sync(client, deadline=time.monotonic() + 30)
    assert result.outcome == "skipped" and result.error_code == "sync_in_progress"
    assert http.requests == []


async def test_missing_scope_is_skipped(db_session: AsyncSession) -> None:
    cfg = google_settings()
    user = await make_user(db_session)
    await connect_google(db_session, user, cfg, services=("calendar",))
    http = build_http(math_course())
    with use_google(http):
        async with GoogleApiClient(db_session, cfg, user.id, now=Clock()) as client:
            (result,) = await ClassroomService(db_session, cfg, user.id, now=Clock()).sync(
                client, deadline=time.monotonic() + 30
            )
    assert result.outcome == "skipped" and result.error_code == "insufficient_scope"
    assert http.requests == []


async def test_budget_exhaustion_is_partial(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = await make_env(db_session)
    http = build_http(math_course(), physics_course())
    courses_url = CLASSROOM_API + "/courses"
    http.routes = [r for r in http.routes if r.url != courses_url]
    monotonic = [0.0]
    monkeypatch.setattr(classroom_module, "time", SimpleNamespace(monotonic=lambda: monotonic[0]))

    def slow_courses(_request: httpx.Request) -> httpx.Response:
        monotonic[0] = 1000.0  # the budget runs out while the course list is fetched
        return httpx.Response(
            200, json={"courses": [math_course().course, physics_course().course]}
        )

    http.add("GET", courses_url, handler=slow_courses)
    with use_google(http):
        async with GoogleApiClient(db_session, env.settings, env.user.id, now=env.clock) as client:
            (result,) = await env.service().sync(client, deadline=100.0)
    assert_only_get(http)
    assert result.outcome == "partial" and result.error_code == "budget_exhausted"
    assert len(http.requests) == 1
    assert len(await env.service().courses()) == 2
    assert await env.service().assignments() == []
    state = await state_of(env)
    assert state.lease_expires_at is None and state.last_error == "budget_exhausted"


async def test_budget_stops_coursework_pagination(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = await make_env(db_session)
    http = build_http(math_course())
    work_url = f"{CLASSROOM_API}/courses/c1/courseWork"
    http.routes = [r for r in http.routes if r.url != work_url]
    monotonic = [0.0]
    monkeypatch.setattr(classroom_module, "time", SimpleNamespace(monotonic=lambda: monotonic[0]))

    def first_work_page(_request: httpx.Request) -> httpx.Response:
        monotonic[0] = 1000.0  # the budget runs out while the first page is fetched
        return httpx.Response(
            200, json={"courseWork": [work("w1", "Lab report")], "nextPageToken": "more"}
        )

    http.add("GET", work_url, handler=first_work_page)
    with use_google(http):
        async with GoogleApiClient(db_session, env.settings, env.user.id, now=env.clock) as client:
            (result,) = await env.service().sync(client, deadline=100.0)
    assert_only_get(http)
    assert result.outcome == "partial" and result.error_code == "budget_exhausted"
    # courses + one coursework page; the second page and the rest of the course are skipped
    assert len(http.calls("GET", "/courseWork")) == 1
    assert http.calls("GET", "/announcements") == []
    assert len(http.requests) == 2
    state = await state_of(env)
    assert state.lease_expires_at is None and state.last_error == "budget_exhausted"


async def test_budget_stops_announcement_pagination(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = await make_env(db_session)
    http = build_http(math_course())
    ann_url = f"{CLASSROOM_API}/courses/c1/announcements"
    http.routes = [r for r in http.routes if r.url != ann_url]
    monotonic = [0.0]
    monkeypatch.setattr(classroom_module, "time", SimpleNamespace(monotonic=lambda: monotonic[0]))

    def first_announcement_page(_request: httpx.Request) -> httpx.Response:
        monotonic[0] = 1000.0
        item = announcement("a2", "Exam moved", "2026-12-22T05:00:00Z")
        return httpx.Response(200, json={"announcements": [item], "nextPageToken": "more"})

    http.add("GET", ann_url, handler=first_announcement_page)
    with use_google(http):
        async with GoogleApiClient(db_session, env.settings, env.user.id, now=env.clock) as client:
            (result,) = await env.service().sync(client, deadline=100.0)
    assert_only_get(http)
    # The last (only) course was cut short: the run is partial, not "succeeded".
    assert result.outcome == "partial" and result.error_code == "budget_exhausted"
    assert len(http.calls("GET", "/announcements")) == 1
    assert [a.external_id for a in await env.service().announcements()] == ["a2"]


@pytest.mark.parametrize(
    "bad_id", ["../users/me", "c1?x=1", "c1/announcements", "a b", "c1%2F", "", "x" * 256]
)
async def test_unsafe_course_ids_are_never_requested(db_session: AsyncSession, bad_id: str) -> None:
    env = await make_env(db_session)
    http = build_http(math_course())
    courses_url = CLASSROOM_API + "/courses"
    http.routes = [r for r in http.routes if r.url != courses_url]
    http.add(
        "GET",
        courses_url,
        json={"courses": [course(bad_id, "Evil"), math_course().course]},
    )
    result = await env.sync(http)
    assert result.outcome == "succeeded"
    paths = [r.url.raw_path.decode() for r in http.requests]
    course_paths = {p.split("/courses/")[1].split("/")[0] for p in paths if "/courses/" in p}
    assert course_paths == {"c1"}
    assert [c.external_id for c in await env.service().courses()] == ["c1"]


async def test_safe_course_ids_are_used_unchanged(db_session: AsyncSession) -> None:
    env = await make_env(db_session)
    http = build_http(CourseData(course=course("Ab_9-z", "Mixed")))
    result = await env.sync(http)
    assert result.outcome == "succeeded"
    assert len(http.calls("GET", "/courses/Ab_9-z/")) == 3  # courseWork, submissions, news


async def test_budget_already_spent_is_skipped(db_session: AsyncSession) -> None:
    env = await make_env(db_session)
    http = build_http(math_course())
    with use_google(http):
        async with GoogleApiClient(db_session, env.settings, env.user.id, now=env.clock) as client:
            (result,) = await env.service().sync(client, deadline=time.monotonic() - 1)
    assert result.outcome == "skipped" and result.error_code == "budget_exhausted"
    assert http.requests == []


async def test_reads_never_call_google_and_need_no_sync(db_session: AsyncSession) -> None:
    env = await make_env(db_session)
    service = env.service()
    assert await service.courses() == []
    assert await service.assignments() == []
    assert await service.announcements() == []


# --- sync contract: reauthorization, backoff, resume, lease renewal ---------------------------


async def test_rate_limit_without_retry_after_backs_off_60_seconds(
    db_session: AsyncSession,
) -> None:
    env = await make_env(db_session)
    http = FakeHttp().add(
        "GET",
        CLASSROOM_API + "/courses",
        status=429,
        json={"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}},
    )
    result = await env.sync(http)
    assert result.outcome == "failed" and result.error_code == "external_rate_limited"
    assert result.retry_after_seconds == 60
    state = await state_of(env)
    assert state.retry_after is not None
    assert ensure_aware(state.retry_after) == FIXED_NOW + timedelta(seconds=60)


async def test_revoked_token_is_a_failed_result_not_an_exception(
    db_session: AsyncSession,
) -> None:
    cfg = google_settings()
    user = await make_user(db_session)
    integration = await connect_google(
        db_session, user, cfg, expires_at=FIXED_NOW - timedelta(minutes=1)
    )
    http = FakeHttp().add("POST", GOOGLE_TOKEN_URL, status=400, json={"error": "invalid_grant"})
    with use_google(http):
        async with GoogleApiClient(db_session, cfg, user.id, now=Clock()) as client:
            (result,) = await ClassroomService(db_session, cfg, user.id, now=Clock()).sync(
                client, deadline=time.monotonic() + 30
            )
    assert (result.outcome, result.error_code) == ("failed", "reauthorization_required")
    assert len(http.calls("POST", "/token")) == 1
    assert http.calls("GET", "/courses") == []
    state = await SyncStateRepository(db_session).get(integration.id, "classroom")
    assert state is not None
    assert state.last_error == "reauthorization_required" and state.lease_expires_at is None


async def test_budget_exhaustion_resumes_after_the_last_course(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = await make_env(db_session)
    await env.sync(build_http(math_course(), physics_course()))  # both courses stored

    # Run 2: the budget runs out after c1. c2 is not visited (and its coursework, absent
    # from this response, must not be marked removed).
    physics_empty = physics_course()
    physics_empty.works = []
    http = build_http(math_course(), physics_empty)
    ann_url = f"{CLASSROOM_API}/courses/c1/announcements"
    http.routes = [r for r in http.routes if r.url != ann_url]
    monotonic = [0.0]
    monkeypatch.setattr(classroom_module, "time", SimpleNamespace(monotonic=lambda: monotonic[0]))

    def slow_announcements(_request: httpx.Request) -> httpx.Response:
        monotonic[0] = 1000.0
        return httpx.Response(200, json={"announcements": math_course().announcements})

    http.add("GET", ann_url, handler=slow_announcements)
    with use_google(http):
        async with GoogleApiClient(db_session, env.settings, env.user.id, now=env.clock) as client:
            (result,) = await env.service().sync(client, deadline=100.0)
    assert result.outcome == "partial" and result.error_code == "budget_exhausted"
    assert http.calls("GET", "/courses/c2/") == []
    assert (await record(env, ExternalRecordType.COURSEWORK, "p1")).removed_at is None
    state = await state_of(env)
    assert state.cursor == "course:c1" and state.last_error == "budget_exhausted"
    assert state.last_success_at is not None and state.lease_expires_at is None

    # Run 3 continues with c2, then wraps around to c1, and completes the cycle.
    monotonic[0] = 0.0
    env.clock.advance(minutes=1)
    http = build_http(math_course(), physics_course())
    with use_google(http):
        async with GoogleApiClient(db_session, env.settings, env.user.id, now=env.clock) as client:
            (result,) = await env.service().sync(client, deadline=100.0)
    assert result.outcome == "succeeded" and result.error_code is None
    paths = [r.url.path for r in http.requests]
    assert paths[0].endswith("/courses")
    assert "/courses/c2/" in paths[1]
    assert any("/courses/c1/" in p for p in paths[2:])
    state = await state_of(env)
    assert state.cursor is None and state.last_error is None


def test_resume_order_rotates_after_the_cursor() -> None:
    records = [r for r in (_course_record(course(i, i)) for i in ("a", "b", "c")) if r is not None]

    def ids(cursor: str | None) -> list[str]:
        return [r.external_id for r in resume_order(records, cursor)]

    assert ids(None) == ["a", "b", "c"]
    assert ids("course:a") == ["b", "c", "a"]
    assert ids("course:c") == ["a", "b", "c"]
    assert ids("course:gone") == ["a", "b", "c"]  # course no longer listed: start over
    assert ids("garbage") == ["a", "b", "c"]


async def test_lease_is_renewed_between_courses(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = await make_env(db_session)
    renewals: list[float] = []
    original = SyncStateRepository.renew

    async def counting(
        self: SyncStateRepository, state: IntegrationSyncState, *, lease_seconds: float
    ) -> bool:
        renewals.append(lease_seconds)
        return await original(self, state, lease_seconds=lease_seconds)

    monkeypatch.setattr(SyncStateRepository, "renew", counting)
    result = await env.sync(build_http(math_course(), physics_course()))
    assert result.outcome == "succeeded"
    assert len(renewals) == 1  # between c1 and c2
    assert (await state_of(env)).lease_expires_at is None


async def test_lost_lease_stops_without_writing_the_state(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = await make_env(db_session)

    async def lost(
        self: SyncStateRepository, state: IntegrationSyncState, *, lease_seconds: float
    ) -> bool:
        return False

    monkeypatch.setattr(SyncStateRepository, "renew", lost)
    http = build_http(math_course(), physics_course())
    result = await env.sync(http)
    assert result.outcome == "partial" and result.error_code == "lease_lost"
    assert http.calls("GET", "/courses/c2/") == []
    assert len(await env.service().assignments(course_external_id="c1")) == 5  # kept
    state = await state_of(env)
    # Untouched: the (possibly new) lease holder owns the state now.
    assert state.last_success_at is None and state.last_error is None
    assert state.lease_expires_at is not None


async def test_reauthorization_mid_sync_is_a_failed_result_and_releases_the_lease(
    db_session: AsyncSession,
) -> None:
    """The courses list succeeds, then a 401 + invalid_grant on the first course's coursework."""
    env = await make_env(db_session)
    http = build_http(math_course())
    work_url = f"{CLASSROOM_API}/courses/c1/courseWork"
    http.routes = [r for r in http.routes if r.url != work_url]
    http.add("GET", work_url, status=401, json={})
    http.add("POST", GOOGLE_TOKEN_URL, status=400, json={"error": "invalid_grant"})
    with use_google(http):
        async with GoogleApiClient(db_session, env.settings, env.user.id, now=env.clock) as client:
            (result,) = await env.service().sync(client, deadline=time.monotonic() + 30)
    assert (result.outcome, result.error_code) == ("failed", "reauthorization_required")
    assert len(http.calls("POST", "/token")) == 1
    assert http.calls("GET", "/announcements") == []
    # The course list stored before the failure is kept.
    assert [c.external_id for c in await env.service().courses()] == ["c1"]
    state = await state_of(env)
    assert state.last_error == "reauthorization_required"
    assert state.lease_expires_at is None and state.last_success_at is None
    await db_session.refresh(env.integration)
    assert env.integration.status.value == "error"
    assert env.integration.last_error == "reauthorization_required"


@pytest.mark.parametrize("error", [RuntimeError("boom"), asyncio.CancelledError()])
async def test_unexpected_error_mid_sync_releases_the_lease(
    db_session: AsyncSession, error: BaseException
) -> None:
    env = await make_env(db_session)
    http = build_http(math_course(), physics_course())
    work_url = f"{CLASSROOM_API}/courses/c1/courseWork"
    http.routes = [r for r in http.routes if r.url != work_url]

    def explode(_request: httpx.Request) -> httpx.Response:
        raise error

    http.add("GET", work_url, handler=explode)
    with pytest.raises(type(error)), use_google(http):
        async with GoogleApiClient(db_session, env.settings, env.user.id, now=env.clock) as client:
            await env.service().sync(client, deadline=time.monotonic() + 30)
    state = await state_of(env)
    assert state.lease_expires_at is None  # the next sync can start right away
    assert state.last_success_at is None and state.cursor is None
    # Nothing else is lost: a retry succeeds.
    result = await env.sync(build_http(math_course(), physics_course()))
    assert result.outcome == "succeeded"


async def test_truncated_course_list_marks_nothing_removed(db_session: AsyncSession) -> None:
    env = await make_env(db_session)
    await env.sync(build_http(math_course(), physics_course()))

    # Run 2: every page of the course list has a nextPageToken, so the listing stops at the
    # client's page limit with c2 never listed.
    http = FakeHttp()
    http.add(
        "GET",
        CLASSROOM_API + "/courses",
        json={"courses": [course("c1", "Mathematics")], "nextPageToken": "more"},
    )
    http.add("GET", CLASSROOM_API + "/courses", json={"courses": [], "nextPageToken": "more"})
    data = math_course()
    base = f"{CLASSROOM_API}/courses/c1"
    http.add("GET", base + "/courseWork", json={"courseWork": data.works})
    http.add(
        "GET",
        base + "/courseWork/-/studentSubmissions",
        json={"studentSubmissions": data.submissions},
    )
    http.add("GET", base + "/announcements", json={"announcements": data.announcements})
    env.clock.advance(minutes=1)
    result = await env.sync(http)

    assert result.outcome == "partial" and result.error_code == "course_list_truncated"
    assert result.items_removed == 0
    assert (await record(env, ExternalRecordType.COURSE, "c2")).removed_at is None
    assert (await record(env, ExternalRecordType.COURSEWORK, "p1")).removed_at is None
    state = await state_of(env)
    assert state.last_error == "course_list_truncated" and state.lease_expires_at is None

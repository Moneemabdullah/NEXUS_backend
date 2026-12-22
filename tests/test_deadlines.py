"""Deadline intelligence: pure date extraction and DeadlineService (SQLite and, with
$TEST_DATABASE_URL, PostgreSQL). No network."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import NotFoundError
from app.integrations.context.deadlines import (
    CALENDAR_SCAN_LOOKBACK_DAYS,
    EMAIL_RETENTION_MARGIN_DAYS,
    EXTRACTOR_CALENDAR,
    EXTRACTOR_CLASSROOM,
    EXTRACTOR_EMAIL,
    DeadlineService,
    extract_dates,
)
from app.models import (
    CalendarEvent,
    DataSource,
    DeadlineStatus,
    DeadlineVerification,
    EventCategory,
    ExternalRecord,
    ExternalRecordType,
    ExtractedDeadline,
    User,
    WeatherCache,
)
from app.utils.time import ensure_aware
from tests.fakes import FIXED_NOW, fixed_now, make_user
from tests.google_fakes import google_settings

TZ = "Asia/Dhaka"
DHAKA = ZoneInfo(TZ)


def local(y: int, mo: int, d: int, h: int = 23, mi: int = 59) -> datetime:
    """A Dhaka wall-clock time as UTC."""
    return datetime(y, mo, d, h, mi, tzinfo=DHAKA).astimezone(UTC)


# --- seeding helpers (shared with the other Phase 5 context tests) ------------------------


async def add_record(
    session: AsyncSession,
    user: User,
    record_type: ExternalRecordType,
    external_id: str,
    title: str,
    *,
    source: DataSource | None = None,
    summary: str | None = None,
    due_at: datetime | None = None,
    due_has_time: bool = True,
    occurs_at: datetime | None = None,
    parent: str | None = None,
    author: str | None = None,
    data: dict[str, Any] | None = None,
    removed: bool = False,
    first_seen_at: datetime = FIXED_NOW,
    url: str | None = None,
) -> ExternalRecord:
    if source is None:
        source = (
            DataSource.GMAIL
            if record_type == ExternalRecordType.EMAIL
            else (DataSource.GOOGLE_CLASSROOM)
        )
    record = ExternalRecord(
        user_id=user.id,
        source=source,
        record_type=record_type,
        external_id=external_id,
        parent_external_id=parent,
        title=title,
        summary=summary,
        author=author,
        due_at=due_at,
        due_has_time=due_has_time,
        occurs_at=occurs_at,
        data=data or {},
        first_seen_at=first_seen_at,
        last_seen_at=FIXED_NOW,
        removed_at=FIXED_NOW if removed else None,
        url=url,
    )
    session.add(record)
    await session.commit()
    return record


async def add_coursework(
    session: AsyncSession,
    user: User,
    external_id: str,
    title: str,
    *,
    course: str = "CSE 101",
    due_at: datetime | None = None,
    due_has_time: bool = True,
    submission_state: str | None = "CREATED",
    removed: bool = False,
    first_seen_at: datetime = FIXED_NOW,
) -> ExternalRecord:
    return await add_record(
        session,
        user,
        ExternalRecordType.COURSEWORK,
        external_id,
        title,
        due_at=due_at,
        due_has_time=due_has_time,
        parent="course-1",
        data={"course_name": course, "submission_state": submission_state},
        removed=removed,
        first_seen_at=first_seen_at,
        url=f"https://classroom.google.com/c/x/a/{external_id}",
    )


async def add_email(
    session: AsyncSession,
    user: User,
    external_id: str,
    subject: str,
    *,
    snippet: str = "",
    received_at: datetime = FIXED_NOW - timedelta(hours=1),
    sender: str = "Teacher <teacher@example.edu>",
    important: bool = False,
    needs_response: bool = False,
    removed: bool = False,
) -> ExternalRecord:
    return await add_record(
        session,
        user,
        ExternalRecordType.EMAIL,
        external_id,
        subject,
        summary=snippet,
        occurs_at=received_at,
        parent=f"thread-{external_id}",
        author=sender,
        data={
            "labels": ["INBOX"] + (["IMPORTANT"] if important else []),
            "is_unread": True,
            "is_important": important,
            "needs_response": needs_response,
            "reasons": ["gmail_important"] if important else [],
        },
        removed=removed,
    )


async def add_event(
    session: AsyncSession,
    user: User,
    external_id: str,
    title: str,
    starts_at: datetime,
    *,
    ends_at: datetime | None = None,
    category: EventCategory = EventCategory.OTHER,
    category_source: str = "default",
    status: str = "confirmed",
    is_all_day: bool = False,
    timezone: str | None = TZ,
) -> CalendarEvent:
    event = CalendarEvent(
        user_id=user.id,
        source=DataSource.GOOGLE_CALENDAR,
        external_id=f"primary/{external_id}",
        calendar_id="primary",
        title=title,
        starts_at=starts_at,
        ends_at=ends_at or starts_at + timedelta(hours=1),
        is_all_day=is_all_day,
        category=category,
        category_source=category_source,
        status=status,
        timezone=timezone,
    )
    session.add(event)
    await session.commit()
    return event


async def all_deadlines(session: AsyncSession, user: User) -> list[ExtractedDeadline]:
    rows = await session.scalars(
        select(ExtractedDeadline)
        .where(ExtractedDeadline.user_id == user.id)
        .order_by(ExtractedDeadline.due_at)
        .execution_options(populate_existing=True)
    )
    return list(rows.all())


@pytest.fixture
def settings() -> Settings:
    return google_settings()


@pytest.fixture
async def user(db_session: AsyncSession) -> User:
    return await make_user(db_session)


def service(session: AsyncSession, settings: Settings, user: User) -> DeadlineService:
    return DeadlineService(session, settings, user.id, now=fixed_now)


# --- extract_dates ---------------------------------------------------------------------------


def one(text: str, reference: datetime = FIXED_NOW) -> Any:
    matches = extract_dates(text, reference=reference, timezone=TZ)
    assert len(matches) == 1, matches
    return matches[0]


@pytest.mark.parametrize(
    ("text", "due", "has_time"),
    [
        ("Submit by tomorrow 11:59 PM", local(2026, 12, 23, 23, 59), True),
        ("11:59 PM tomorrow is the cut-off", local(2026, 12, 23, 23, 59), True),
        ("tomorrow", local(2026, 12, 23), False),
        ("Dec 24", local(2026, 12, 24), False),
        ("December 24, 2026", local(2026, 12, 24), False),
        ("24 Dec", local(2026, 12, 24), False),
        ("24th December 2026", local(2026, 12, 24), False),
        ("2026-12-24", local(2026, 12, 24), False),
        ("2026-12-24 23:59", local(2026, 12, 24, 23, 59), True),
        ("24/12", local(2026, 12, 24), False),
        ("24/12/2026 at 5 pm", local(2026, 12, 24, 17, 0), True),
        ("Friday", local(2026, 12, 25), False),
        ("Tuesday", local(2026, 12, 22), False),  # today (a Tuesday) still counts
        ("next Tuesday", local(2026, 12, 29), False),
        ("tonight", local(2026, 12, 22), False),
        ("tonight 9 pm", local(2026, 12, 22, 21, 0), True),
        ("Jan 5", local(2027, 1, 5), False),  # no year -> next occurrence
        ("Dec 1", local(2027, 12, 1), False),
        ("by noon tomorrow", local(2026, 12, 23, 12, 0), True),
    ],
)
def test_extract_dates_formats(text: str, due: datetime, has_time: bool) -> None:
    match = one(text)
    assert match.due_at == due
    assert match.due_at.tzinfo is not None
    assert match.has_time is has_time
    assert 0.3 <= match.confidence <= 0.7


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Hello, how are you?",
        "2026-12-01",  # past
        "December 1, 2026",  # explicit past year date
        "today 9 am",  # 09:00 local already passed (it is 12:30 in Dhaka)
        "12/24",  # month/day: impossible as day/month -> ignored, never swapped
        "31/02",  # impossible date
        "Room 101 at 2026",
    ],
)
def test_extract_dates_rejects(text: str) -> None:
    assert extract_dates(text, reference=FIXED_NOW, timezone=TZ) == []


def test_extract_dates_confidence_ordering() -> None:
    strong = one("Deadline: 2026-12-24 23:59")
    medium = one("Dec 24")
    weak = one("Friday")
    assert strong.confidence == 0.7
    assert strong.confidence > medium.confidence > weak.confidence
    # a keyword next to the date and an explicit time each raise confidence
    assert one("due Dec 24").confidence > one("Dec 24").confidence
    assert one("Dec 24 at 5 pm").confidence > one("Dec 24").confidence
    for text in ("due tomorrow 11:59 PM", "24/12", "tonight", "Friday"):
        assert one(text).confidence < 1


def test_extract_dates_multiple_and_deterministic() -> None:
    text = "Quiz on Friday; assignment due 2026-12-24 23:59; old notice 2026-12-01"
    first = extract_dates(text, reference=FIXED_NOW, timezone=TZ)
    second = extract_dates(text, reference=FIXED_NOW, timezone=TZ)
    assert first == second
    assert [m.due_at for m in first] == [local(2026, 12, 25), local(2026, 12, 24, 23, 59)]
    assert first[1].matched_text.startswith("2026-12-24")


def test_extract_dates_relative_to_reference() -> None:
    reference = datetime(2026, 12, 20, 4, 0, tzinfo=UTC)  # Sunday 10:00 in Dhaka
    match = one("due tomorrow", reference)
    assert match.due_at == local(2026, 12, 21)
    # a date before the reference is ignored even if it is in the future for "now"
    assert extract_dates("Dec 19 2026", reference=reference, timezone=TZ) == []


def test_extract_dates_respects_timezone() -> None:
    match = extract_dates("2026-12-24 10:00", reference=FIXED_NOW, timezone="UTC")[0]
    assert match.due_at == datetime(2026, 12, 24, 10, 0, tzinfo=UTC)


# --- refresh: classroom ----------------------------------------------------------------------


async def test_coursework_due_dates_are_verified(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    due = FIXED_NOW + timedelta(days=2)
    record = await add_coursework(db_session, user, "cw-1", "Lab report", due_at=due)
    await add_coursework(
        db_session, user, "cw-2", "Essay", due_at=local(2026, 12, 30), due_has_time=False
    )
    await add_coursework(db_session, user, "cw-none", "No due date")
    await add_coursework(db_session, user, "cw-gone", "Removed", due_at=due, removed=True)

    new_ids = await service(db_session, settings, user).refresh()

    rows = await all_deadlines(db_session, user)
    assert len(new_ids) == 2 and {r.id for r in rows} == set(new_ids)
    lab = rows[0]
    assert lab.verification == DeadlineVerification.VERIFIED
    assert lab.confidence == 1.0
    assert lab.extractor == EXTRACTOR_CLASSROOM
    assert lab.source == DataSource.GOOGLE_CLASSROOM
    assert lab.source_external_id == "cw-1"
    assert lab.external_record_id == record.id
    assert ensure_aware(lab.due_at) == due
    assert lab.due_has_time is True
    assert lab.description == "CSE 101"
    assert lab.status == DeadlineStatus.OPEN
    assert rows[1].due_has_time is False


async def test_turned_in_coursework_is_left_as_is_and_excluded_from_upcoming(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    due = FIXED_NOW + timedelta(days=1)
    record = await add_coursework(db_session, user, "cw-1", "Lab report", due_at=due)
    await add_coursework(
        db_session, user, "cw-done", "Done already", due_at=due, submission_state="TURNED_IN"
    )
    svc = service(db_session, settings, user)
    await svc.refresh()
    assert [d.source_external_id for d in await svc.upcoming()] == ["cw-1"]

    record.data = {"course_name": "CSE 101", "submission_state": "RETURNED"}
    await db_session.commit()
    assert await svc.refresh() == []
    rows = await all_deadlines(db_session, user)
    assert [r.source_external_id for r in rows] == ["cw-1"]  # kept, not deleted
    assert rows[0].status == DeadlineStatus.OPEN
    assert await svc.upcoming() == []
    assert await svc.upcoming(include_overdue=True) == []


# --- refresh: calendar -----------------------------------------------------------------------


async def test_calendar_deadline_events_are_inferred(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    start = FIXED_NOW + timedelta(days=1)
    keyword = await add_event(
        db_session,
        user,
        "e1",
        "Project due",
        start,
        category=EventCategory.DEADLINE,
        category_source="keyword",
    )
    await add_event(
        db_session,
        user,
        "e2",
        "Visa form",
        start + timedelta(hours=2),
        category=EventCategory.DEADLINE,
        category_source="calendar",
    )
    await add_event(
        db_session,
        user,
        "e3",
        "Tax filing",
        local(2026, 12, 28, 0, 0),
        ends_at=local(2026, 12, 29, 0, 0),
        is_all_day=True,
        category=EventCategory.DEADLINE,
        category_source="calendar",
    )
    await add_event(
        db_session,
        user,
        "e4",
        "Cancelled due",
        start,
        category=EventCategory.DEADLINE,
        status="cancelled",
    )
    await add_event(db_session, user, "e5", "Standup", start, category=EventCategory.WORK)

    await service(db_session, settings, user).refresh()

    rows = await all_deadlines(db_session, user)
    assert [r.title for r in rows] == ["Project due", "Visa form", "Tax filing"]
    assert all(r.verification == DeadlineVerification.INFERRED for r in rows)
    assert all(r.extractor == EXTRACTOR_CALENDAR for r in rows)
    assert [r.confidence for r in rows] == [0.6, 0.8, 0.8]
    assert rows[0].calendar_event_id == keyword.id
    assert ensure_aware(rows[0].due_at) == start and rows[0].due_has_time is True
    assert ensure_aware(rows[2].due_at) == local(2026, 12, 28, 23, 59)
    assert rows[2].due_has_time is False


# --- refresh: email --------------------------------------------------------------------------


async def test_email_deadlines_are_inferred_conservatively(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    received = datetime(2026, 12, 21, 4, 0, tzinfo=UTC)  # Monday 10:00 Dhaka
    record = await add_email(
        db_session,
        user,
        "m1",
        "Assignment 3 submission",
        snippet="Please submit by tomorrow 11:59 PM",
        received_at=received,
    )
    await add_email(db_session, user, "m2", "Lunch on Friday?", snippet="See you Dec 24")
    await add_email(
        db_session,
        user,
        "m3",
        "Deadline reminder",
        snippet="The deadline was 2026-12-10",
    )
    await add_email(db_session, user, "m4", "Deadline", snippet="No date here at all")
    await add_email(
        db_session,
        user,
        "m5",
        "Due Dec 24",
        removed=True,
    )

    await service(db_session, settings, user).refresh()

    rows = await all_deadlines(db_session, user)
    assert len(rows) == 1
    row = rows[0]
    assert row.extractor == EXTRACTOR_EMAIL
    assert row.source == DataSource.GMAIL
    assert row.external_record_id == record.id
    assert row.verification == DeadlineVerification.INFERRED
    assert 0.3 <= row.confidence <= 0.7
    # "tomorrow" is relative to when the email was received, not to now
    assert ensure_aware(row.due_at) == local(2026, 12, 22, 23, 59)
    assert row.due_has_time is True
    assert row.title == "Assignment 3 submission"


async def test_email_picks_the_most_confident_date(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    await add_email(
        db_session,
        user,
        "m1",
        "Project",
        snippet="Meet Friday. Final submission due 2026-12-30 17:00",
    )
    await service(db_session, settings, user).refresh()
    rows = await all_deadlines(db_session, user)
    assert ensure_aware(rows[0].due_at) == local(2026, 12, 30, 17, 0)


# --- refresh semantics -----------------------------------------------------------------------


async def seed_all_kinds(session: AsyncSession, user: User) -> None:
    await add_coursework(session, user, "cw-1", "Lab report", due_at=FIXED_NOW + timedelta(days=2))
    await add_event(
        session,
        user,
        "e1",
        "Project due",
        FIXED_NOW + timedelta(days=3),
        category=EventCategory.DEADLINE,
        category_source="keyword",
    )
    await add_email(session, user, "m1", "Submission deadline", snippet="due Dec 28")


async def test_refresh_is_idempotent(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    await seed_all_kinds(db_session, user)
    svc = service(db_session, settings, user)
    first = await svc.refresh()
    assert len(first) == 3
    before = {
        r.id: (ensure_aware(r.extracted_at), r.confidence)
        for r in await all_deadlines(db_session, user)
    }

    assert await svc.refresh() == []
    assert await svc.refresh() == []

    after = {
        r.id: (ensure_aware(r.extracted_at), r.confidence)
        for r in await all_deadlines(db_session, user)
    }
    assert after == before
    count = await db_session.scalar(select(func.count()).select_from(ExtractedDeadline))
    assert count == 3


async def test_refresh_updates_changed_sources_in_place(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    record = await add_coursework(
        db_session, user, "cw-1", "Lab report", due_at=FIXED_NOW + timedelta(days=2)
    )
    svc = DeadlineService(db_session, settings, user.id, now=fixed_now)
    [deadline_id] = await svc.refresh()

    new_due = FIXED_NOW + timedelta(days=5)
    record.due_at = new_due
    record.title = "Lab report v2"
    await db_session.commit()
    later = FIXED_NOW + timedelta(hours=1)
    assert await DeadlineService(db_session, settings, user.id, now=lambda: later).refresh() == []

    [row] = await all_deadlines(db_session, user)
    assert row.id == deadline_id
    assert ensure_aware(row.due_at) == new_due
    assert row.title == "Lab report v2"
    assert ensure_aware(row.extracted_at) == later


async def test_refresh_never_changes_dismissed_or_confirmed(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    await seed_all_kinds(db_session, user)
    svc = service(db_session, settings, user)
    await svc.refresh()
    rows = await all_deadlines(db_session, user)
    by_extractor = {r.extractor: r for r in rows}
    await svc.set_status(by_extractor[EXTRACTOR_CLASSROOM].id, DeadlineStatus.DISMISSED)
    await svc.set_status(by_extractor[EXTRACTOR_EMAIL].id, DeadlineStatus.CONFIRMED)

    # the coursework due date changes: the row is updated, the status stays
    record = await db_session.scalar(
        select(ExternalRecord).where(ExternalRecord.external_id == "cw-1")
    )
    assert record is not None
    record.due_at = FIXED_NOW + timedelta(days=4)
    await db_session.commit()
    assert await svc.refresh() == []

    after = {r.extractor: r for r in await all_deadlines(db_session, user)}
    assert after[EXTRACTOR_CLASSROOM].status == DeadlineStatus.DISMISSED
    assert ensure_aware(after[EXTRACTOR_CLASSROOM].due_at) == FIXED_NOW + timedelta(days=4)
    assert after[EXTRACTOR_EMAIL].status == DeadlineStatus.CONFIRMED
    assert after[EXTRACTOR_CALENDAR].status == DeadlineStatus.OPEN


async def test_source_removal_deletes_open_inferred_rows_only(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    await seed_all_kinds(db_session, user)
    await add_email(db_session, user, "m2", "Form deadline", snippet="last date Dec 29")
    svc = service(db_session, settings, user)
    await svc.refresh()
    rows = {r.source_external_id: r for r in await all_deadlines(db_session, user)}
    await svc.set_status(rows["m2"].id, DeadlineStatus.DISMISSED)

    # the event is no longer a deadline, both emails are gone
    event = await db_session.scalar(select(CalendarEvent).where(CalendarEvent.user_id == user.id))
    assert event is not None
    event.category = EventCategory.WORK
    for record in (
        await db_session.scalars(
            select(ExternalRecord).where(ExternalRecord.record_type == ExternalRecordType.EMAIL)
        )
    ).all():
        record.removed_at = FIXED_NOW
    await db_session.commit()
    await svc.refresh()

    remaining = {r.source_external_id: r for r in await all_deadlines(db_session, user)}
    assert set(remaining) == {"cw-1", "m2"}
    assert remaining["m2"].status == DeadlineStatus.DISMISSED


async def test_removed_coursework_deletes_open_verified_row(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    record = await add_coursework(
        db_session, user, "cw-1", "Lab", due_at=FIXED_NOW + timedelta(days=1)
    )
    svc = service(db_session, settings, user)
    await svc.refresh()
    record.removed_at = FIXED_NOW
    await db_session.commit()
    await svc.refresh()
    assert await all_deadlines(db_session, user) == []


async def test_refresh_is_scoped_to_user(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    other = await make_user(db_session)
    await seed_all_kinds(db_session, other)
    assert await service(db_session, settings, user).refresh() == []
    assert await all_deadlines(db_session, user) == []
    assert len(await service(db_session, settings, other).refresh()) == 3


# --- upcoming / set_status -------------------------------------------------------------------


async def test_upcoming_filters_and_orders(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    await add_coursework(
        db_session, user, "cw-late", "Overdue", due_at=FIXED_NOW - timedelta(days=1)
    )
    await add_coursework(db_session, user, "cw-soon", "Soon", due_at=FIXED_NOW + timedelta(days=1))
    await add_coursework(db_session, user, "cw-far", "Far", due_at=FIXED_NOW + timedelta(days=30))
    await add_event(
        db_session,
        user,
        "e1",
        "Project due",
        FIXED_NOW + timedelta(hours=5),
        category=EventCategory.DEADLINE,
        category_source="keyword",
    )
    await add_email(db_session, user, "m1", "Deadline", snippet="due Dec 26")
    svc = service(db_session, settings, user)
    await svc.refresh()

    upcoming = await svc.upcoming()
    assert [d.title for d in upcoming] == ["Project due", "Soon", "Deadline"]
    assert all(d.due_at.tzinfo is not None for d in upcoming)
    assert [d.title for d in await svc.upcoming(include_inferred=False)] == ["Soon"]
    assert [d.title for d in await svc.upcoming(min_confidence=0.6)] == ["Project due", "Soon"]
    assert (await svc.upcoming(include_overdue=True))[0].title == "Overdue"
    assert len(await svc.upcoming(days=60)) == 4
    assert len(await svc.upcoming(limit=1)) == 1

    dismissed = upcoming[0]
    await svc.set_status(dismissed.id, DeadlineStatus.DISMISSED)
    assert dismissed.id not in [d.id for d in await svc.upcoming()]
    confirmed = await svc.set_status(upcoming[2].id, DeadlineStatus.CONFIRMED)
    assert confirmed.status == DeadlineStatus.CONFIRMED
    assert confirmed.id in [d.id for d in await svc.upcoming()]


async def test_set_status_is_isolated_per_user(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    other = await make_user(db_session)
    await add_coursework(db_session, other, "cw-1", "Theirs", due_at=FIXED_NOW + timedelta(days=1))
    [their_id] = await service(db_session, settings, other).refresh()

    with pytest.raises(NotFoundError):
        await service(db_session, settings, user).set_status(their_id, DeadlineStatus.DISMISSED)
    with pytest.raises(NotFoundError):
        await service(db_session, settings, user).set_status(uuid.uuid4(), DeadlineStatus.DISMISSED)
    [row] = await all_deadlines(db_session, other)
    assert row.status == DeadlineStatus.OPEN
    assert await service(db_session, settings, user).upcoming() == []

    item = await service(db_session, settings, other).set_status(their_id, DeadlineStatus.DISMISSED)
    assert item.status == DeadlineStatus.DISMISSED
    [row] = await all_deadlines(db_session, other)
    assert row.status == DeadlineStatus.DISMISSED


# --- scan window, retention and concurrency --------------------------------------------------


async def test_refresh_still_yields_verified_and_inferred(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    await seed_all_kinds(db_session, user)
    await service(db_session, settings, user).refresh()
    rows = {r.extractor: r for r in await all_deadlines(db_session, user)}
    assert rows[EXTRACTOR_CLASSROOM].verification == DeadlineVerification.VERIFIED
    assert rows[EXTRACTOR_CLASSROOM].confidence == 1.0
    assert rows[EXTRACTOR_CALENDAR].verification == DeadlineVerification.INFERRED
    assert rows[EXTRACTOR_EMAIL].verification == DeadlineVerification.INFERRED
    assert rows[EXTRACTOR_EMAIL].confidence < 1.0


async def test_sources_outside_the_scan_window_are_ignored(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    lookback = settings.gmail_sync_lookback_days
    # received before the Gmail lookback: not scanned, although it names a future date
    await add_email(
        db_session,
        user,
        "old",
        "Final submission deadline",
        snippet="due 2027-01-05",
        received_at=FIXED_NOW - timedelta(days=lookback + 1),
    )
    await add_event(
        db_session,
        user,
        "old-event",
        "Ancient deadline",
        FIXED_NOW - timedelta(days=CALENDAR_SCAN_LOOKBACK_DAYS + 1),
        category=EventCategory.DEADLINE,
        category_source="keyword",
    )
    assert await service(db_session, settings, user).refresh() == []
    assert await all_deadlines(db_session, user) == []


async def test_deadlines_are_kept_when_their_source_leaves_the_window(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    await add_email(db_session, user, "m1", "Thesis deadline", snippet="due 2027-03-20")
    await add_event(
        db_session,
        user,
        "e1",
        "Visa deadline",
        FIXED_NOW + timedelta(hours=2),
        category=EventCategory.DEADLINE,
        category_source="keyword",
    )
    assert len(await service(db_session, settings, user).refresh()) == 2
    before = {r.id for r in await all_deadlines(db_session, user)}

    # both sources are now older than the scan window; the email is past retention too but
    # is kept, because its deadline is still ahead
    later = FIXED_NOW + timedelta(days=CALENDAR_SCAN_LOOKBACK_DAYS + 1)
    svc = DeadlineService(db_session, settings, user.id, now=lambda: later)
    assert await svc.refresh() == []
    assert {r.id for r in await all_deadlines(db_session, user)} == before


async def test_prune_drops_old_emails_and_expired_weather(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    retention = settings.gmail_sync_lookback_days + EMAIL_RETENTION_MARGIN_DAYS
    old = FIXED_NOW - timedelta(days=retention + 1)
    plain_old = await add_email(db_session, user, "old-1", "Newsletter", received_at=old)
    past_due = await add_email(db_session, user, "old-2", "Old deadline", received_at=old)
    future_due = await add_email(db_session, user, "old-3", "Far deadline", received_at=old)
    recent = await add_email(
        db_session, user, "recent", "Hello", received_at=FIXED_NOW - timedelta(days=retention - 1)
    )
    other = await make_user(db_session)
    others_old = await add_email(db_session, other, "theirs", "Newsletter", received_at=old)
    for record, due in ((past_due, FIXED_NOW - timedelta(days=3)), (future_due, FIXED_NOW)):
        db_session.add(
            ExtractedDeadline(
                user_id=user.id,
                source=DataSource.GMAIL,
                source_external_id=record.external_id,
                extractor=EXTRACTOR_EMAIL,
                title=record.title,
                due_at=due + timedelta(days=10) if record is future_due else due,
                confidence=0.5,
                verification=DeadlineVerification.INFERRED,
                status=DeadlineStatus.CONFIRMED,
                extracted_at=old,
                external_record_id=record.id,
            )
        )
    for key, expires in (
        ("gone", FIXED_NOW - timedelta(days=2)),
        ("stale", FIXED_NOW - timedelta(hours=12)),
        ("live", FIXED_NOW + timedelta(minutes=30)),
    ):
        db_session.add(
            WeatherCache(
                cache_key=key,
                payload={},
                fetched_at=expires - timedelta(hours=1),
                expires_at=expires,
            )
        )
    await db_session.commit()
    ids = {r.id for r in (plain_old, past_due, future_due, recent, others_old)}

    assert await service(db_session, settings, user).prune() == (2, 1)

    remaining = set(
        await db_session.scalars(select(ExternalRecord.id).where(ExternalRecord.id.in_(ids)))
    )
    assert remaining == {future_due.id, recent.id, others_old.id}
    deadlines = await all_deadlines(db_session, user)
    assert [d.external_record_id for d in deadlines] == [future_due.id]
    keys = set(await db_session.scalars(select(WeatherCache.cache_key)))
    assert keys == {"stale", "live"}
    # idempotent
    assert await service(db_session, settings, user).prune() == (0, 0)


async def test_refresh_tolerates_a_concurrent_delete(
    db_session: AsyncSession,
    settings: Settings,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = await add_coursework(
        db_session, user, "cw-1", "Lab", due_at=FIXED_NOW + timedelta(days=1)
    )
    svc = service(db_session, settings, user)
    [deadline_id] = await svc.refresh()
    record.due_at = FIXED_NOW + timedelta(days=2)
    await db_session.commit()

    original = DeadlineService._existing_in_scope

    async def racing(self: DeadlineService) -> dict[tuple[str, str, str], ExtractedDeadline]:
        loaded = await original(self)
        # another refresh deletes the row between our read and our flush
        await self.session.execute(
            delete(ExtractedDeadline)
            .where(ExtractedDeadline.id == deadline_id)
            .execution_options(synchronize_session=False)
        )
        return loaded

    monkeypatch.setattr(DeadlineService, "_existing_in_scope", racing)
    assert await svc.refresh() == []  # StaleDataError swallowed, rolled back

    monkeypatch.setattr(DeadlineService, "_existing_in_scope", original)
    assert await svc.refresh() == []
    # the rollback expired ``user``: query by the id the service holds
    rows = await db_session.scalars(
        select(ExtractedDeadline)
        .where(ExtractedDeadline.user_id == svc.user_id)
        .execution_options(populate_existing=True)
    )
    [row] = rows.all()
    assert row.id == deadline_id
    assert ensure_aware(row.due_at) == FIXED_NOW + timedelta(days=2)

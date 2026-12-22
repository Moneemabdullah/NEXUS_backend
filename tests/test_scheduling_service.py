"""ScheduleItemService, busy intervals and conflicts, the agenda, free slots and class
routine expansion (SQLite and, with $TEST_DATABASE_URL, PostgreSQL)."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import NotFoundError
from app.domain.contracts import Interval
from app.integrations.types import SourceStatus
from app.models import CalendarEvent, DataSource, User, UserProfile
from app.models.enums import (
    ClassSlotType,
    ReminderKind,
    RoutineStatus,
    ScheduleItemKind,
    ScheduleItemStatus,
    Verification,
)
from app.models.planning import PlanningPreferences
from app.models.reminders import Reminder, ReminderPreference
from app.models.schedule import Schedule
from app.models.scheduling import ClassRoutine, ClassSlot, ScheduleItem
from app.scheduling import conflicts as conflicts_module
from app.scheduling.agenda import agenda
from app.scheduling.conflicts import (
    busy_intervals,
    check_conflicts,
    conflict_report,
)
from app.scheduling.free_slots import find_free_slots, free_windows, round_up_5
from app.scheduling.routines import expand_slots, get_routine
from app.scheduling.service import (
    DuplicateScheduleItemError,
    FixedCommitmentError,
    ScheduleItemPatch,
    ScheduleItemService,
    ScheduleItemSpec,
    ScheduleValidationError,
)
from tests.conftest import make_settings
from tests.fakes import make_user

DHAKA = "Asia/Dhaka"
NOW = datetime(2026, 12, 23, 6, 0, tzinfo=UTC)  # Wed 23 Dec 12:00 Dhaka
TOMORROW = date(2026, 12, 24)


def now() -> datetime:
    return NOW


def at(day: date, hour: int, minute: int = 0) -> datetime:
    """Dhaka wall time -> UTC."""
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC) - timedelta(hours=6)


@pytest.fixture
def settings() -> Settings:
    return make_settings()


@pytest.fixture
async def user(db_session: AsyncSession) -> User:
    u = await make_user(db_session)
    db_session.add(UserProfile(user_id=u.id, timezone=DHAKA))
    await db_session.commit()
    return u


def service(session: AsyncSession, settings: Settings, user: User) -> ScheduleItemService:
    return ScheduleItemService(session, settings, user.id, now=now)


def spec(**overrides: Any) -> ScheduleItemSpec:
    values: dict[str, Any] = {
        "kind": ScheduleItemKind.MEETING,
        "title": "Project sync",
        "date": TOMORROW,
        "start_time": time(10),
        "end_time": time(11),
    }
    values.update(overrides)
    return ScheduleItemSpec(**values)


async def add_event(
    session: AsyncSession,
    user: User,
    start: datetime,
    end: datetime,
    *,
    title: str = "Dentist",
    status: str = "confirmed",
    all_day: bool = False,
) -> CalendarEvent:
    event = CalendarEvent(
        user_id=user.id,
        title=title,
        starts_at=start,
        ends_at=end,
        is_all_day=all_day,
        source=DataSource.GOOGLE_CALENDAR,
        status=status,
        external_id=uuid.uuid4().hex,
    )
    session.add(event)
    await session.commit()
    return event


async def add_routine(
    session: AsyncSession,
    user: User,
    *,
    status: RoutineStatus = RoutineStatus.ACTIVE,
    term_start: date | None = None,
    term_end: date | None = None,
    slots: tuple[tuple[int, time, time, str], ...] = ((3, time(9), time(10, 30), "CSE220"),),
) -> ClassRoutine:
    routine = ClassRoutine(
        user_id=user.id,
        name="Spring",
        timezone=DHAKA,
        status=status,
        term_start=term_start,
        term_end=term_end,
    )
    session.add(routine)
    await session.flush()
    for weekday, start, end, code in slots:
        session.add(
            ClassSlot(
                routine_id=routine.id,
                user_id=user.id,
                weekday=weekday,
                start_time=start,
                end_time=end,
                course_code=code,
                slot_type=ClassSlotType.LECTURE,
                dedupe_key=uuid.uuid4().hex,
            )
        )
    await session.commit()
    return routine


# --- save -----------------------------------------------------------------------------------


async def test_save_meeting_stores_utc_and_local_zone(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    result = await service(db_session, settings, user).save(spec(), commit=True)
    item = result.item
    assert result.created and not result.duplicate
    assert item.starts_at.replace(tzinfo=UTC) == at(TOMORROW, 10)
    assert item.ends_at is not None and item.ends_at.replace(tzinfo=UTC) == at(TOMORROW, 11)
    assert item.timezone == DHAKA
    assert item.status is ScheduleItemStatus.CONFIRMED
    assert item.is_fixed_commitment
    assert item.time_known and not item.all_day
    assert len(item.dedupe_key) == 64


async def test_save_validation(db_session: AsyncSession, settings: Settings, user: User) -> None:
    svc = service(db_session, settings, user)
    with pytest.raises(ScheduleValidationError, match="end time or a duration"):
        await svc.save(spec(end_time=None))
    with pytest.raises(ScheduleValidationError, match="start time"):
        await svc.save(spec(kind=ScheduleItemKind.BUSY, start_time=None, end_time=None))
    with pytest.raises(ScheduleValidationError, match="after start_time"):
        await svc.save(spec(end_time=time(9)))
    with pytest.raises(ScheduleValidationError, match="not both"):
        await svc.save(spec(duration_minutes=30))
    with pytest.raises(ScheduleValidationError, match="title is required"):
        await svc.save(spec(kind=ScheduleItemKind.EXAM, title=None))
    with pytest.raises(ScheduleValidationError, match="course_code"):
        await svc.save(spec(kind=ScheduleItemKind.EXAM, course_code="not a code!"))
    with pytest.raises(ScheduleValidationError, match="time zone"):
        await svc.save(spec(timezone="Mars/Olympus"))


async def test_exam_without_time_is_date_only_and_titled_from_course(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    result = await service(db_session, settings, user).save(
        spec(
            kind=ScheduleItemKind.EXAM,
            title=None,
            course_code="cse 220",
            date=date(2027, 1, 5),
            start_time=None,
            end_time=None,
        )
    )
    item = result.item
    assert item.title == "CSE 220 exam"
    assert item.course_code == "CSE 220"
    assert not item.time_known and item.ends_at is None
    assert item.starts_at.replace(tzinfo=UTC) == at(date(2027, 1, 5), 0)
    assert "time_missing" in result.warnings


async def test_duration_crosses_midnight(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    result = await service(db_session, settings, user).save(
        spec(
            kind=ScheduleItemKind.WORK_SHIFT,
            start_time=time(22),
            end_time=None,
            duration_minutes=240,
        )
    )
    assert result.item.ends_at is not None
    assert result.item.ends_at.replace(tzinfo=UTC) == at(date(2026, 12, 25), 2)


async def test_dedupe_duplicate_and_reactivation(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    svc = service(db_session, settings, user)
    exam = spec(kind=ScheduleItemKind.EXAM, title=None, course_code="CSE220", start_time=time(10))
    first = await svc.save(exam, commit=True)
    # Same course and date, told again with another time: one exam.
    again = await svc.save(
        spec(
            kind=ScheduleItemKind.EXAM,
            title="CSE-220 final",
            course_code="CSE220",
            start_time=None,
            end_time=None,
        ),
        commit=True,
    )
    assert again.duplicate and not again.created
    assert again.item.id == first.item.id
    await svc.cancel(first.item.id, allow_fixed=True, commit=True)
    restored = await svc.save(exam, commit=True)
    assert restored.reactivated and restored.item.id == first.item.id
    assert restored.item.status is ScheduleItemStatus.CONFIRMED
    count = len((await db_session.scalars(select(ScheduleItem))).all())
    assert count == 1
    # Two meetings with the same title on the same day at different times are different.
    m1 = await svc.save(spec(), commit=True)
    m2 = await svc.save(spec(start_time=time(15), end_time=time(16)), commit=True)
    assert m1.created and m2.created and m1.item.id != m2.item.id


async def test_extracted_facts_are_never_confirmed(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    result = await service(db_session, settings, user).save(
        spec(source=DataSource.DOCUMENT, verification=Verification.EXTRACTED, confidence=0.7)
    )
    assert result.item.status is ScheduleItemStatus.TENTATIVE
    assert not result.item.is_fixed_commitment


async def test_save_reports_conflicts_and_marks_plans_dirty(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    db_session.add(Schedule(user_id=user.id, plan_date=TOMORROW))
    await db_session.commit()
    await add_event(db_session, user, at(TOMORROW, 10, 30), at(TOMORROW, 11, 30))
    result = await service(db_session, settings, user).save(spec(), commit=True)
    assert [c.kind for c in result.conflicts] == ["calendar_event"]
    plan = await db_session.scalar(select(Schedule).where(Schedule.user_id == user.id))
    assert plan is not None
    await db_session.refresh(plan)
    assert plan.needs_regeneration is True


# --- update and the fixed-commitment rule ---------------------------------------------------


async def test_fixed_commitment_refused_without_approval(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    svc = service(db_session, settings, user)
    item = (await svc.save(spec(kind=ScheduleItemKind.EXAM, start_time=time(10)), commit=True)).item
    with pytest.raises(FixedCommitmentError, match="change_fixed_commitment"):
        await svc.update(item.id, ScheduleItemPatch(start_time=time(14)), allow_fixed=False)
    with pytest.raises(FixedCommitmentError):
        await svc.cancel(item.id)
    # Not yet started: cannot be marked done either.
    with pytest.raises(FixedCommitmentError):
        await svc.update(
            item.id, ScheduleItemPatch(status=ScheduleItemStatus.DONE), allow_fixed=False
        )
    moved = await svc.update(
        item.id, ScheduleItemPatch(start_time=time(14)), allow_fixed=True, commit=True
    )
    assert moved.starts_at.replace(tzinfo=UTC) == at(TOMORROW, 14)
    assert moved.ends_at is not None and moved.ends_at.replace(tzinfo=UTC) == at(TOMORROW, 15)


async def test_started_fixed_commitment_may_be_marked_done(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    svc = service(db_session, settings, user)
    item = (
        await svc.save(spec(date=date(2026, 12, 23), start_time=time(9), end_time=time(10)))
    ).item
    done = await svc.update(
        item.id, ScheduleItemPatch(status=ScheduleItemStatus.DONE), allow_fixed=False
    )
    assert done.status is ScheduleItemStatus.DONE


async def test_update_tentative_item_keeps_length_and_recomputes_key(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    svc = service(db_session, settings, user)
    item = (
        await svc.save(spec(kind=ScheduleItemKind.EVENT, status=ScheduleItemStatus.TENTATIVE))
    ).item
    old_key = item.dedupe_key
    moved = await svc.update(
        item.id, ScheduleItemPatch(date=date(2026, 12, 28), start_time=time(16)), allow_fixed=False
    )
    assert moved.starts_at.replace(tzinfo=UTC) == at(date(2026, 12, 28), 16)
    assert moved.ends_at is not None and moved.ends_at.replace(tzinfo=UTC) == at(
        date(2026, 12, 28), 17
    )
    assert moved.dedupe_key != old_key
    date_only = await svc.update(item.id, ScheduleItemPatch(clear_times=True), allow_fixed=False)
    assert not date_only.time_known and date_only.ends_at is None
    with pytest.raises(ScheduleValidationError, match="meeting needs"):
        await svc.update(
            item.id,
            ScheduleItemPatch(kind=ScheduleItemKind.MEETING, start_time=time(9)),
            allow_fixed=False,
        )
    with pytest.raises(ScheduleValidationError, match="Nothing"):
        await svc.update(item.id, ScheduleItemPatch(), allow_fixed=False)


async def test_update_into_an_existing_twin_is_refused(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    svc = service(db_session, settings, user)
    first = (await svc.save(spec(status=ScheduleItemStatus.TENTATIVE), commit=True)).item
    second = (
        await svc.save(
            spec(status=ScheduleItemStatus.TENTATIVE, start_time=time(15), end_time=time(16))
        )
    ).item
    with pytest.raises(DuplicateScheduleItemError):
        await svc.update(second.id, ScheduleItemPatch(start_time=time(10)), allow_fixed=False)
    assert first.id != second.id


async def test_user_isolation(db_session: AsyncSession, settings: Settings, user: User) -> None:
    other = await make_user(db_session)
    mine = (await service(db_session, settings, user).save(spec(), commit=True)).item
    theirs = ScheduleItemService(db_session, settings, other.id, now=now)
    with pytest.raises(NotFoundError):
        await theirs.get(mine.id)
    with pytest.raises(NotFoundError):
        await theirs.update(mine.id, ScheduleItemPatch(title="x"), allow_fixed=True)
    rows, total = await theirs.search()
    assert rows == [] and total == 0
    assert (
        await busy_intervals(db_session, settings, other.id, at(TOMORROW, 0), at(TOMORROW, 23))
        == []
    )
    assert await agenda(db_session, settings, other.id, TOMORROW, TOMORROW) == []


async def test_search(db_session: AsyncSession, settings: Settings, user: User) -> None:
    svc = service(db_session, settings, user)
    await svc.save(spec(kind=ScheduleItemKind.EXAM, title="Physics midterm", start_time=time(9)))
    await svc.save(spec(title="Team meeting", location="Room 5"))
    rows, total = await svc.search(query="physics")
    assert total == 1 and rows[0].title == "Physics midterm"
    rows, _ = await svc.search(kinds=[ScheduleItemKind.MEETING])
    assert [r.title for r in rows] == ["Team meeting"]
    rows, _ = await svc.search(query="room 5")
    assert len(rows) == 1


# --- busy intervals and conflicts -----------------------------------------------------------


async def test_busy_intervals_from_every_source(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    day = TOMORROW  # Thursday
    event = await add_event(db_session, user, at(day, 8), at(day, 9))
    await add_event(db_session, user, at(day, 12), at(day, 13), status="cancelled")
    await add_event(db_session, user, at(day, 0), at(day + timedelta(days=1), 0), all_day=True)
    svc = service(db_session, settings, user)
    busy_item = (
        await svc.save(
            spec(kind=ScheduleItemKind.BUSY, title="Gym", start_time=time(18), end_time=time(19))
        )
    ).item
    await svc.save(spec(kind=ScheduleItemKind.EXAM, start_time=None, end_time=None, title="Chem"))
    cancelled = (await svc.save(spec(title="Old", start_time=time(20), end_time=time(21)))).item
    await svc.cancel(cancelled.id, allow_fixed=True)
    await add_routine(db_session, user)  # Thursday 09:00-10:30
    db_session.add(
        PlanningPreferences(
            user_id=user.id,
            personal_time=[{"start": "21:00", "end": "22:00", "label": "Family", "weekdays": [3]}],
            breaks=[{"start": "13:00", "end": "14:00", "label": "Lunch", "weekdays": [3]}],
        )
    )
    await db_session.commit()

    busy = await busy_intervals(db_session, settings, user.id, at(day, 0), at(day, 23, 59))
    kinds = [(i.kind, i.start, i.end) for i in busy]
    assert kinds == [
        ("calendar_event", at(day, 8), at(day, 9)),
        ("class_slot", at(day, 9), at(day, 10, 30)),
        ("schedule_item", at(day, 18), at(day, 19)),
        ("personal_time", at(day, 21), at(day, 22)),
    ]
    assert all(i.fixed for i in busy)
    assert busy[0].ref_id == event.id and busy[2].ref_id == busy_item.id
    with_breaks = await busy_intervals(
        db_session, settings, user.id, at(day, 0), at(day, 23, 59), include_breaks=True
    )
    assert "break" in {i.kind for i in with_breaks}
    excluded = await busy_intervals(
        db_session,
        settings,
        user.id,
        at(day, 0),
        at(day, 23, 59),
        exclude=frozenset({("calendar_event", event.id), ("schedule_item", busy_item.id)}),
        include_personal_time=False,
    )
    assert [i.kind for i in excluded] == ["class_slot"]


@pytest.mark.parametrize(
    ("start", "end", "overlaps"),
    [
        ((9, 0), (10, 0), False),  # touches the start of 10:00-11:00
        ((11, 0), (12, 0), False),  # touches the end
        ((9, 0), (10, 1), True),
        ((10, 59), (11, 30), True),
        ((10, 15), (10, 45), True),  # inside
        ((9, 0), (12, 0), True),  # covers
    ],
)
async def test_overlap_edges(
    db_session: AsyncSession,
    settings: Settings,
    user: User,
    start: tuple[int, int],
    end: tuple[int, int],
    overlaps: bool,
) -> None:
    await add_event(db_session, user, at(TOMORROW, 10), at(TOMORROW, 11))
    found = await conflict_report(
        db_session, settings, user.id, at(TOMORROW, *start), at(TOMORROW, *end), refresh=False
    )
    assert bool(found.intervals) is overlaps


async def test_check_conflicts_refreshes_and_uses_free_busy_past_horizon(
    db_session: AsyncSession, settings: Settings, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    async def fake_refresh(*_args: Any) -> SourceStatus:
        calls.append("refresh")
        return SourceStatus(source="google_calendar", freshness="fresh")

    async def fake_free_busy(*args: Any) -> list[tuple[datetime, datetime]]:
        calls.append("free_busy")
        start, end = args[3], args[4]
        assert start >= NOW + timedelta(days=settings.calendar_sync_future_days)
        return [
            (at(date(2027, 3, 1), 10), at(date(2027, 3, 1), 11)),
            (end, end + timedelta(hours=1)),
        ]

    monkeypatch.setattr(conflicts_module, "refresh_calendar", fake_refresh)
    monkeypatch.setattr(conflicts_module, "_free_busy", fake_free_busy)
    monkeypatch.setattr(conflicts_module, "datetime", _FrozenDatetime)
    far = date(2027, 3, 1)
    found = await check_conflicts(
        db_session, settings, user.id, at(far, 9), at(far, 12), refresh=True
    )
    assert calls == ["refresh", "free_busy"]
    assert len(found) == 1  # the touching freeBusy span is not a conflict
    assert isinstance(found[0], Interval)
    assert (found[0].start, found[0].end, found[0].kind) == (
        at(far, 10),
        at(far, 11),
        "calendar_event",
    )
    assert found[0].label is None

    # Within the synced window, no live call.
    calls.clear()
    await check_conflicts(
        db_session, settings, user.id, at(TOMORROW, 9), at(TOMORROW, 12), refresh=True
    )
    assert calls == ["refresh"]

    # The default (used inside approval previews) never syncs; it reads the stored state.
    calls.clear()
    await check_conflicts(db_session, settings, user.id, at(far, 9), at(far, 12), now=now)
    assert calls == []  # not connected: no refresh and no live call


async def test_conflict_report_notes_when_free_busy_is_unavailable(
    db_session: AsyncSession, settings: Settings, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def stale(*_args: Any) -> SourceStatus:
        return SourceStatus(source="google_calendar", freshness="stale")

    async def unavailable(*_args: Any) -> None:
        return None

    monkeypatch.setattr(conflicts_module, "refresh_calendar", stale)
    monkeypatch.setattr(conflicts_module, "_free_busy", unavailable)
    far = date(2027, 6, 1)
    report = await conflict_report(db_session, settings, user.id, at(far, 9), at(far, 10), now=now)
    assert not report.free_busy_checked
    assert any("out of date" in n for n in report.notes)
    assert any("could not be checked" in n for n in report.notes)


async def test_conflict_report_without_google_never_raises(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    far = date(2027, 6, 1)
    report = await conflict_report(db_session, settings, user.id, at(far, 9), at(far, 10), now=now)
    assert report.calendar_status is not None
    assert report.calendar_status.freshness == "not_connected"
    assert report.intervals == () and report.notes == ()


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
        return NOW


# --- class routines -------------------------------------------------------------------------


def test_slot_expansion_respects_term_and_weekday() -> None:
    routine = ClassRoutine(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        name="r",
        timezone=DHAKA,
        status=RoutineStatus.ACTIVE,
        term_start=date(2026, 12, 21),
        term_end=date(2027, 1, 3),
    )
    slots = [
        ClassSlot(
            id=uuid.uuid4(), weekday=0, start_time=time(9), end_time=time(10), course_code="A"
        ),
        ClassSlot(
            id=uuid.uuid4(), weekday=3, start_time=time(14), end_time=time(15, 30), course_code="B"
        ),
    ]
    found = expand_slots(routine, slots, date(2026, 12, 14), date(2027, 1, 10))
    assert [(o.occurrence_date, o.course_code) for o in found] == [
        (date(2026, 12, 21), "A"),
        (date(2026, 12, 24), "B"),
        (date(2026, 12, 28), "A"),
        (date(2026, 12, 31), "B"),
    ]
    assert found[1].starts_at == at(date(2026, 12, 24), 14)
    assert found[1].ends_at == at(date(2026, 12, 24), 15, 30)
    # Open term: every week.
    routine.term_start = routine.term_end = None
    assert len(expand_slots(routine, slots, date(2027, 1, 1), date(2027, 1, 31))) == 8


def test_slot_expansion_keeps_wall_time_across_dst() -> None:
    routine = ClassRoutine(id=uuid.uuid4(), name="r", timezone="America/New_York")
    slot = ClassSlot(id=uuid.uuid4(), weekday=0, start_time=time(9), end_time=time(10))
    found = expand_slots(routine, [slot], date(2027, 3, 8), date(2027, 3, 15))
    assert [o.starts_at.hour for o in found] == [14, 13]  # EST then EDT


def test_slot_expansion_supports_overnight_slots() -> None:
    routine = ClassRoutine(id=uuid.uuid4(), name="r", timezone=DHAKA)
    overnight = ClassSlot(id=uuid.uuid4(), weekday=4, start_time=time(22), end_time=time(1, 30))
    empty = ClassSlot(id=uuid.uuid4(), weekday=4, start_time=time(9), end_time=time(9))
    found = expand_slots(routine, [overnight, empty], date(2026, 12, 21), date(2026, 12, 27))
    assert len(found) == 1  # the zero-length slot is skipped
    (occurrence,) = found
    assert occurrence.occurrence_date == date(2026, 12, 25)
    assert occurrence.starts_at == at(date(2026, 12, 25), 22)
    assert occurrence.ends_at == at(date(2026, 12, 26), 1, 30)  # ends the next local day


async def test_only_active_routines_are_busy(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    await add_routine(db_session, user, status=RoutineStatus.SUPERSEDED)
    assert (
        await busy_intervals(db_session, settings, user.id, at(TOMORROW, 0), at(TOMORROW, 23)) == []
    )
    active = await add_routine(db_session, user, term_end=date(2026, 12, 20))
    assert (
        await busy_intervals(db_session, settings, user.id, at(TOMORROW, 0), at(TOMORROW, 23)) == []
    )
    assert (await get_routine(db_session, user.id)).id == active.id
    with pytest.raises(NotFoundError):
        await get_routine(db_session, uuid.uuid4(), active.id)


# --- agenda ---------------------------------------------------------------------------------


async def test_agenda_merges_sources(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    await add_event(db_session, user, at(TOMORROW, 8), at(TOMORROW, 9), title="Dentist")
    await add_event(db_session, user, at(TOMORROW, 12), at(TOMORROW, 13), status="cancelled")
    svc = service(db_session, settings, user)
    exam = (
        await svc.save(
            spec(
                kind=ScheduleItemKind.EXAM, title="Physics", start_time=time(14), end_time=time(16)
            )
        )
    ).item
    await svc.save(spec(date=date(2026, 12, 26)))
    await add_routine(db_session, user)
    await db_session.commit()
    entries = await agenda(db_session, settings, user.id, TOMORROW, TOMORROW)
    assert [(e.source, e.kind) for e in entries] == [
        ("calendar_event", "event"),
        ("class_slot", "class"),
        ("schedule_item", "exam"),
    ]
    assert entries[2].id == exam.id and entries[2].fixed
    assert entries[0].untrusted and not entries[2].untrusted
    out = entries[1].to_dict()
    assert out["start_local"] == "09:00" and out["weekday"] == "Thursday"
    only_exams = await agenda(
        db_session, settings, user.id, TOMORROW, date(2026, 12, 27), kinds=["exam"]
    )
    assert [e.title for e in only_exams] == ["Physics"]
    week = await agenda(db_session, settings, user.id, TOMORROW, date(2026, 12, 30))
    assert len([e for e in week if e.source == "class_slot"]) == 1
    with pytest.raises(ValueError):
        await agenda(db_session, settings, user.id, TOMORROW, TOMORROW + timedelta(days=40))


# --- free slots -----------------------------------------------------------------------------


def test_free_windows_pure() -> None:
    day = TOMORROW
    busy = [
        Interval(at(day, 10), at(day, 11), "calendar_event", True),
        Interval(at(day, 10, 30), at(day, 12), "schedule_item", True),
        Interval(at(day, 13), at(day, 13, 20), "break", True),
    ]
    gaps = free_windows(at(day, 9), at(day, 14), busy, 30)
    assert [(g.start, g.end) for g in gaps] == [
        (at(day, 9), at(day, 10)),
        (at(day, 12), at(day, 13)),
        (at(day, 13, 20), at(day, 14)),
    ]
    assert [g.minutes for g in gaps] == [60, 60, 40]
    assert free_windows(at(day, 9), at(day, 14), busy, 61) == []
    assert round_up_5(datetime(2026, 1, 1, 10, 1, 30, tzinfo=UTC)) == datetime(
        2026, 1, 1, 10, 5, tzinfo=UTC
    )


async def test_find_free_slots_uses_prefs_and_busy_time(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    db_session.add(
        PlanningPreferences(
            user_id=user.id,
            focus_start=time(9),
            focus_end=time(18),
            breaks=[{"start": "13:00", "end": "14:00", "label": "Lunch"}],
            weekday_overrides={"5": None},
        )
    )
    await db_session.commit()
    await add_event(db_session, user, at(TOMORROW, 9), at(TOMORROW, 11))
    result = await find_free_slots(db_session, settings, user.id, TOMORROW, 60, now=NOW)
    assert [(s.start, s.end) for s in result.slots] == [
        (at(TOMORROW, 11), at(TOMORROW, 13)),
        (at(TOMORROW, 14), at(TOMORROW, 18)),
    ]
    explicit = await find_free_slots(
        db_session,
        settings,
        user.id,
        TOMORROW,
        30,
        window_start=time(19),
        window_end=time(20),
        now=NOW,
    )
    assert [(s.start, s.end) for s in explicit.slots] == [(at(TOMORROW, 19), at(TOMORROW, 20))]
    # Saturday override null: no default window.
    saturday = await find_free_slots(db_session, settings, user.id, date(2026, 12, 26), 30, now=NOW)
    assert saturday.slots == () and saturday.note is not None
    # Today starts after now (12:00 -> 12:00, rounded up).
    today = await find_free_slots(db_session, settings, user.id, date(2026, 12, 23), 30, now=NOW)
    assert today.slots[0].start == at(date(2026, 12, 23), 12)
    past = await find_free_slots(db_session, settings, user.id, date(2026, 12, 22), 30, now=NOW)
    assert past.slots == ()


# --- default reminders on confirmation ---------------------------------------------------------


async def _reminder_kinds(session: AsyncSession, item_id: uuid.UUID) -> list[ReminderKind]:
    rows = await session.scalars(select(Reminder).where(Reminder.schedule_item_id == item_id))
    return [r.kind for r in rows]


async def test_tentative_exam_gets_default_reminders_when_confirmed(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    svc = service(db_session, settings, user)
    exam_day = TOMORROW + timedelta(days=10)
    saved = await svc.save(
        spec(
            kind=ScheduleItemKind.EXAM,
            title="CSE 220 final",
            date=exam_day,
            status=ScheduleItemStatus.TENTATIVE,
        ),
        commit=True,
    )
    assert saved.reminders_created == 0
    assert await _reminder_kinds(db_session, saved.item.id) == []
    await svc.update(
        saved.item.id,
        ScheduleItemPatch(status=ScheduleItemStatus.CONFIRMED),
        allow_fixed=False,
        commit=True,
    )
    kinds = await _reminder_kinds(db_session, saved.item.id)
    assert kinds and set(kinds) == {ReminderKind.EXAM}
    # A later update of the confirmed exam adds nothing (defaults are created once).
    await svc.update(
        saved.item.id, ScheduleItemPatch(location="Hall B"), allow_fixed=True, commit=True
    )
    assert len(await _reminder_kinds(db_session, saved.item.id)) == len(kinds)


async def test_confirmed_event_gets_defaults_when_event_reminders_enabled(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    svc = service(db_session, settings, user)
    plain = await svc.save(spec(kind=ScheduleItemKind.EVENT, title="Fair"), commit=True)
    # Event defaults (60 min) need an enabled event preference (D.2).
    assert plain.reminders_created == 0
    db_session.add(
        ReminderPreference(user_id=user.id, kind=ReminderKind.EVENT, offsets_minutes=[60])
    )
    await db_session.commit()
    saved = await svc.save(
        spec(kind=ScheduleItemKind.EVENT, title="Concert", start_time=time(18), end_time=None),
        commit=True,
    )
    assert saved.reminders_created == 1
    assert await _reminder_kinds(db_session, saved.item.id) == [ReminderKind.EVENT]

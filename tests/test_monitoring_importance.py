"""Pure monitoring rules: importance per section G, quiet hours, buckets, keywords, conflicts."""

import uuid
from datetime import UTC, datetime, time, timedelta

import pytest

from app.models import ChangeImportance, ChangeKind, Priority
from app.monitoring import importance as rules
from app.monitoring.service import Commitment, overlapping_pairs

NOW = datetime(2026, 12, 22, 6, 30, tzinfo=UTC)
LOW, NORMAL, HIGH, CRITICAL = (
    ChangeImportance.LOW,
    ChangeImportance.NORMAL,
    ChangeImportance.HIGH,
    ChangeImportance.CRITICAL,
)


def cal(kind: ChangeKind, hours: float, **kw: bool) -> ChangeImportance:
    starts = NOW + timedelta(hours=hours)
    return rules.calendar_importance(
        change_kind=kind, starts_at=starts, ends_at=starts + timedelta(hours=1), now=NOW, **kw
    )


def test_importance_order_is_not_alphabetical() -> None:
    assert rules.at_least(CRITICAL, HIGH) and rules.at_least(HIGH, NORMAL)
    assert rules.at_least(NORMAL, LOW) and not rules.at_least(LOW, NORMAL)
    assert not rules.at_least(NORMAL, HIGH)


@pytest.mark.parametrize(
    ("kind", "hours", "time_changed", "expected"),
    [
        (ChangeKind.CANCELLED, 1, False, CRITICAL),
        (ChangeKind.UPDATED, 1.5, True, CRITICAL),
        (ChangeKind.UPDATED, 1.5, False, NORMAL),  # title/location only
        (ChangeKind.CANCELLED, 30, False, HIGH),
        (ChangeKind.UPDATED, 47, True, HIGH),
        (ChangeKind.UPDATED, 72, True, NORMAL),
        (ChangeKind.CANCELLED, 24 * 6, False, NORMAL),
        (ChangeKind.CANCELLED, 24 * 8, False, LOW),  # beyond 7 days: recorded only
        (ChangeKind.UPDATED, -3, True, LOW),  # already over
    ],
)
def test_calendar_importance(
    kind: ChangeKind, hours: float, time_changed: bool, expected: ChangeImportance
) -> None:
    assert cal(kind, hours, time_changed=time_changed) == expected


def test_new_events_are_normal_only_soon_and_incremental() -> None:
    assert cal(ChangeKind.NEW, 10) == NORMAL
    assert cal(ChangeKind.NEW, 10, incremental=False) == LOW  # first full sync
    assert cal(ChangeKind.NEW, 72) == LOW


def test_conflict_coursework_and_due_change() -> None:
    assert rules.conflict_importance(NOW + timedelta(hours=47), NOW) == HIGH
    assert rules.conflict_importance(NOW + timedelta(days=3), NOW) == NORMAL
    assert rules.coursework_importance(NOW + timedelta(hours=71), NOW) == HIGH
    assert rules.coursework_importance(NOW + timedelta(hours=73), NOW) == NORMAL
    assert rules.coursework_importance(None, NOW) == NORMAL
    assert rules.due_changed_importance(NOW + timedelta(days=6), NOW) == HIGH
    assert rules.due_changed_importance(NOW + timedelta(days=8), NOW) == NORMAL
    assert rules.due_changed_importance(None, NOW) == NORMAL


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Reading list for next week", LOW),
        ("Quiz 2 moved to Thursday", NORMAL),
        ("Class is POSTPONED", NORMAL),
        ("Midterm syllabus attached", NORMAL),
        ("Bring calculators for CSE-220 lab", NORMAL),  # course code of an upcoming exam
        ("Bring calculators for MAT 110", LOW),
        ("Testing the projector", LOW),  # whole words only
    ],
)
def test_announcement_importance(text: str, expected: ChangeImportance) -> None:
    codes = frozenset({rules.normalize_course_code("CSE 220")})
    assert rules.announcement_importance(text, codes) == expected


def test_email_deadline_and_task_rules() -> None:
    assert rules.email_importance(is_important=True, needs_response=True) == NORMAL
    assert rules.email_importance(is_important=False, needs_response=True) == LOW
    assert rules.email_importance(is_important=False, needs_response=False) is None

    soon = NOW + timedelta(days=2)
    assert rules.deadline_importance(verified=True, confidence=1, due_at=soon, now=NOW) == HIGH
    assert rules.deadline_importance(verified=False, confidence=0.6, due_at=soon, now=NOW) == NORMAL
    assert rules.deadline_importance(verified=False, confidence=0.5, due_at=soon, now=NOW) is None
    late = NOW + timedelta(days=4)
    assert rules.deadline_importance(verified=True, confidence=1, due_at=late, now=NOW) is None
    past = NOW - timedelta(hours=1)
    assert rules.deadline_importance(verified=True, confidence=1, due_at=past, now=NOW) is None

    assert rules.overdue_importance(Priority.URGENT) == HIGH
    assert rules.overdue_importance(Priority.HIGH) == HIGH
    assert rules.overdue_importance(Priority.MEDIUM) == NORMAL
    due = NOW + timedelta(hours=5)
    assert rules.is_due_soon(priority=Priority.HIGH, due_at=due, progress_percent=50, now=NOW)
    assert not rules.is_due_soon(priority=Priority.HIGH, due_at=due, progress_percent=100, now=NOW)
    assert not rules.is_due_soon(priority=Priority.MEDIUM, due_at=due, progress_percent=0, now=NOW)
    far = NOW + timedelta(hours=25)
    assert not rules.is_due_soon(priority=Priority.URGENT, due_at=far, progress_percent=0, now=NOW)


def test_weather_buckets() -> None:
    assert [rules.precipitation_bucket(p) for p in (0, 29, 30, 59, 60, 79, 80, 100)] == [
        0,
        0,
        1,
        1,
        2,
        2,
        3,
        3,
    ]
    assert rules.precipitation_bucket(None) is None
    assert rules.weather_importance(1) is None
    assert rules.weather_importance(2) == NORMAL
    assert rules.weather_importance(3) == HIGH
    assert rules.bucket_label(2) == "60-79"


def test_outdoor_keywords() -> None:
    assert rules.is_outdoor_text("Evening run", None)
    assert rules.is_outdoor_text("Meet Rafi", "Ramna Park")
    assert not rules.is_outdoor_text("Runtime analysis lecture", "Room 301")
    assert not rules.is_outdoor_text(None, None)


@pytest.mark.parametrize(
    ("local", "start", "end", "quiet"),
    [
        (time(23, 30), time(23, 0), time(7, 0), True),
        (time(3, 0), time(23, 0), time(7, 0), True),
        (time(7, 0), time(23, 0), time(7, 0), False),
        (time(12, 0), time(23, 0), time(7, 0), False),
        (time(13, 0), time(12, 0), time(14, 0), True),
        (time(14, 0), time(12, 0), time(14, 0), False),
        (time(3, 0), time(0, 0), time(0, 0), False),  # empty window
    ],
)
def test_quiet_hours(local: time, start: time, end: time, quiet: bool) -> None:
    assert rules.in_quiet_hours(local, start, end) is quiet


def test_classify_dispatches() -> None:
    signal = rules.Signal(kind="overdue", now=NOW, priority=Priority.URGENT)
    assert rules.classify(signal) == HIGH
    assert rules.classify(rules.Signal(kind="weather", now=NOW, bucket=3)) == HIGH
    assert (
        rules.classify(
            rules.Signal(
                kind="calendar",
                now=NOW,
                change_kind=ChangeKind.CANCELLED,
                starts_at=NOW + timedelta(hours=1),
                ends_at=NOW + timedelta(hours=2),
            )
        )
        == CRITICAL
    )


def _c(start_h: float, end_h: float, linked: uuid.UUID | None = None) -> Commitment:
    return Commitment(
        NOW + timedelta(hours=start_h),
        NOW + timedelta(hours=end_h),
        "event",
        uuid.uuid4(),
        "x",
        linked_event_id=linked,
    )


def test_overlapping_pairs() -> None:
    a, b, c = _c(0, 2), _c(1, 3), _c(3, 4)  # c only touches b: not a conflict
    pairs = overlapping_pairs([c, b, a])
    assert {frozenset((x.ref_id, y.ref_id)) for x, y in pairs} == {frozenset((a.ref_id, b.ref_id))}
    mirror = _c(0, 2, linked=a.ref_id)  # a schedule item mirrored by event a
    assert overlapping_pairs([a, mirror]) == []

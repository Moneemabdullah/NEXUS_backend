"""Telegram rendering of the morning briefing, the check-in and the daily report: the weather
line (forecast or current conditions, rain chance, staleness, escaping), every briefing
section, check-in states and buttons, and report sections. Pure functions: no database."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.briefings.checkin import CheckinEntry, CheckinMessage
from app.briefings.morning import (
    BriefingBlock,
    BriefingChange,
    BriefingConflict,
    BriefingDeadline,
    BriefingEmail,
    BriefingEntry,
    BriefingReminder,
    BriefingTask,
    FocusNote,
    MorningBriefing,
)
from app.briefings.render import (
    recommendation_text,
    render_checkin,
    render_morning,
    render_report,
    report_title,
)
from app.domain.contracts import ReportContent
from app.integrations.types import WeatherCurrent, WeatherDay, WeatherLocation, WeatherReport
from app.models import (
    ChangeImportance,
    ChangeKind,
    DailyReport,
    DailyReportStatus,
    PlanBlockStatus,
    Priority,
)
from tests.test_briefings_support import DAY, MORNING, TZ, local

HOSTILE = '<b>Dhaka</b><script>x</script> & "co"'


def _weather(
    *,
    name: str = "Dhaka",
    daily: list[WeatherDay] | None = None,
    current: WeatherCurrent | None = None,
    stale: bool = False,
) -> WeatherReport:
    return WeatherReport(
        location=WeatherLocation(name=name, latitude=23.8, longitude=90.4, timezone=TZ),
        current=current,
        daily=daily or [],
        fetched_at=MORNING,
        stale=stale,
    )


def _briefing(**fields: Any) -> MorningBriefing:
    return MorningBriefing(day=DAY, timezone=TZ, generated_at=MORNING, **fields)


def _first_line(b: MorningBriefing) -> str:
    return render_morning(b)[0].splitlines()[0]


# --- weather -----------------------------------------------------------------------------------


def test_weather_line_uses_todays_forecast() -> None:
    report = _weather(
        daily=[
            WeatherDay(date=DAY - timedelta(days=1), condition="Snow", temperature_min_c=-5),
            WeatherDay(
                date=DAY,
                condition="Light rain",
                temperature_min_c=17.4,
                temperature_max_c=26.6,
                precipitation_probability_max=70,
            ),
        ],
        current=WeatherCurrent(time=MORNING, temperature_c=20.0, condition="Clear sky"),
    )
    assert _first_line(_briefing(weather=report)) == "🌤 Dhaka: Light rain, 17-27°C, rain 70%"


def test_weather_line_falls_back_to_current_conditions() -> None:
    report = _weather(
        daily=[WeatherDay(date=DAY + timedelta(days=1), condition="Storm")],
        current=WeatherCurrent(time=MORNING, temperature_c=21.6, condition="Overcast"),
    )
    assert _first_line(_briefing(weather=report)) == "🌤 Dhaka: Overcast, 22°C"


def test_weather_line_forecast_without_temperatures_uses_current_temperature() -> None:
    report = _weather(
        daily=[WeatherDay(date=DAY, temperature_max_c=30.0, precipitation_probability_max=0)],
        current=WeatherCurrent(time=MORNING, temperature_c=25.0, condition="Fog"),
    )
    # The forecast has no condition (current's is used) and only a max (current temp shown).
    assert _first_line(_briefing(weather=report)) == "🌤 Dhaka: Fog, 25°C, rain 0%"


def test_stale_weather_is_flagged() -> None:
    report = _weather(
        daily=[WeatherDay(date=DAY, condition="Sunny", precipitation_probability_max=10)],
        stale=True,
    )
    assert _first_line(_briefing(weather=report)) == (
        "🌤 Dhaka: Sunny, rain 10% (may be out of date)"
    )


def test_weather_without_any_data_is_omitted() -> None:
    body, _ = render_morning(_briefing(weather=_weather(), plan_available=True))
    assert "🌤" not in body
    assert body == "Nothing scheduled and nothing due today."


def test_hostile_location_and_condition_are_escaped() -> None:
    report = _weather(
        name=HOSTILE,
        current=WeatherCurrent(time=MORNING, condition="<i>Rain</i>", temperature_c=10.0),
    )
    line = _first_line(_briefing(weather=report))
    assert "<b>" not in line and "<script>" not in line and "<i>" not in line
    assert '&lt;b&gt;Dhaka&lt;/b&gt;&lt;script&gt;x&lt;/script&gt; &amp; "co"' in line
    assert "&lt;i&gt;Rain&lt;/i&gt;, 10°C" in line


# --- briefing sections -------------------------------------------------------------------------


def test_every_briefing_section_renders_and_escapes() -> None:
    task_a, task_b, task_c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    b = _briefing(
        classes=(
            BriefingEntry(
                ref_kind="class_slot",
                id=uuid.uuid4(),
                label="Lecture",
                title="CSE 101",
                starts_at=local(DAY, 9),
                ends_at=local(DAY, 10),
                location="Room <7>",
            ),
        ),
        events=(
            BriefingEntry(
                ref_kind="event",
                id=uuid.uuid4(),
                label="Event",
                title="Holiday",
                starts_at=None,
                ends_at=None,
                all_day=True,
            ),
            BriefingEntry(
                ref_kind="schedule_item",
                id=uuid.uuid4(),
                label="Exam (tentative)",
                title="Physics",
                starts_at=local(DAY, 15),
                ends_at=None,
            ),
        ),
        conflicts=(BriefingConflict(first="A & B", second="C", overlap_minutes=30),),
        deadlines=(
            BriefingDeadline(id=uuid.uuid4(), title="Lab", due_at=local(DAY, 23), verified=False),
            BriefingDeadline(
                id=uuid.uuid4(),
                title="Essay",
                due_at=local(DAY + timedelta(days=1), 9),
                verified=True,
            ),
            BriefingDeadline(
                id=uuid.uuid4(),
                title="Quiz",
                due_at=local(DAY - timedelta(days=3), 9),
                verified=True,
                overdue=True,
            ),
        ),
        emails=(BriefingEmail(sender="Prof <x@y>", subject="Grades"),),
        blocks=(
            BriefingBlock(
                n=1,
                block_id=uuid.uuid4(),
                task_id=task_a,
                title="Write <intro>",
                starts_at=local(DAY, 10),
                ends_at=local(DAY, 11),
                minutes=60,
                status=PlanBlockStatus.DONE,
            ),
            BriefingBlock(
                n=2,
                block_id=uuid.uuid4(),
                task_id=task_b,
                title="Read",
                starts_at=local(DAY, 14),
                ends_at=local(DAY, 15),
                minutes=60,
                status=PlanBlockStatus.PROPOSED,
            ),
        ),
        tasks=(
            BriefingTask(
                n=3,
                task_id=task_c,
                title="Pay rent",
                due_at=local(DAY - timedelta(days=1), 12),
                overdue=True,
                priority=Priority.HIGH,
            ),
        ),
        reminders=(BriefingReminder(id=uuid.uuid4(), remind_at=local(DAY, 18), label="Call mom"),),
        changes=(
            BriefingChange(
                id=uuid.uuid4(),
                title="Exam moved",
                kind=ChangeKind.UPDATED.value,
                importance=ChangeImportance.HIGH,
            ),
        ),
        overload_minutes=45,
        deadline_risk_tasks=2,
        unscheduled_tasks=1,
        plan_available=True,
        notes=("Gmail <sync> failed",),
        focus=FocusNote(task_ids=(task_c, uuid.uuid4()), note="Rent <first>"),
    )
    body, keyboard = render_morning(b)
    assert "<b>Classes</b>" in body
    assert "• 09:00-10:00 CSE 101 (Room &lt;7&gt;)" in body  # "Lecture" label omitted
    assert "• all day Holiday" in body
    assert "• 15:00 Exam (tentative): Physics" in body
    assert "• A &amp; B overlaps C (30 min)" in body
    assert "• today 23:00 Lab (unconfirmed)" in body
    assert "• tomorrow 09:00 Essay" in body
    assert "• Sat 19 Dec 09:00 Quiz ⚠️ overdue" in body
    assert "• Prof &lt;x@y&gt; — Grades" in body
    assert "1. 10:00-11:00 Write &lt;intro&gt; ✅" in body
    assert "2. 14:00-15:00 Read" in body
    assert "3. Pay rent — due Mon 21 Dec 12:00 ⚠️ overdue" in body
    assert "about 45 min more work" in body
    assert "2 task(s) may miss their deadline" in body
    assert "1 task(s) could not be scheduled" in body
    assert "• 18:00 Call mom" in body
    assert "<b>Updates held overnight</b>" in body and "Exam moved" in body
    assert "🎯 <i>Rent &lt;first&gt;</i>" in body
    assert "Focus on: Pay rent" in body
    assert "• Gmail &lt;sync&gt; failed" in body
    assert keyboard["inline_keyboard"][0][0]["callback_data"] == "pl:ok:20261222"


def test_no_plan_yet_and_focus_without_known_titles() -> None:
    b = _briefing(plan_available=False, focus=FocusNote(task_ids=(uuid.uuid4(),), note="Rest"))
    body, keyboard = render_morning(b)
    assert "<i>No plan for today yet.</i>" in body
    assert "🎯 <i>Rest</i>" in body and "Focus on" not in body
    assert keyboard == {"inline_keyboard": [[{"text": "📅 Today", "callback_data": "n:today"}]]}


# --- check-in ----------------------------------------------------------------------------------


def _entry(n: int, status: str, *, timed: bool = True) -> CheckinEntry:
    return CheckinEntry(
        n=n,
        ref_kind="plan_block" if timed else "task",
        id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        title=f"Item <{n}>",
        starts_at=local(DAY, 9 + n) if timed else None,
        ends_at=local(DAY, 10 + n) if timed else None,
        status=status,
    )


def test_checkin_states_and_buttons() -> None:
    message = CheckinMessage(
        day=DAY,
        timezone=TZ,
        items=(_entry(1, "done"), _entry(2, "partial"), _entry(3, "todo", timed=False)),
    )
    body, keyboard = render_checkin(message)
    assert "1. 10:00-11:00 Item &lt;1&gt; ✅" in body
    assert "2. 11:00-12:00 Item &lt;2&gt; ½" in body
    assert "3. Item &lt;3&gt;" in body
    rows = keyboard["inline_keyboard"]
    assert len(rows) == 3  # items 2 and 3, then "All done"
    assert rows[-1][0]["callback_data"] == "ci:a:20261222"


def test_checkin_all_closed_has_no_all_done_button() -> None:
    message = CheckinMessage(day=DAY, timezone=TZ, items=(_entry(1, "moved"),))
    body, keyboard = render_checkin(message)
    assert "➡" in body and keyboard == {"inline_keyboard": []}
    empty_body, empty = render_checkin(CheckinMessage(day=DAY, timezone=TZ, items=()))
    assert "Nothing left" in empty_body and empty == {"inline_keyboard": []}


# --- report ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("overloaded_tomorrow", "Tomorrow is overloaded: consider moving or dropping something."),
        ("carried_over_3", "3 task(s) were carried over."),
        ("overdue_2", "2 task(s) are overdue."),
        ("no_estimates_1", "1 task(s) have no time estimate: add one for a better plan."),
        ("overdue_x", None),
        ("unknown", None),
    ],
)
def test_recommendation_text(code: str, expected: str | None) -> None:
    assert recommendation_text(code) == expected


def test_report_sections_are_rendered_and_escaped() -> None:
    content = ReportContent(
        minutes_by_category={"study <x>": 90, "empty": 0},
        incomplete=[{"ref_kind": "task", "id": uuid.uuid4(), "title": "Lab <2>", "minutes": 30}],
        upcoming_deadlines=[
            {
                "ref_kind": "deadline",
                "id": uuid.uuid4(),
                "title": "Thesis & co",
                "due_at": datetime(2026, 12, 24, 17, 59, tzinfo=UTC),
                "verified": False,
            }
        ],
        changes=[
            {"id": uuid.uuid4(), "kind": ChangeKind.UPDATED, "importance": ChangeImportance.HIGH}
        ],
        recommendations=["overloaded_tomorrow", "bogus"],
    )
    report = DailyReport(
        user_id=uuid.uuid4(),
        report_date=DAY,
        timezone=TZ,
        status=DailyReportStatus.FINAL,
        planned_count=3,
        planned_minutes=180,
        completed_count=1,
        completed_minutes=60,
        partial_count=1,
        incomplete_count=1,
        content=content.model_dump(mode="json"),
    )
    body = render_report(report)
    assert report_title(report) == "📊 Daily report — Tuesday 22 December"
    assert "Time: study &lt;x&gt; 90 min" in body and "empty" not in body
    assert "• Lab &lt;2&gt;" in body
    assert "• Thu 24 Dec 23:59 Thesis &amp; co (unconfirmed)" in body
    assert "1 significant change(s) were observed today." in body
    assert "• Tomorrow is overloaded" in body and "bogus" not in body

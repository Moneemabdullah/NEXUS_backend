"""Pure scheduling arithmetic of automation jobs (no database)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.automation.registry import JOB_SPECS, HandlerUnavailableError, load_handler
from app.automation.repository import lease_seconds_for, p90_gap_minutes
from app.automation.schedule import (
    current_occurrence,
    is_missed,
    next_run,
    occurrence_at,
    retry_delay_seconds,
)
from app.domain.contracts import PlanningPrefs
from app.models.enums import AutomationJobType
from tests.conftest import make_settings

J = AutomationJobType
DHAKA = ZoneInfo("Asia/Dhaka")
PREFS = PlanningPrefs.defaults()
MORNING = JOB_SPECS[J.MORNING_BRIEFING]
CHECKIN = JOB_SPECS[J.EVENING_CHECKIN]


def utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def test_daily_next_run_today_then_tomorrow() -> None:
    # 06:00 Dhaka -> today 07:30 Dhaka.
    at, key = next_run(
        MORNING, PREFS, DHAKA, after=utc(2026, 12, 23, 0, 0), last_completed_key=None
    )
    assert at == utc(2026, 12, 23, 1, 30) and key == "2026-12-23"
    # Already completed today: tomorrow, even before today's time.
    at, key = next_run(
        MORNING, PREFS, DHAKA, after=utc(2026, 12, 23, 0, 0), last_completed_key="2026-12-23"
    )
    assert key == "2026-12-24"
    # After today's time: tomorrow.
    at, key = next_run(
        MORNING, PREFS, DHAKA, after=utc(2026, 12, 23, 1, 30), last_completed_key=None
    )
    assert at == utc(2026, 12, 24, 1, 30)


def test_daily_time_from_preferences() -> None:
    prefs = replace(PREFS, morning_briefing_time=time(9, 15))
    at, _ = next_run(MORNING, prefs, DHAKA, after=utc(2026, 12, 23, 0, 0), last_completed_key=None)
    assert at == utc(2026, 12, 23, 3, 15)


def test_local_date_keys_across_utc_midnight() -> None:
    # 23:30 Dhaka on the 23rd is 17:30 UTC on the 23rd; the report key is the local date.
    report = JOB_SPECS[J.DAILY_REPORT]
    at, key = next_run(
        report, PREFS, DHAKA, after=utc(2026, 12, 23, 17, 0), last_completed_key=None
    )
    assert at == utc(2026, 12, 23, 17, 30) and key == "2026-12-23"
    # Housekeeping at 03:30 Dhaka = 21:30 UTC of the previous UTC day.
    hk = JOB_SPECS[J.HOUSEKEEPING]
    at, key = next_run(hk, PREFS, DHAKA, after=utc(2026, 12, 23, 21, 0), last_completed_key=None)
    assert at == utc(2026, 12, 23, 21, 30) and key == "2026-12-24"


def test_interval_next_run() -> None:
    at, key = next_run(
        JOB_SPECS[J.MONITOR], PREFS, DHAKA, after=utc(2026, 1, 1, 0, 0), last_completed_key=None
    )
    assert at == utc(2026, 1, 1, 1, 0) and key is None
    settings = make_settings(google_sync_stale_minutes=45)
    sync = JOB_SPECS[J.GOOGLE_SYNC]
    at, _ = next_run(
        sync, PREFS, DHAKA, after=utc(2026, 1, 1), last_completed_key=None, settings=settings
    )
    assert at == utc(2026, 1, 1, 0, 45)


def test_dst_zone() -> None:
    ny = ZoneInfo("America/New_York")
    plan = JOB_SPECS[J.PLAN_GENERATION]  # 05:00 local
    assert occurrence_at(plan, PREFS, ny, date(2026, 3, 7)) == utc(2026, 3, 7, 10, 0)  # EST
    assert occurrence_at(plan, PREFS, ny, date(2026, 3, 8)) == utc(2026, 3, 8, 9, 0)  # EDT
    # 02:30 does not exist on 2026-03-08 in New York; it still maps to one instant.
    gap = replace(PREFS, morning_briefing_time=time(2, 30))
    at, key = next_run(MORNING, gap, ny, after=utc(2026, 3, 8, 5, 0), last_completed_key=None)
    assert key == "2026-03-08" and utc(2026, 3, 8, 6, 0) <= at <= utc(2026, 3, 8, 8, 0)


def test_current_occurrence() -> None:
    occ, key = current_occurrence(MORNING, PREFS, DHAKA, utc(2026, 12, 23, 2, 0))
    assert occ == utc(2026, 12, 23, 1, 30) and key == "2026-12-23"
    occ, key = current_occurrence(MORNING, PREFS, DHAKA, utc(2026, 12, 23, 1, 0))  # 07:00
    assert key == "2026-12-22"


def test_is_missed() -> None:
    occ = utc(2026, 12, 23, 1, 30)
    assert not is_missed(MORNING, DHAKA, occ, occ + timedelta(minutes=180))
    assert is_missed(MORNING, DHAKA, occ, occ + timedelta(minutes=181))
    late = utc(2026, 12, 23, 17, 30)  # check-in at 23:30 Dhaka
    assert not is_missed(CHECKIN, DHAKA, late, utc(2026, 12, 23, 19, 59))  # 01:59
    assert is_missed(CHECKIN, DHAKA, late, utc(2026, 12, 23, 20, 0))  # 02:00 next day


def test_retry_delay() -> None:
    s = make_settings(automation_retry_base_seconds=60, automation_retry_max_seconds=3600)
    assert [retry_delay_seconds(s, n) for n in (1, 2, 3, 7, 100)] == [60, 120, 240, 3600, 3600]
    assert retry_delay_seconds(s, 3, 5.0) == 5.0
    assert retry_delay_seconds(s, 3, 0.0) == 1.0
    assert retry_delay_seconds(s, 3, 99999.0) == 3600


def test_lease_length() -> None:
    s = make_settings(google_api_timeout_seconds=15)
    reminder = JOB_SPECS[J.REMINDER_DISPATCH]
    assert lease_seconds_for(s, reminder, 25) == 20 + 30 + 30
    assert lease_seconds_for(s, JOB_SPECS[J.GOOGLE_SYNC], 1000) == 120 + 30 + 30
    huge = replace(reminder, max_seconds=1000)
    assert lease_seconds_for(s, huge, 1000) == 330  # capped beyond maxDuration
    assert lease_seconds_for(s, reminder, -5) == 60


def test_p90_gap() -> None:
    t = utc(2026, 1, 1)
    assert p90_gap_minutes([t, t + timedelta(minutes=5)]) is None
    starts = [t + timedelta(minutes=m) for m in (0, 5, 10, 15, 60)]
    assert p90_gap_minutes(starts) == 45


def test_load_handler() -> None:
    handler = load_handler(JOB_SPECS[J.HOUSEKEEPING])
    assert callable(handler)
    with pytest.raises(HandlerUnavailableError):
        load_handler(replace(JOB_SPECS[J.HOUSEKEEPING], handler="app.automation.nope:run"))
    with pytest.raises(HandlerUnavailableError):
        load_handler(replace(JOB_SPECS[J.HOUSEKEEPING], handler="app.automation.housekeeping:nope"))

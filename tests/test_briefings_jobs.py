"""Job handlers: one message per user and local day (dedupe), quiet hours, the proactive
cap, lateness, unlinked users, the check-in "only when items" rule and the report job."""

from __future__ import annotations

import uuid
from datetime import datetime, time, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.briefings.jobs import _sent_result, change_ids_of, run_checkin, run_morning, run_report
from app.models import (
    ChangeImportance,
    ChangeKind,
    ChangeNotifyStatus,
    ChangeSource,
    DailyReport,
    ExternalChange,
    Message,
    Notification,
    NotificationStatus,
    NotificationType,
    PlanningPreferences,
)
from app.notifications.service import NotificationService
from app.telegram.errors import (
    TelegramForbiddenError,
    TelegramRateLimitError,
    TelegramTimeoutError,
)
from tests.telegram_fakes import FakeBot
from tests.test_briefings_support import (
    DAY,
    EVENING,
    MORNING,
    FakePlanning,
    job_ctx,
    local,
    make_owner,
    make_plan,
    make_task,
    settings,
    use_planning,
)

CFG = settings()


@pytest.fixture(autouse=True)
def _no_planner(monkeypatch: pytest.MonkeyPatch) -> None:
    use_planning(monkeypatch, None)


@pytest.fixture(autouse=True)
def _no_google(monkeypatch: pytest.MonkeyPatch) -> None:
    """DailyContextService reads only the DB; make weather a deterministic note."""
    from app.integrations.context import daily

    async def no_weather(self: Any, *_args: Any) -> None:
        return None

    monkeypatch.setattr(daily.DailyContextService, "_weather", no_weather)


async def _count(session: AsyncSession, kind: NotificationType) -> int:
    return int(
        await session.scalar(
            select(func.count())
            .select_from(Notification)
            .where(Notification.notification_type == kind)
        )
        or 0
    )


async def test_morning_briefing_sent_once_per_day(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bot = FakeBot()
    async with session_factory() as session:
        user_id = await make_owner(session)
        task = await make_task(session, user_id, "Essay <b>", due_at=local(DAY, 22))
        await make_plan(session, user_id, DAY, [(task, 10, 11, 60)])
        await session.commit()
        first = await run_morning(job_ctx(session, user_id, bot, CFG, now=MORNING))
        assert first.status == "succeeded", first
        second = await run_morning(job_ctx(session, user_id, bot, CFG, now=MORNING, force=True))
        assert (second.status, second.error_code) == ("skipped", "already_sent")
        assert len(bot.sent()) == 1
        sent = bot.sent()[0]
        assert "Essay &lt;b&gt;" in sent["text"]
        assert sent["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "pl:ok:20261222"
        row = await session.scalar(select(Notification))
        assert row is not None and row.dedupe_key == "briefing:morning:2026-12-22"
        assert row.payload["kind"] == "morning_briefing" and row.payload["refs"][0]["n"] == 1
        # Injected into the conversation for natural-language replies.
        assert row.payload.get("conversation_message_id")
        assert await session.scalar(select(func.count()).select_from(Message)) == 1


async def test_morning_quiet_hours_cap_unlinked_and_missed(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bot = FakeBot()
    async with session_factory() as session:
        user_id = await make_owner(session)
        session.add(
            PlanningPreferences(
                user_id=user_id,
                quiet_hours_start=time(22, 0),
                quiet_hours_end=time(8, 0),
                max_proactive_per_day=1,
            )
        )
        await session.commit()
        quiet = await run_morning(job_ctx(session, user_id, bot, CFG, now=MORNING))
        assert (quiet.status, quiet.error_code) == ("skipped", "quiet_hours")
        assert quiet.retry_after_seconds == pytest.approx(25 * 60)

        late_morning = local(DAY, 9)
        missed = await run_morning(
            job_ctx(
                session,
                user_id,
                bot,
                CFG,
                now=late_morning,
                scheduled_for=late_morning - timedelta(hours=4),
            )
        )
        assert (missed.status, missed.error_code) == ("skipped", "missed")

        # Cap: one proactive message already today.
        session.add(
            Notification(
                user_id=user_id,
                channel="telegram",
                notification_type=NotificationType.CALENDAR_CHANGE,
                title="x",
                message="x",
                status=NotificationStatus.SENT,
                attempts=1,
                created_at=local(DAY, 8, 30),
            )
        )
        await session.commit()
        capped = await run_morning(job_ctx(session, user_id, bot, CFG, now=late_morning))
        assert (capped.status, capped.error_code) == ("skipped", "proactive_cap")
        assert bot.sent() == []
        # A manual (force) run bypasses quiet hours and the cap, not the dedupe.
        forced = await run_morning(
            job_ctx(session, user_id, bot, CFG, now=late_morning, force=True)
        )
        assert forced.status == "succeeded"
        assert len(bot.sent()) == 1

        unlinked = await make_owner(session, linked=False)
        result = await run_morning(job_ctx(session, unlinked, bot, CFG, now=MORNING))
        assert (result.status, result.error_code) == ("skipped", "telegram_not_linked")


async def test_checkin_only_when_items_and_once(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bot = FakeBot()
    async with session_factory() as session:
        user_id = await make_owner(session)
        empty = await run_checkin(job_ctx(session, user_id, bot, CFG, now=EVENING))
        assert (empty.status, empty.error_code) == ("skipped", "no_items")
        task = await make_task(session, user_id, "Reading")
        await make_plan(session, user_id, DAY, [(task, 14, 15, 60)])
        await session.commit()
        sent = await run_checkin(job_ctx(session, user_id, bot, CFG, now=EVENING))
        assert sent.status == "succeeded" and sent.items == 1
        again = await run_checkin(job_ctx(session, user_id, bot, CFG, now=EVENING))
        assert again.error_code == "already_sent"
        assert len(bot.sent()) == 1
        keyboard = bot.sent()[0]["reply_markup"]["inline_keyboard"]
        assert keyboard[0][0]["callback_data"].startswith("ci:d:")
        assert await _count(session, NotificationType.CHECK_IN) == 1

        next_night = local(DAY + timedelta(days=1), 2, 30)
        missed = await run_checkin(
            job_ctx(session, user_id, bot, CFG, now=next_night, run_key="2026-12-23")
        )
        assert missed.error_code in ("missed", "no_items")


async def test_report_job_persists_and_sends_only_when_enabled(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bot = FakeBot()
    async with session_factory() as session:
        user_id = await make_owner(session)
        task = await make_task(session, user_id, "Reading")
        await make_plan(session, user_id, DAY, [(task, 14, 15, 60)])
        await session.commit()
        report_time = local(DAY, 22, 0)
        first = await run_report(job_ctx(session, user_id, bot, CFG, now=report_time))
        assert first.status == "succeeded" and first.details["revision"] == 1
        second = await run_report(job_ctx(session, user_id, bot, CFG, now=report_time))
        assert second.details["revision"] == 1  # unchanged data: no new revision
        assert bot.sent() == []
        assert await session.scalar(select(func.count()).select_from(DailyReport)) == 1

        session.add(PlanningPreferences(user_id=user_id, daily_report_telegram=True))
        await session.commit()
        sent = await run_report(job_ctx(session, user_id, bot, CFG, now=report_time))
        assert sent.status == "succeeded"
        again = await run_report(job_ctx(session, user_id, bot, CFG, now=report_time))
        assert again.status == "succeeded"
        assert len(bot.sent()) == 1
        assert "Daily report" in bot.sent()[0]["text"]
        report = await session.scalar(select(DailyReport).execution_options(populate_existing=True))
        assert report is not None and report.notification_id is not None


async def test_missed_briefing_still_regenerates_the_plan(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    planning = FakePlanning()
    use_planning(monkeypatch, planning)
    bot = FakeBot()
    async with session_factory() as session:
        user_id = await make_owner(session)
        late = local(DAY, 11)
        result = await run_morning(
            job_ctx(session, user_id, bot, CFG, now=late, scheduled_for=local(DAY, 7, 30))
        )
    assert (result.status, result.error_code) == ("skipped", "missed")
    assert [c["trigger"] for c in planning.calls] == ["morning"]
    assert bot.sent() == []


# --- monitoring changes folded into the briefing -----------------------------------------------


async def _change(
    session: AsyncSession,
    user_id: uuid.UUID,
    title: str,
    status: ChangeNotifyStatus,
    *,
    observed_at: datetime | None = None,
) -> uuid.UUID:
    row = ExternalChange(
        user_id=user_id,
        source=ChangeSource.GOOGLE_CALENDAR,
        entity_type="event",
        entity_key=uuid.uuid4().hex,
        change_kind=ChangeKind.UPDATED,
        fingerprint=uuid.uuid4().hex,
        importance=ChangeImportance.HIGH,
        observed_at=observed_at or MORNING - timedelta(hours=1),
        summary={"title": title},
        notify_status=status,
    )
    session.add(row)
    await session.flush()
    return row.id


async def _changes(session: AsyncSession, user_id: uuid.UUID) -> dict[uuid.UUID, ExternalChange]:
    rows = await session.scalars(
        select(ExternalChange)
        .where(ExternalChange.user_id == user_id)
        .execution_options(populate_existing=True)
    )
    return {r.id: r for r in rows.all()}


async def _four_changes(session: AsyncSession, user_id: uuid.UUID) -> dict[str, uuid.UUID]:
    ids = {
        status.value: await _change(session, user_id, f"Change {status.value}", status)
        for status in (
            ChangeNotifyStatus.PENDING,
            ChangeNotifyStatus.SUPPRESSED,
            ChangeNotifyStatus.IGNORED,
            ChangeNotifyStatus.NOTIFIED,
        )
    }
    await session.commit()
    return ids


async def test_sent_briefing_digests_pending_and_suppressed_changes_only(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bot = FakeBot()
    async with session_factory() as session:
        user_id = await make_owner(session)
        ids = await _four_changes(session, user_id)
        result = await run_morning(job_ctx(session, user_id, bot, CFG, now=MORNING))
        assert result.status == "succeeded", result
        row = await session.scalar(select(Notification).where(Notification.user_id == user_id))
        assert row is not None
        assert sorted(row.payload["change_ids"]) == sorted(
            [str(ids["pending"]), str(ids["suppressed"])]
        )
        changes = await _changes(session, user_id)
    for key in ("pending", "suppressed"):
        assert changes[ids[key]].notify_status is ChangeNotifyStatus.DIGESTED
        assert changes[ids[key]].notification_id == row.id
    assert changes[ids["ignored"]].notify_status is ChangeNotifyStatus.IGNORED
    assert changes[ids["notified"]].notify_status is ChangeNotifyStatus.NOTIFIED
    assert changes[ids["ignored"]].notification_id is None
    assert changes[ids["notified"]].notification_id is None
    assert "Change pending" in bot.texts[0] and "Change ignored" not in bot.texts[0]


async def test_failed_briefing_marks_no_change(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bot = FakeBot()
    bot.fail("send_message", TelegramForbiddenError("Forbidden: bot was blocked by the user"))
    async with session_factory() as session:
        user_id = await make_owner(session)
        ids = await _four_changes(session, user_id)
        result = await run_morning(job_ctx(session, user_id, bot, CFG, now=MORNING))
        assert result.status == "failed" and result.error_code
        changes = await _changes(session, user_id)
        assert changes[ids["pending"]].notify_status is ChangeNotifyStatus.PENDING
        assert changes[ids["suppressed"]].notify_status is ChangeNotifyStatus.SUPPRESSED
        assert all(c.notification_id is None for c in changes.values())
        # A re-run finds the FAILED row: still nothing marked, nothing resent.
        again = await run_morning(job_ctx(session, user_id, bot, CFG, now=MORNING))
        assert again.status == "failed"
        changes = await _changes(session, user_id)
        assert changes[ids["pending"]].notify_status is ChangeNotifyStatus.PENDING
    assert len(bot.sent()) == 1


async def test_queued_briefing_sent_by_rerun_digests_its_changes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bot = FakeBot()
    bot.fail("send_message", TelegramRateLimitError("Too Many Requests", retry_after=60))
    async with session_factory() as session:
        user_id = await make_owner(session)
        ids = await _four_changes(session, user_id)
        first = await run_morning(job_ctx(session, user_id, bot, CFG, now=MORNING))
        assert (first.status, first.error_code) == ("partial", "delivery_queued")
        changes = await _changes(session, user_id)
        assert changes[ids["pending"]].notify_status is ChangeNotifyStatus.PENDING

        later = MORNING + timedelta(minutes=5)
        second = await run_morning(job_ctx(session, user_id, bot, CFG, now=later))
        assert (second.status, second.error_code) == ("skipped", "already_sent")
        changes = await _changes(session, user_id)
        row = await session.scalar(select(Notification).where(Notification.user_id == user_id))
        assert row is not None and row.status is NotificationStatus.SENT
        for key in ("pending", "suppressed"):
            assert changes[ids[key]].notify_status is ChangeNotifyStatus.DIGESTED
            assert changes[ids[key]].notification_id == row.id
        assert changes[ids["ignored"]].notify_status is ChangeNotifyStatus.IGNORED
        # Never sent twice.
        third = await run_morning(job_ctx(session, user_id, bot, CFG, now=later))
        assert third.error_code == "already_sent"
    deliveries = [c for c in bot.calls if c.method == "send_message"]
    assert len(deliveries) == 2  # the rate-limited attempt, then the delivery


async def test_briefing_delivered_by_deliver_due_is_not_repeated_next_day(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bot = FakeBot()
    bot.fail("send_message", TelegramRateLimitError("Too Many Requests", retry_after=60))
    async with session_factory() as session:
        user_id = await make_owner(session)
        ids = await _four_changes(session, user_id)
        first = await run_morning(job_ctx(session, user_id, bot, CFG, now=MORNING))
        assert first.error_code == "delivery_queued"

        later = MORNING + timedelta(minutes=2)
        service = NotificationService(session, CFG, bot, now=lambda: later)
        assert await service.deliver_due() == 1
        row = await session.scalar(select(Notification).where(Notification.user_id == user_id))
        assert row is not None and row.status is NotificationStatus.SENT
        changes = await _changes(session, user_id)
        assert changes[ids["pending"]].notify_status is ChangeNotifyStatus.PENDING  # not yet

        next_day = DAY + timedelta(days=1)
        tomorrow = local(next_day, 7, 35)
        result = await run_morning(
            job_ctx(session, user_id, bot, CFG, now=tomorrow, run_key=next_day.isoformat())
        )
        assert result.status == "succeeded", result
        changes = await _changes(session, user_id)
        for key in ("pending", "suppressed"):
            assert changes[ids[key]].notify_status is ChangeNotifyStatus.DIGESTED
            assert changes[ids[key]].notification_id == row.id
        new = await session.scalar(
            select(Notification).where(
                Notification.dedupe_key == f"briefing:morning:{next_day.isoformat()}"
            )
        )
        assert new is not None and new.payload["change_ids"] == []
    assert "Change pending" not in bot.texts[-1]


def test_change_ids_of_drops_malformed_entries() -> None:
    good = uuid.uuid4()
    row = Notification(payload={"change_ids": [str(good), "nope", 7]})
    assert change_ids_of(row) == [good]
    assert change_ids_of(Notification(payload={"change_ids": "x"})) == []
    assert change_ids_of(Notification(payload=None)) == []


# --- _sent_result and _finish_existing --------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "summary", "expected"),
    [
        (NotificationStatus.SENT, None, ("succeeded", None)),
        (NotificationStatus.FAILED, "forbidden: bot was blocked", ("failed", "forbidden")),
        (NotificationStatus.FAILED, None, ("failed", "delivery_failed")),
        (NotificationStatus.UNKNOWN, "timeout", ("partial", "delivery_unknown")),
        (NotificationStatus.QUEUED, None, ("partial", "delivery_queued")),
    ],
)
def test_sent_result_maps_statuses(
    status: NotificationStatus, summary: str | None, expected: tuple[str, str | None]
) -> None:
    row = Notification(status=status, error_summary=summary)
    result = _sent_result(row, 3, extra=1)
    assert (result.status, result.error_code) == expected
    assert result.items == 3 and result.details["extra"] == 1


async def test_finish_existing_unknown_is_partial_and_never_resent(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bot = FakeBot()
    bot.fail("send_message", TelegramTimeoutError("timed out"))
    async with session_factory() as session:
        user_id = await make_owner(session)
        task = await make_task(session, user_id, "Reading")
        await make_plan(session, user_id, DAY, [(task, 14, 15, 60)])
        await session.commit()
        first = await run_checkin(job_ctx(session, user_id, bot, CFG, now=EVENING))
        assert (first.status, first.error_code) == ("partial", "delivery_unknown")
        again = await run_checkin(job_ctx(session, user_id, bot, CFG, now=EVENING, force=True))
        assert (again.status, again.error_code) == ("partial", "delivery_unknown")
        assert again.details["already_exists"] is True
    assert len(bot.sent()) == 1


# --- check-in gates ------------------------------------------------------------------------------


async def _checkin_user(session: AsyncSession, *, linked: bool = True, **prefs: Any) -> uuid.UUID:
    user_id = await make_owner(session, linked=linked)
    if prefs:
        session.add(PlanningPreferences(user_id=user_id, **prefs))
    task = await make_task(session, user_id, "Reading")
    await make_plan(session, user_id, DAY, [(task, 14, 15, 60)])
    await session.commit()
    return user_id


async def test_checkin_gates(session_factory: async_sessionmaker[AsyncSession]) -> None:
    bot = FakeBot()
    async with session_factory() as session:
        quiet = await _checkin_user(
            session, quiet_hours_start=time(21, 0), quiet_hours_end=time(7, 0)
        )
        result = await run_checkin(job_ctx(session, quiet, bot, CFG, now=EVENING))
        assert (result.status, result.error_code) == ("skipped", "quiet_hours")
        assert result.retry_after_seconds == pytest.approx((9 * 60 + 55) * 60)

        capped = await _checkin_user(session, max_proactive_per_day=1)
        session.add(
            Notification(
                user_id=capped,
                channel="telegram",
                notification_type=NotificationType.BRIEFING,
                title="x",
                message="x",
                status=NotificationStatus.SENT,
                attempts=1,
                created_at=local(DAY, 7, 35),
            )
        )
        await session.commit()
        result = await run_checkin(job_ctx(session, capped, bot, CFG, now=EVENING))
        assert (result.status, result.error_code) == ("skipped", "proactive_cap")

        disabled = await _checkin_user(session, evening_checkin_enabled=False)
        result = await run_checkin(job_ctx(session, disabled, bot, CFG, now=EVENING))
        assert (result.status, result.error_code) == ("skipped", "disabled")

        user_id = await _checkin_user(session)
        after_cutoff = local(DAY + timedelta(days=1), 2, 5)
        result = await run_checkin(
            job_ctx(session, user_id, bot, CFG, now=after_cutoff, scheduled_for=after_cutoff)
        )
        assert (result.status, result.error_code) == ("skipped", "missed")
        too_late = local(DAY, 22, 30)
        result = await run_checkin(
            job_ctx(
                session,
                user_id,
                bot,
                CFG,
                now=too_late,
                scheduled_for=too_late - timedelta(minutes=181),
            )
        )
        assert (result.status, result.error_code) == ("skipped", "missed")
        just_in_time = await run_checkin(
            job_ctx(
                session,
                user_id,
                bot,
                CFG,
                now=too_late,
                scheduled_for=too_late - timedelta(minutes=179),
            )
        )
        assert just_in_time.status == "succeeded"

        unlinked = await _checkin_user(session, linked=False)
        result = await run_checkin(job_ctx(session, unlinked, bot, CFG, now=EVENING))
        assert (result.status, result.error_code) == ("skipped", "telegram_not_linked")
    assert len(bot.sent()) == 1


async def test_morning_disabled_is_skipped(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bot = FakeBot()
    async with session_factory() as session:
        user_id = await make_owner(session)
        session.add(PlanningPreferences(user_id=user_id, morning_briefing_enabled=False))
        await session.commit()
        result = await run_morning(job_ctx(session, user_id, bot, CFG, now=MORNING))
    assert (result.status, result.error_code) == ("skipped", "disabled")
    assert bot.sent() == []


# --- report delivery gates -----------------------------------------------------------------------


async def _report_count(session: AsyncSession, user_id: uuid.UUID) -> int:
    return int(
        await session.scalar(
            select(func.count()).select_from(DailyReport).where(DailyReport.user_id == user_id)
        )
        or 0
    )


async def test_report_telegram_gates_still_save_the_report(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bot = FakeBot()
    report_time = local(DAY, 22, 0)
    async with session_factory() as session:
        quiet = await _checkin_user(
            session,
            daily_report_telegram=True,
            quiet_hours_start=time(21, 30),
            quiet_hours_end=time(7, 0),
        )
        capped = await _checkin_user(session, daily_report_telegram=True, max_proactive_per_day=1)
        session.add(
            Notification(
                user_id=capped,
                channel="telegram",
                notification_type=NotificationType.BRIEFING,
                title="x",
                message="x",
                status=NotificationStatus.SENT,
                attempts=1,
                created_at=local(DAY, 7, 35),
            )
        )
        late = await _checkin_user(session, daily_report_telegram=True)
        unlinked = await _checkin_user(session, linked=False, daily_report_telegram=True)
        await session.commit()
        cases = [
            (quiet, report_time, "quiet_hours"),
            (capped, report_time, "proactive_cap"),
            (late, report_time - timedelta(minutes=121), "too_late"),
            (unlinked, report_time, "not_linked"),
        ]
        for user_id, scheduled, expected in cases:
            result = await run_report(
                job_ctx(session, user_id, bot, CFG, now=report_time, scheduled_for=scheduled)
            )
            assert result.status == "succeeded", (expected, result)
            assert result.details["telegram"] == expected
            assert result.details["revision"] == 1
            assert await _report_count(session, user_id) == 1
            report = await session.scalar(select(DailyReport).where(DailyReport.user_id == user_id))
            assert report is not None and report.notification_id is None
    assert bot.sent() == []


async def test_report_failed_delivery_is_partial_and_report_kept(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bot = FakeBot()
    bot.fail("send_message", TelegramForbiddenError("Forbidden: bot was blocked by the user"))
    async with session_factory() as session:
        user_id = await _checkin_user(session, daily_report_telegram=True)
        result = await run_report(job_ctx(session, user_id, bot, CFG, now=local(DAY, 22, 0)))
        assert result.status == "partial" and result.error_code
        assert result.details["revision"] == 1
        report = await session.scalar(
            select(DailyReport)
            .where(DailyReport.user_id == user_id)
            .execution_options(populate_existing=True)
        )
        assert report is not None and report.notification_id is not None

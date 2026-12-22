"""Phase 6 hooks for Google Calendar changes made outside the monitoring job: approved
calendar writes (update/delete/create) and any ``SyncCoordinator`` run recompute the event's
scheduled reminders (``on_target_changed``) and mark daily plans dirty (``mark_plans_dirty``).
Also the calendar-write preview/etag hardening (M2, L2, L3).

Every Google request goes through ``FakeHttp``; nothing reaches the network.
"""

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from app.agent.approvals import ApprovalService, create_approval
from app.agent.policy import PermissionPolicy
from app.agent.tools import calendar_write as tools
from app.agent.tools.base import ToolError
from app.agent.tools.registry import ToolRegistry
from app.core.config import Settings
from app.domain.contracts import ReminderSpec, TargetRef
from app.integrations import sync as sync_module
from app.integrations.google.calendar_write import EventSpec, apply_write_hooks
from app.integrations.sync import SyncCoordinator, apply_calendar_change_hooks
from app.models import (
    ApprovalStatus,
    CalendarEvent,
    Reminder,
    ReminderKind,
    ReminderStatus,
    ReminderTargetType,
    Schedule,
    User,
)
from app.reminders.service import ReminderService
from app.utils.time import ensure_aware
from tests.fakes import FIXED_NOW, fixed_now, make_user
from tests.google_fakes import FakeHttp, connect_google, google_settings, use_google
from tests.test_google_calendar import LIST_URL, cal_entry, events_url, page, timed
from tests.test_google_calendar_write import (
    EVENTS,
    connect,
    ctx_for,
    echo,
    event_url,
    stored_event,
    times,
    writer_for,
)

# FIXED_NOW is 2026-12-22 06:30 UTC; every event below starts at 04:00 UTC (10:00 Dhaka),
# so its date is the same in UTC and in Asia/Dhaka.
EVENT_START = datetime(2026, 12, 24, 4, 0, tzinfo=UTC)


@pytest.fixture
def settings() -> Settings:
    return google_settings()


@pytest.fixture
async def user(db_session: AsyncSession) -> User:
    return await make_user(db_session)


async def add_plans(session: AsyncSession, user: User, *days: int) -> dict[int, Schedule]:
    plans = {d: Schedule(user_id=user.id, plan_date=date(2026, 12, d)) for d in days}
    session.add_all(plans.values())
    await session.commit()
    return plans


async def dirty_days(session: AsyncSession, user: User) -> set[int]:
    rows = await session.scalars(
        select(Schedule)
        .where(Schedule.user_id == user.id)
        .execution_options(populate_existing=True)
    )
    return {r.plan_date.day for r in rows.all() if r.needs_regeneration}


async def add_reminder(
    session: AsyncSession, settings: Settings, user: User, event_id: uuid.UUID
) -> uuid.UUID:
    outcome = await ReminderService(session, settings, user.id, now=FIXED_NOW).create(
        ReminderSpec(
            TargetRef(ReminderTargetType.CALENDAR_EVENT, event_id),
            ReminderKind.MEETING,
            offsets_minutes=(30,),
        ),
        commit=True,
    )
    [reminder] = outcome.reminders
    return reminder.id


async def reminder(session: AsyncSession, reminder_id: uuid.UUID) -> Reminder:
    row = await session.scalar(
        select(Reminder).where(Reminder.id == reminder_id).execution_options(populate_existing=True)
    )
    assert row is not None
    return row


async def approve(
    session: AsyncSession,
    settings: Settings,
    user: User,
    name: str,
    args: Any,
    *,
    preview: dict[str, Any] | None = None,
) -> Any:
    registry = ToolRegistry(tools.TOOLS)
    spec = registry.get(name)
    assert spec is not None
    approval = await create_approval(
        session,
        user_id=user.id,
        conversation_id=None,
        tool=spec,
        arguments=args.model_dump(mode="json"),
        ttl=timedelta(hours=1),
        now=FIXED_NOW,
        preview=preview if preview is not None else {"etag": '"3000000000000000"'},
    )
    await session.commit()
    return await ApprovalService(
        session, user.id, settings, registry, PermissionPolicy(), now=fixed_now
    ).approve(approval.id)


# --- H1: calendar writes ------------------------------------------------------------------------


async def test_approved_update_retimes_reminder_and_marks_plans_dirty(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    integration = await connect(db_session, user, settings)
    row = await stored_event(db_session, user, integration, start=EVENT_START)
    reminder_id = await add_reminder(db_session, settings, user, row.id)
    assert ensure_aware((await reminder(db_session, reminder_id)).remind_at) == (
        EVENT_START - timedelta(minutes=30)
    )
    await add_plans(db_session, user, 22, 23, 24, 26)

    http = FakeHttp().add(
        "PATCH", event_url("abc123"), handler=echo(id="abc123", summary="Dentist")
    )
    args = tools.UpdateCalendarEventArgs.model_validate(
        {"event_id": str(row.id), "date": "2026-12-26"}
    )
    with use_google(http):
        done = await approve(db_session, settings, user, "update_calendar_event", args)

    assert done.status is ApprovalStatus.EXECUTED, done.error_message
    moved = EVENT_START + timedelta(days=2)
    stored = await db_session.scalar(
        select(CalendarEvent)
        .where(CalendarEvent.id == row.id)
        .execution_options(populate_existing=True)
    )
    assert stored is not None and ensure_aware(stored.starts_at) == moved
    rem = await reminder(db_session, reminder_id)
    assert rem.status == ReminderStatus.SCHEDULED
    assert ensure_aware(rem.remind_at) == moved - timedelta(minutes=30)
    # min(old local date 24, new local date 26): today and tomorrow stay clean.
    assert await dirty_days(db_session, user) == {24, 26}


async def test_approved_delete_cancels_reminders_and_marks_plans_dirty(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    integration = await connect(db_session, user, settings)
    row = await stored_event(db_session, user, integration, start=EVENT_START)
    reminder_id = await add_reminder(db_session, settings, user, row.id)
    await add_plans(db_session, user, 23, 24, 25)

    http = FakeHttp().add("DELETE", event_url("abc123"), handler=lambda r: httpx.Response(204))
    args = tools.DeleteCalendarEventArgs(event_id=row.id)
    with use_google(http):
        done = await approve(db_session, settings, user, "delete_calendar_event", args)

    assert done.status is ApprovalStatus.EXECUTED, done.error_message
    rem = await reminder(db_session, reminder_id)
    assert rem.status == ReminderStatus.CANCELLED
    assert await dirty_days(db_session, user) == {24, 25}


async def test_create_marks_plans_dirty_from_the_event_date(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    await connect(db_session, user, settings)
    await add_plans(db_session, user, 22, 23, 24)
    client, writer = await writer_for(db_session, user, settings)
    http = FakeHttp().add("POST", EVENTS, handler=echo())
    with use_google(http):
        async with client:
            result = await writer.create(EventSpec(title="Dentist", times=times(23)), seed="s")
    assert result.row is not None and result.created
    assert await apply_write_hooks(db_session, settings, user.id, result, now=FIXED_NOW)
    await db_session.commit()  # the caller commits (the approval flow does)
    assert await dirty_days(db_session, user) == {23, 24}


async def test_write_hook_failure_keeps_the_write(
    db_session: AsyncSession,
    user: User,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    integration = await connect(db_session, user, settings)
    row = await stored_event(db_session, user, integration, start=EVENT_START)
    await add_reminder(db_session, settings, user, row.id)
    await add_plans(db_session, user, 24)

    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("secret detail")

    monkeypatch.setattr(sync_module, "on_target_changed", boom)
    http = FakeHttp().add("DELETE", event_url("abc123"), handler=lambda r: httpx.Response(204))
    with use_google(http), capture_logs() as logs:
        result = await tools.delete_calendar_event(
            ctx_for(db_session, user, settings), tools.DeleteCalendarEventArgs(event_id=row.id)
        )
    assert result["status"] == "deleted"
    assert row.status == "cancelled"
    failed = [e for e in logs if e["event"] == "calendar_change_hooks_failed"]
    assert failed and failed[0]["error_type"] == "RuntimeError"
    assert "secret detail" not in str(logs)
    await db_session.commit()
    assert await dirty_days(db_session, user) == set()  # the savepoint was rolled back


# --- H2: SyncCoordinator (not the monitoring job) ------------------------------------------------


def calendar_http(*pages: dict[str, Any]) -> FakeHttp:
    http = FakeHttp()
    http.add("GET", LIST_URL, json={"items": [cal_entry("primary", primary=True)]})
    for body in pages:
        http.add("GET", events_url("primary"), json=body)
    return http


async def test_coordinator_sync_moving_an_event_retimes_reminder_and_dirties_plans(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    await connect_google(db_session, user, settings)
    http = calendar_http(
        page(
            [timed("e1", "Standup", "2026-12-24T04:00:00Z", "2026-12-24T05:00:00Z")],
            cursor="sync-1",
        ),
        page(
            [timed("e1", "Standup", "2026-12-27T04:00:00Z", "2026-12-27T05:00:00Z")],
            cursor="sync-2",
        ),
    )
    coordinator = SyncCoordinator(db_session, settings, user.id, now=fixed_now)
    with use_google(http):
        first = await coordinator.sync(["calendar"])
    assert first.results[0].outcome == "succeeded"
    event = await db_session.scalar(select(CalendarEvent).where(CalendarEvent.user_id == user.id))
    assert event is not None
    reminder_id = await add_reminder(db_session, settings, user, event.id)
    await add_plans(db_session, user, 21, 22, 27)
    assert await dirty_days(db_session, user) == set()

    with use_google(http):
        second = await coordinator.sync(["calendar"])

    assert second.results[0].changed_item_ids == [event.id]
    rem = await reminder(db_session, reminder_id)
    assert ensure_aware(rem.remind_at) == datetime(2026, 12, 27, 3, 30, tzinfo=UTC)
    # The old time is unknown after a sync: dirty from the local today (never the past).
    assert await dirty_days(db_session, user) == {22, 27}

    # Running the hooks again (as monitoring's observe_sync would) is harmless.
    assert await apply_calendar_change_hooks(
        db_session, settings, user.id, [event.id], now=FIXED_NOW
    )
    await db_session.commit()
    again = await reminder(db_session, reminder_id)
    assert ensure_aware(again.remind_at) == datetime(2026, 12, 27, 3, 30, tzinfo=UTC)
    assert again.status == ReminderStatus.SCHEDULED
    assert await dirty_days(db_session, user) == {22, 27}


async def test_coordinator_sync_cancelled_event_cancels_reminders(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    await connect_google(db_session, user, settings)
    http = calendar_http(
        page(
            [timed("e1", "Standup", "2026-12-24T04:00:00Z", "2026-12-24T05:00:00Z")],
            cursor="sync-1",
        ),
        page([{"id": "e1", "status": "cancelled"}], cursor="sync-2"),
    )
    coordinator = SyncCoordinator(db_session, settings, user.id, now=fixed_now)
    with use_google(http):
        await coordinator.sync(["calendar"])
        event = await db_session.scalar(
            select(CalendarEvent).where(CalendarEvent.user_id == user.id)
        )
        assert event is not None
        reminder_id = await add_reminder(db_session, settings, user, event.id)
        await coordinator.sync(["calendar"])
    assert (await reminder(db_session, reminder_id)).status == ReminderStatus.CANCELLED


async def test_coordinator_hook_failure_does_not_break_the_sync(
    db_session: AsyncSession,
    user: User,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await connect_google(db_session, user, settings)
    await add_plans(db_session, user, 22)

    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("secret detail")

    monkeypatch.setattr(sync_module, "mark_plans_dirty", boom)
    http = calendar_http(
        page(
            [timed("e1", "Standup", "2026-12-24T04:00:00Z", "2026-12-24T05:00:00Z")],
            cursor="sync-1",
        )
    )
    with use_google(http), capture_logs() as logs:
        report = await SyncCoordinator(db_session, settings, user.id, now=fixed_now).sync(
            ["calendar"]
        )
    assert report.results[0].outcome == "succeeded"
    assert len(report.results[0].new_item_ids) == 1
    failed = [e for e in logs if e["event"] == "calendar_change_hooks_failed"]
    assert failed and failed[0]["error_type"] == "RuntimeError"
    assert "secret detail" not in str(logs)
    stored = await db_session.scalar(select(CalendarEvent).where(CalendarEvent.user_id == user.id))
    assert stored is not None  # the synced rows are kept
    assert await dirty_days(db_session, user) == set()


# --- previews and the approved etag (M2, L2, L3) ------------------------------------------------


LONG_DESCRIPTION = "Bring the X-ray results. " * 30  # 750 characters


async def test_create_preview_shows_the_description(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    await connect(db_session, user, settings)
    args = tools.CreateCalendarEventArgs.model_validate(
        {
            "title": "Dentist",
            "date": "2026-12-24",
            "start_time": "10:00",
            "end_time": "11:00",
            "description": LONG_DESCRIPTION,
        }
    )
    preview = await tools.preview_create(ctx_for(db_session, user, settings), args)
    text = preview["description"]
    assert text.startswith("Bring the X-ray results.") and text.endswith("…")
    assert len(text) == tools.PREVIEW_DESCRIPTION_CHARS
    short = args.model_copy(update={"description": "Short note"})
    assert (await tools.preview_create(ctx_for(db_session, user, settings), short))[
        "description"
    ] == "Short note"


async def test_update_preview_shows_new_description_and_real_calendar(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    integration = await connect(db_session, user, settings)
    row = await stored_event(db_session, user, integration)
    ctx = ctx_for(db_session, user, settings)
    preview = await tools.preview_update(
        ctx, tools.UpdateCalendarEventArgs(event_id=row.id, description=LONG_DESCRIPTION)
    )
    assert preview["changes"] == ["description"]
    assert preview["new_description"].endswith("…")
    assert len(preview["new_description"]) == tools.PREVIEW_DESCRIPTION_CHARS
    assert preview["calendar"] == "primary"  # the cached primary calendar id
    cleared = await tools.preview_update(
        ctx, tools.UpdateCalendarEventArgs(event_id=row.id, description="")
    )
    assert cleared["new_description"] == "(cleared)"

    # An event of another (owned) calendar shows that calendar's real id, not "primary".
    team = "team@group.calendar.google.com"
    row.calendar_id = team
    row.external_id = f"{team}/abc123"
    await db_session.commit()
    preview = await tools.preview_update(
        ctx, tools.UpdateCalendarEventArgs(event_id=row.id, title="New")
    )
    assert preview["calendar"] == team
    deleting = await tools.preview_delete(ctx, tools.DeleteCalendarEventArgs(event_id=row.id))
    assert deleting["calendar"] == team


async def test_telegram_renders_description_preview_keys(
    db_session: AsyncSession, user: User, settings: Settings
) -> None:
    from app.telegram.approvals import render_preview

    lines = render_preview(
        {"title": "Dentist", "description": "Bring X-ray", "new_description": "(cleared)"}
    )
    assert "Description: Bring X-ray" in lines
    assert "New description: (cleared)" in lines


@pytest.mark.parametrize("tool_name", ["update_calendar_event", "delete_calendar_event"])
async def test_approved_preview_without_etag_is_refused(
    db_session: AsyncSession, user: User, settings: Settings, tool_name: str
) -> None:
    integration = await connect(db_session, user, settings)
    row = await stored_event(db_session, user, integration, start=EVENT_START)
    args: Any = (
        tools.UpdateCalendarEventArgs(event_id=row.id, title="New")
        if tool_name == "update_calendar_event"
        else tools.DeleteCalendarEventArgs(event_id=row.id)
    )
    http = FakeHttp()  # any request fails the test: nothing may reach Google
    with use_google(http):
        done = await approve(db_session, settings, user, tool_name, args, preview={"etag": None})
    assert done.status is ApprovalStatus.FAILED
    assert "event_changed" in (done.error_message or "")
    assert http.requests == []
    await db_session.refresh(row)
    assert row.status == "confirmed" and row.title == "Dentist"

    handler = tools.update_calendar_event if tool_name == "update_calendar_event" else None
    if handler is not None:
        with pytest.raises(ToolError, match="event_changed"):
            await handler(ctx_for(db_session, user, settings, approval_id=done.id), args)

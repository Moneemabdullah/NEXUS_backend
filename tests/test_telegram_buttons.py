"""Telegram buttons: quick-reply keyboard, /tasks per-task buttons, view/follow-up buttons."""

from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    ActivityType,
    AgentActivity,
    AutonomyLevel,
    Priority,
    Task,
    TaskStatus,
    User,
    UserProfile,
)
from app.telegram import commands, handler
from tests.fakes import FIXED_NOW, FakeProvider, make_user, text
from tests.telegram_fakes import STRANGER_TG_ID, FakeBot
from tests.test_telegram_handler import answers, make_deps, owner, press, send


def callbacks(markup: dict[str, Any] | None) -> list[str]:
    assert markup is not None
    return [b["callback_data"] for row in markup["inline_keyboard"] for b in row]


async def add_task(session: AsyncSession, user: User, title: str, **fields: Any) -> Task:
    task = Task(user_id=user.id, title=title, **fields)
    session.add(task)
    await session.commit()
    return task


async def reload_task(session: AsyncSession, task: Task) -> Task:
    fresh = await session.scalar(
        select(Task).where(Task.id == task.id).execution_options(populate_existing=True)
    )
    assert fresh is not None
    return fresh


# --- quick-reply keyboard -------------------------------------------------------------------


async def test_start_and_help_show_quick_keyboard(db_session: AsyncSession) -> None:
    await owner(db_session)
    bot = FakeBot()
    deps = make_deps(db_session, bot=bot)
    await send(deps, 1, "/start")
    await send(deps, 2, "/help")
    for sent in bot.sent("send_message"):
        markup = sent["reply_markup"]
        labels = [b["text"] for row in markup["keyboard"] for b in row]
        assert labels == list(commands.QUICK_BUTTONS)
        assert markup["is_persistent"] is True


async def test_quick_button_text_runs_the_command(db_session: AsyncSession) -> None:
    await owner(db_session)
    bot, provider = FakeBot(), FakeProvider()
    deps = make_deps(db_session, bot=bot, provider=provider)
    assert await send(deps, 1, "📋 Tasks") == "command:/tasks"
    assert await send(deps, 2, "📅 Today") == "command:/today"
    assert provider.calls == []


async def test_quick_button_text_from_stranger_is_not_a_command(db_session: AsyncSession) -> None:
    await owner(db_session)
    bot = FakeBot()
    outcome = await send(make_deps(db_session, bot=bot), 1, "📋 Tasks", user_id=STRANGER_TG_ID)
    assert outcome == "ignored:unlinked"


# --- /tasks buttons --------------------------------------------------------------------------


async def test_tasks_have_numbered_lines_and_buttons(db_session: AsyncSession) -> None:
    user, _ = await owner(db_session)
    first = await add_task(db_session, user, "Write report", due_at=FIXED_NOW + timedelta(hours=2))
    second = await add_task(db_session, user, "A very long task title that keeps going on")
    bot = FakeBot()
    assert await send(make_deps(db_session, bot=bot), 1, "/tasks") == "command:/tasks"
    (sent,) = bot.sent("send_message")
    assert "1. 🟡 Write report" in sent["text"] and "2. 🟡 A very long" in sent["text"]
    assert callbacks(sent["reply_markup"]) == [
        f"tsk:d:{first.id.hex}",
        f"tsk:t:{first.id.hex}",
        f"tsk:d:{second.id.hex}",
        f"tsk:t:{second.id.hex}",
        "v:tasks",
        "v:today",
    ]
    labels = [b["text"] for row in sent["reply_markup"]["inline_keyboard"] for b in row]
    assert labels[2] == "✅ 2. A very long task titl…"
    assert all(len(c.encode()) <= 64 for c in callbacks(sent["reply_markup"]))


async def test_buttons_are_capped(db_session: AsyncSession) -> None:
    user, _ = await owner(db_session)
    for i in range(commands.MAX_TASK_BUTTONS + 3):
        await add_task(db_session, user, f"Task {i}")
    bot = FakeBot()
    await send(make_deps(db_session, bot=bot), 1, "/tasks")
    rows = bot.sent("send_message")[-1]["reply_markup"]["inline_keyboard"]
    assert len(rows) == commands.MAX_TASK_BUTTONS + 1


async def test_done_button_completes_task_audits_and_refreshes(db_session: AsyncSession) -> None:
    user, _ = await owner(db_session)
    task = await add_task(db_session, user, "Pay rent")
    bot = FakeBot()
    outcome = await press(make_deps(db_session, bot=bot), f"tsk:d:{task.id.hex}")
    assert outcome == "callback:task:done"
    assert answers(bot) == ["✅ Marked as done"]
    fresh = await reload_task(db_session, task)
    assert fresh.status is TaskStatus.DONE and fresh.completed_at is not None
    (edit,) = bot.sent("edit_message_text")
    assert "no pending tasks" in edit["text"]
    assert callbacks(edit["reply_markup"]) == ["v:tasks", "v:today"]
    audited = await db_session.scalar(
        select(AgentActivity).where(
            AgentActivity.activity_type == ActivityType.TOOL_EXECUTION,
            AgentActivity.tool_name == "update_task_status",
        )
    )
    assert audited is not None


async def test_tomorrow_button_keeps_local_time(db_session: AsyncSession) -> None:
    zone = ZoneInfo("Asia/Dhaka")  # the default timezone
    user, _ = await owner(db_session)
    due = FIXED_NOW + timedelta(hours=2)
    timed = await add_task(db_session, user, "Timed", due_at=due)
    untimed = await add_task(db_session, user, "Untimed")
    bot = FakeBot()
    deps = make_deps(db_session, bot=bot)
    assert await press(deps, f"tsk:t:{timed.id.hex}") == "callback:task:tomorrow"
    assert await press(deps, f"tsk:t:{untimed.id.hex}") == "callback:task:tomorrow"
    local_due = due.astimezone(zone)
    assert answers(bot) == [
        f"⏰ Moved to tomorrow {local_due:%H:%M}",
        "⏰ Moved to tomorrow 09:00",
    ]
    tomorrow = FIXED_NOW.astimezone(zone).date() + timedelta(days=1)
    moved = (await reload_task(db_session, timed)).due_at
    assert moved is not None
    assert moved.astimezone(UTC) == datetime.combine(
        tomorrow, local_due.time(), tzinfo=zone
    ).astimezone(UTC)
    defaulted = (await reload_task(db_session, untimed)).due_at
    assert defaulted is not None
    assert defaulted.astimezone(UTC) == datetime.combine(
        tomorrow, time(9, 0), tzinfo=zone
    ).astimezone(UTC)


async def test_task_button_for_another_users_task_changes_nothing(db_session: AsyncSession) -> None:
    await owner(db_session)
    bob = await make_user(db_session)
    task = await add_task(db_session, bob, "Bob's task")
    bot = FakeBot()
    outcome = await press(make_deps(db_session, bot=bot), f"tsk:d:{task.id.hex}")
    assert outcome == "callback:task:done:refused"
    assert answers(bot) == ["That task no longer exists or couldn't be updated."]
    assert (await reload_task(db_session, task)).status is TaskStatus.TODO
    assert bot.sent("edit_message_text") == []


async def test_task_button_respects_suggest_only_autonomy(db_session: AsyncSession) -> None:
    user, _ = await owner(db_session)
    db_session.add(UserProfile(user_id=user.id, autonomy_level=AutonomyLevel.SUGGEST_ONLY))
    task = await add_task(db_session, user, "Guarded", priority=Priority.HIGH)
    bot = FakeBot()
    outcome = await press(make_deps(db_session, bot=bot), f"tsk:d:{task.id.hex}")
    assert outcome == "callback:task:done:refused"
    assert "requires approval" in str(answers(bot)[0])
    assert (await reload_task(db_session, task)).status is TaskStatus.TODO


async def test_task_button_from_stranger_is_unauthorized(db_session: AsyncSession) -> None:
    user, _ = await owner(db_session)
    task = await add_task(db_session, user, "Mine")
    bot = FakeBot()
    deps = make_deps(db_session, bot=bot)
    outcome = await press(deps, f"tsk:d:{task.id.hex}", user_id=STRANGER_TG_ID)
    assert outcome == "ignored:callback_unauthorized"
    assert (await reload_task(db_session, task)).status is TaskStatus.TODO


async def test_malformed_task_callback_is_stale(db_session: AsyncSession) -> None:
    await owner(db_session)
    bot = FakeBot()
    deps = make_deps(db_session, bot=bot)
    for data in ("tsk:x:" + "0" * 32, "tsk:d:not-a-uuid", "tsk:d:" + "g" * 32):
        assert await press(deps, data) == "ignored:callback_unknown"
    assert answers(bot) == ["This button is no longer valid"] * 3


# --- view and follow-up buttons --------------------------------------------------------------


async def test_today_has_view_buttons(db_session: AsyncSession) -> None:
    await owner(db_session)
    bot = FakeBot()
    await send(make_deps(db_session, bot=bot), 1, "/today")
    assert callbacks(bot.sent("send_message")[-1]["reply_markup"]) == ["v:tasks", "v:today"]


async def test_view_button_edits_in_place(db_session: AsyncSession) -> None:
    await owner(db_session)
    bot = FakeBot()
    assert await press(make_deps(db_session, bot=bot), "v:today") == "callback:view:today"
    (edit,) = bot.sent("edit_message_text")
    assert edit["text"].startswith("<b>Today")
    assert bot.sent("send_message") == []


async def test_new_view_button_sends_new_message(db_session: AsyncSession) -> None:
    await owner(db_session)
    bot = FakeBot()
    assert await press(make_deps(db_session, bot=bot), "n:tasks") == "callback:view:tasks"
    assert bot.sent("edit_message_text") == []
    (sent,) = bot.sent("send_message")
    assert "no pending tasks" in sent["text"]


async def test_briefing_fallback_has_today_buttons(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without the briefing builder, /briefing falls back to the deterministic /today view.
    monkeypatch.setattr(handler, "_optional", lambda module, name: None)
    await owner(db_session)
    bot, provider = FakeBot(), FakeProvider([text("unused")])
    outcome = await send(make_deps(db_session, bot=bot, provider=provider), 1, "/briefing")
    assert outcome == "command:/briefing:fallback:unavailable"
    (sent,) = bot.sent("send_message")
    assert "isn't available" in sent["text"] and "Today" in sent["text"]
    assert callbacks(sent["reply_markup"]) == ["v:tasks", "v:today"]
    assert provider.calls == []


async def test_ordinary_reply_has_no_buttons(db_session: AsyncSession) -> None:
    await owner(db_session)
    bot, provider = FakeBot(), FakeProvider([text("Hi!")])
    await send(make_deps(db_session, bot=bot, provider=provider), 1, "hello")
    assert bot.sent("send_message")[0]["reply_markup"] is None

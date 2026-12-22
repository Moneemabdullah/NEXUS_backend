"""Evening check-in: items, server-side reference resolution, each natural-language reply
case through the ``record_checkin`` tool, carry-over (due dates preserved), buttons and a
full agent turn replying to a check-in."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.policy import PermissionPolicy
from app.agent.tools.base import ToolError
from app.agent.tools.checkin import TOOLS, RecordCheckinArgs, record_checkin_tool
from app.agent.tools.registry import ToolRegistry
from app.briefings.checkin import (
    apply_button,
    build_checkin,
    checkin_state,
    latest_proactive,
    parse_checkin_callback,
)
from app.briefings.render import render_checkin
from app.models import (
    AutonomyLevel,
    PlanBlock,
    PlanBlockStatus,
    Schedule,
    Task,
    TaskStatus,
    UserProfile,
)
from tests.test_briefings_support import (
    DAY,
    EVENING,
    FakePlanning,
    local,
    make_owner,
    make_plan,
    make_sent_notification,
    make_task,
    settings,
    tool_ctx,
    use_planning,
)

CFG = settings()


async def _setup(session: AsyncSession) -> dict[str, Any]:
    """Three planned tasks (essay, reading, assignment) and the sent check-in."""
    user_id = await make_owner(session)
    due = local(DAY + timedelta(days=2), 23, 59)
    essay = await make_task(session, user_id, "Essay", due_at=due)
    reading = await make_task(session, user_id, "Reading")
    assignment = await make_task(session, user_id, "Math assignment", due_at=local(DAY, 23))
    plan, blocks = await make_plan(
        session,
        user_id,
        DAY,
        [(essay, 10, 11, 60), (reading, 14, 15, 60), (assignment, 16, 18, 120)],
    )
    tomorrow = Schedule(user_id=user_id, plan_date=DAY + timedelta(days=1))
    session.add(tomorrow)
    await session.commit()
    message = await build_checkin(session, CFG, user_id, DAY, now=EVENING)
    from app.briefings.proactive import ref_payload

    await make_sent_notification(
        session,
        user_id,
        kind="evening_checkin",
        dedupe_key=f"checkin:{DAY.isoformat()}",
        refs=ref_payload(message.refs),
        ref_titles=message.ref_titles(),
    )
    return {
        "user_id": user_id,
        "tasks": [essay, reading, assignment],
        "blocks": blocks,
        "plan": plan,
        "due": due,
        "message": message,
    }


async def _run(session: AsyncSession, user_id: uuid.UUID, **args: Any) -> dict[str, Any]:
    result = await record_checkin_tool(
        tool_ctx(session, user_id, EVENING, CFG), RecordCheckinArgs.model_validate(args)
    )
    await session.commit()
    return result


async def _states(session: AsyncSession, data: dict[str, Any]) -> list[tuple[str, str]]:
    out = []
    for task, block in zip(data["tasks"], data["blocks"], strict=True):
        t = await session.get(Task, task.id, populate_existing=True)
        b = await session.get(PlanBlock, block.id, populate_existing=True)
        assert t is not None and b is not None
        out.append((t.status.value, b.status.value))
    return out


async def test_build_checkin_lists_open_items_numbered(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        data = await _setup(session)
        extra = await make_task(session, data["user_id"], "Call bank", due_at=local(DAY, 17))
        await session.commit()
        message = await build_checkin(session, CFG, data["user_id"], DAY, now=EVENING)
    assert [(i.n, i.ref_kind, i.title) for i in message.items] == [
        (1, "plan_block", "Essay"),
        (2, "plan_block", "Reading"),
        (3, "plan_block", "Math assignment"),
        (4, "task", "Call bank"),
    ]
    assert message.items[3].id == extra.id
    body, keyboard = render_checkin(message)
    assert "1. 10:00-11:00 Essay" in body
    rows = keyboard["inline_keyboard"]
    assert rows[0][0]["callback_data"] == f"ci:d:{data['blocks'][0].id.hex}"
    assert rows[-1][0]["callback_data"] == "ci:a:20261222"
    assert all(len(b["callback_data"].encode()) <= 64 for row in rows for b in row)


async def test_finished_all(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    planning = FakePlanning()
    use_planning(monkeypatch, planning)
    async with session_factory() as session:
        data = await _setup(session)
        result = await _run(
            session,
            data["user_id"],
            items=[{"ref": n, "outcome": "done"} for n in (1, 2, 3)],
        )
        assert await _states(session, data) == [("done", "done")] * 3
    assert len(result["updated_tasks"]) == 3 and result["unresolved_refs"] == []
    assert planning.calls[-1]["trigger"] == "checkin"
    assert result["plan"]["regenerated"] is True


async def test_only_completed_the_first_two(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        data = await _setup(session)
        await _run(
            session,
            data["user_id"],
            items=[{"ref": 1, "outcome": "done"}, {"ref": 2, "outcome": "done"}],
        )
        assert await _states(session, data) == [
            ("done", "done"),
            ("done", "done"),
            ("todo", "proposed"),
        ]


async def test_could_not_finish_the_assignment(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        data = await _setup(session)
        await _run(session, data["user_id"], items=[{"ref": 3, "outcome": "not_done"}])
        states = await _states(session, data)
        assert states[2] == ("todo", "skipped")
        assignment = await session.get(Task, data["tasks"][2].id, populate_existing=True)
        assert assignment is not None and assignment.due_at is not None


async def test_partial_records_progress(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        data = await _setup(session)
        await _run(
            session,
            data["user_id"],
            items=[{"ref": 1, "outcome": "partial", "progress_percent": 40, "minutes_spent": 30}],
        )
        task = await session.get(Task, data["tasks"][0].id, populate_existing=True)
        block = await session.get(PlanBlock, data["blocks"][0].id, populate_existing=True)
        assert task is not None and block is not None
        assert (task.status, task.progress_percent, task.spent_minutes) == (
            TaskStatus.IN_PROGRESS,
            40,
            30,
        )
        assert (block.status, block.actual_minutes) == (PlanBlockStatus.PARTIAL, 30)


async def test_move_remaining_work_to_tomorrow_preserves_due_dates(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    planning = FakePlanning()
    use_planning(monkeypatch, planning)
    async with session_factory() as session:
        data = await _setup(session)
        user_id = data["user_id"]
        result = await _run(
            session,
            user_id,
            items=[{"ref": 1, "outcome": "done"}],
            carry_over="tomorrow",
        )
        assert await _states(session, data) == [
            ("done", "done"),
            ("todo", "moved"),
            ("todo", "moved"),
        ]
        tomorrow_start = local(DAY + timedelta(days=1), 0)
        for task, original_due in zip(data["tasks"][1:], [None, local(DAY, 23)], strict=True):
            row = await session.get(Task, task.id, populate_existing=True)
            assert row is not None
            assert row.reschedule_count == 1
            assert row.not_before is not None
            assert row.not_before.replace(tzinfo=None) == tomorrow_start.replace(tzinfo=None)
            assert row.due_at == original_due or (
                row.due_at is not None
                and original_due is not None
                and row.due_at.replace(tzinfo=None) == original_due.replace(tzinfo=None)
            )
            assert (row.original_due_at is None) == (original_due is None)
        query = select(Schedule).where(Schedule.user_id == user_id)
        plans = (await session.scalars(query.execution_options(populate_existing=True))).all()
        assert all(p.needs_regeneration for p in plans)
    assert result["due_dates_changed"] is False
    assert len(result["carried_block_ids"]) == 2


async def test_carry_over_without_items(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        data = await _setup(session)
        await _run(session, data["user_id"], carry_over="next_free")
        assert [s for _t, s in await _states(session, data)] == ["moved"] * 3
        task = await session.get(Task, data["tasks"][0].id, populate_existing=True)
        assert task is not None and task.not_before is None  # next_free: no date floor


async def test_reference_resolution(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        data = await _setup(session)
        user_id = data["user_id"]
        latest = await latest_proactive(session, user_id, DAY)
        assert latest is not None and latest.dedupe_key == f"checkin:{DAY.isoformat()}"
        # Unknown ref numbers are reported, the rest applies.
        result = await _run(
            session,
            user_id,
            items=[{"ref": 2, "outcome": "done"}, {"ref": 7, "outcome": "done"}],
        )
        assert result["unresolved_refs"] == [7]
        assert [u["title"] for u in result["updated_tasks"]] == ["Reading"]
        # Nothing matched at all -> a tool error the model can act on.
        with pytest.raises(ToolError):
            await _run(session, user_id, items=[{"ref": 8, "outcome": "done"}])
        # Another user's task id is never touched.
        other = await make_owner(session)
        foreign = await make_task(session, other, "Not yours")
        await session.commit()
        with pytest.raises(ToolError, match="Task not found"):
            await _run(session, user_id, items=[{"task_id": str(foreign.id), "outcome": "done"}])
        row = await session.get(Task, foreign.id, populate_existing=True)
        assert row is not None and row.status is TaskStatus.TODO


async def test_refs_fall_back_to_morning_briefing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from app.models import NotificationType

    async with session_factory() as session:
        user_id = await make_owner(session)
        task = await make_task(session, user_id, "Only task")
        event_id = uuid.uuid4()
        await make_sent_notification(
            session,
            user_id,
            kind="morning_briefing",
            dedupe_key=f"briefing:morning:{DAY.isoformat()}",
            notification_type=NotificationType.BRIEFING,
            refs=[
                {"n": 1, "kind": "task", "id": str(task.id)},
                {"n": 2, "kind": "event", "id": str(event_id)},
            ],
        )
        result = await _run(
            session,
            user_id,
            items=[{"ref": 1, "outcome": "done"}, {"ref": 2, "outcome": "done"}],
        )
        assert result["unresolved_refs"] == [2]  # an event is not a task
        row = await session.get(Task, task.id, populate_existing=True)
        assert row is not None and row.status is TaskStatus.DONE


def test_args_validation() -> None:
    with pytest.raises(ValueError):
        RecordCheckinArgs.model_validate({"items": []})
    with pytest.raises(ValueError):
        RecordCheckinArgs.model_validate(
            {"items": [{"ref": 1, "task_id": str(uuid.uuid4()), "outcome": "done"}]}
        )
    with pytest.raises(ValueError):
        RecordCheckinArgs.model_validate({"items": [{"ref": 1, "outcome": "maybe"}]})
    assert parse_checkin_callback("ci:a:20261222") == ("a", DAY)
    hex_id = uuid.uuid4().hex
    assert parse_checkin_callback(f"ci:d:{hex_id}") == ("d", uuid.UUID(hex=hex_id))
    for bad in ("ci:x:1", "ci:d:zz", "ci:a:2026", "tsk:d:1", "ci:d"):
        assert parse_checkin_callback(bad) is None


async def test_buttons_run_through_policy_and_executor(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    registry = ToolRegistry(TOOLS)
    policy = PermissionPolicy()
    async with session_factory() as session:
        data = await _setup(session)
        user_id = data["user_id"]
        kwargs: dict[str, Any] = {
            "session": session,
            "settings": CFG,
            "registry": registry,
            "policy": policy,
            "user_id": user_id,
            "now": lambda: EVENING,
        }
        done = await apply_button("d", data["blocks"][0].id, **kwargs)
        await session.commit()
        assert done.ok, done.message
        tomorrow = await apply_button("t", data["blocks"][1].id.hex, **kwargs)
        await session.commit()
        assert tomorrow.ok
        assert await _states(session, data) == [
            ("done", "done"),
            ("todo", "moved"),
            ("todo", "proposed"),  # per-item "Tomorrow" only moves that item
        ]
        everything = await apply_button("a", DAY, **kwargs)
        await session.commit()
        assert everything.ok
        assert [t for t, _b in await _states(session, data)] == ["done"] * 3

        notification = await latest_proactive(session, user_id, DAY)
        assert notification is not None
        state = await checkin_state(session, CFG, user_id, notification)
        body, keyboard = render_checkin(state)
        assert body.count("✅") == 3 and keyboard["inline_keyboard"] == []

        # suggest_only: buttons refuse instead of writing.
        profile = await session.scalar(select(UserProfile).where(UserProfile.user_id == user_id))
        assert profile is not None
        profile.autonomy_level = AutonomyLevel.SUGGEST_ONLY
        await session.commit()
        refused = await apply_button("d", data["blocks"][2].id, **kwargs)
        assert not refused.ok and "approval" in refused.message
        missing = await apply_button("d", uuid.uuid4(), **{**kwargs, "registry": ToolRegistry(())})
        assert not missing.ok


async def test_agent_turn_reply_to_checkin(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A Telegram reply "only the first two": the turn sees the reply context with refs and
    the model's record_checkin call resolves refs 1 and 2 on the server."""
    from app.briefings.proactive import reply_context
    from app.conversations.service import ConversationService
    from app.models import ConversationChannel, User
    from tests.fakes import FakeProvider, call, text, tool_calls

    async with session_factory() as session:
        data = await _setup(session)
        user_id = data["user_id"]
        notification = await latest_proactive(session, user_id, DAY)
        assert notification is not None
        note = reply_context(notification)
        assert note is not None
        user = await session.get(User, user_id)
        assert user is not None
        provider = FakeProvider(
            script=[
                tool_calls(
                    call(
                        "record_checkin",
                        {"items": [{"ref": 1, "outcome": "done"}, {"ref": 2, "outcome": "done"}]},
                    )
                ),
                text("Marked Essay and Reading as done."),
            ]
        )
        service = ConversationService(
            session=session,
            user=user,
            settings=CFG,
            provider=provider,
            registry=ToolRegistry(TOOLS),
            policy=PermissionPolicy(),
            now=lambda: EVENING,
        )
        outcome = await service.send_message(
            "Only completed the first two",
            channel=ConversationChannel.TELEGRAM,
            context_note=note,
        )
        # record_checkin resolves the user's numbered refs server-side, so the reply note
        # (untrusted titles) alone does not hold it for approval (allowed_after_notices).
        assert outcome.tool_calls and outcome.tool_calls[0].status == "succeeded"
        sent = provider.calls[0].messages
        user_text = next(m.content or "" for m in reversed(sent) if m.role == "user")
        for block in data["blocks"]:
            assert str(block.id) in user_text
        assert await _states(session, data) == [
            ("done", "done"),
            ("done", "done"),
            ("todo", "proposed"),
        ]


async def test_regeneration_failure_keeps_plan_dirty_and_checkin_succeeds(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    planning = FakePlanning(fail=True)
    use_planning(monkeypatch, planning)
    async with session_factory() as session:
        data = await _setup(session)
        result = await _run(session, data["user_id"], items=[{"ref": 1, "outcome": "done"}])
        assert (await _states(session, data))[0] == ("done", "done")
        plan = await session.get(Schedule, data["plan"].id, populate_existing=True)
        assert plan is not None and plan.needs_regeneration is True
        assert plan.dirty_since is not None
    assert [c["trigger"] for c in planning.calls] == ["checkin"]
    assert result["plan"]["regenerated"] is False
    assert [u["title"] for u in result["updated_tasks"]] == ["Essay"]


async def test_refs_resolve_from_recent_proactive_notification(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """No check-in or morning briefing for the day: the latest proactive briefing or
    check-in whose payload date is that day (a manual /briefing) gives the numbering."""
    from app.models import NotificationType

    async with session_factory() as session:
        user_id = await make_owner(session)
        right = await make_task(session, user_id, "Right task")
        wrong = await make_task(session, user_id, "Other day task")
        await make_sent_notification(
            session,
            user_id,
            kind="morning_briefing",
            dedupe_key="briefing:manual:41",
            notification_type=NotificationType.BRIEFING,
            refs=[{"n": 1, "kind": "task", "id": str(right.id)}],
        )
        # Newer, but for another day: ignored.
        await make_sent_notification(
            session,
            user_id,
            kind="morning_briefing",
            dedupe_key="briefing:manual:42",
            notification_type=NotificationType.BRIEFING,
            refs=[{"n": 1, "kind": "task", "id": str(wrong.id)}],
            day=DAY - timedelta(days=1),
        )
        latest = await latest_proactive(session, user_id, DAY)
        assert latest is not None and latest.dedupe_key == "briefing:manual:41"
        assert await latest_proactive(session, user_id, DAY + timedelta(days=5)) is None
        result = await _run(session, user_id, items=[{"ref": 1, "outcome": "done"}])
        assert [u["title"] for u in result["updated_tasks"]] == ["Right task"]
        assert result["unresolved_refs"] == []
        for task, expected in ((right, TaskStatus.DONE), (wrong, TaskStatus.TODO)):
            row = await session.get(Task, task.id, populate_existing=True)
            assert row is not None and row.status is expected


async def test_refs_with_no_proactive_message_are_unresolved(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        user_id = await make_owner(session)
        await make_task(session, user_id, "Lonely")
        await session.commit()
        with pytest.raises(ToolError):
            await _run(session, user_id, items=[{"ref": 1, "outcome": "done"}])


async def test_checkin_state_and_button_argument_edges(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from app.briefings.checkin import button_arguments

    async with session_factory() as session:
        user_id = await make_owner(session)
        task = await make_task(session, user_id, "Task-only <item>")
        await session.commit()
        notification = await make_sent_notification(
            session,
            user_id,
            kind="evening_checkin",
            dedupe_key="checkin:custom",
            refs=[
                {"n": 1, "kind": "task", "id": str(task.id)},
                {"n": 2, "kind": "task", "id": str(uuid.uuid4())},  # deleted task
                {"n": 3, "kind": "plan_block", "id": str(uuid.uuid4())},  # deleted block
                {"n": 4, "kind": "event", "id": str(uuid.uuid4())},  # not a check-in item
            ],
        )
        notification.payload = {**notification.payload, "date": "not-a-date"}
        await session.commit()
        state = await checkin_state(session, CFG, user_id, notification)
        assert [(i.n, i.ref_kind, i.title, i.status) for i in state.items] == [
            (1, "task", "Task-only <item>", "todo")
        ]

        args = await button_arguments("d", task.id.hex, session=session, user_id=user_id)
        assert args == {"items": [{"task_id": str(task.id), "outcome": "done"}]}
        assert await button_arguments("d", "zz", session=session, user_id=user_id) is None
        assert await button_arguments("x", task.id, session=session, user_id=user_id) is None
        assert await button_arguments("a", "bad", session=session, user_id=user_id) is None
        # "All done" for a day without any check-in or briefing: nothing to apply.
        assert await button_arguments("a", "20261201", session=session, user_id=user_id) is None

"""Morning briefing: verified sources only, notes for stale/missing sources, numbering,
escaping, overload, and the optional AI focus note (validation + fallback)."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.briefings.morning import build_morning, focus_note, validate_focus
from app.briefings.render import briefing_title, render_morning
from app.domain.contracts import PlanWarning
from app.integrations.types import DailyContext, EmailItem
from app.models import (
    ChangeImportance,
    ChangeKind,
    ChangeNotifyStatus,
    ChangeSource,
    ExternalChange,
)
from app.telegram.formatting import MAX_MESSAGE_LENGTH
from tests.fakes import FakeProvider, text
from tests.test_briefings_support import (
    DAY,
    MORNING,
    FakePlanning,
    deadline,
    event,
    fake_context,
    local,
    make_owner,
    make_plan,
    make_task,
    settings,
    use_planning,
)

HOSTILE = '<b>pwn</b><script>alert(1)</script> & "x"'


def ctx_builder(context: DailyContext) -> Any:
    async def build(_day: Any) -> DailyContext:
        return context

    return build


async def test_empty_day_invents_nothing(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    use_planning(monkeypatch, None)
    async with session_factory() as session:
        user_id = await make_owner(session)
        b = await build_morning(
            session,
            settings(),
            user_id,
            DAY,
            now=MORNING,
            provider=None,
            daily_context=ctx_builder(fake_context()),
        )
    assert (b.blocks, b.tasks, b.events, b.classes, b.deadlines, b.emails) == ((),) * 6
    assert b.refs == ()
    body, keyboard = render_morning(b)
    assert "No plan for today yet." in body
    assert "Classes" not in body and "Deadlines" not in body
    # No "Plan OK" without blocks.
    assert [btn["callback_data"] for btn in keyboard["inline_keyboard"][0]] == ["n:today"]


async def test_stale_and_missing_sources_become_notes(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    use_planning(monkeypatch, None)
    async with session_factory() as session:
        user_id = await make_owner(session)
        b = await build_morning(
            session,
            settings(),
            user_id,
            DAY,
            now=MORNING,
            provider=None,
            daily_context=ctx_builder(fake_context(stale=True)),
        )
    assert "Google Calendar data may be out of date" in b.notes
    assert "Gmail sync failed (auth_failed)" in b.notes
    body, _ = render_morning(b)
    assert "may be out of date" in body and "Gmail sync failed" in body


async def test_context_failure_is_a_note_not_an_error(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    use_planning(monkeypatch, None)

    async def broken(_day: Any) -> DailyContext:
        raise RuntimeError("google down")

    async with session_factory() as session:
        user_id = await make_owner(session)
        b = await build_morning(
            session, settings(), user_id, DAY, now=MORNING, provider=None, daily_context=broken
        )
    assert any("unavailable right now" in n for n in b.notes)
    assert b.events == () and b.weather is None


async def test_verified_sources_numbering_and_refs(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    planning = FakePlanning()
    use_planning(monkeypatch, planning)
    async with session_factory() as session:
        user_id = await make_owner(session)
        essay = await make_task(session, user_id, "Essay draft", due_at=local(DAY, 23))
        lab = await make_task(session, user_id, "Lab report")
        overdue = await make_task(
            session, user_id, "Pay rent", due_at=local(DAY - timedelta(days=1), 18)
        )
        _plan, blocks = await make_plan(
            session, user_id, DAY, [(essay, 10, 11, 60), (lab, 14, 15, 60)]
        )
        await session.commit()
        context = fake_context(
            events=[event("Team sync", 12, 13)],
            deadlines=[
                deadline("CSE101 quiz", local(DAY, 18)),
                deadline("Maybe due", local(DAY, 20), verified=False),
            ],
            emails=[
                EmailItem(message_id="m1", sender="Prof X", subject="Exam moved", is_important=True)
            ],
        )
        b = await build_morning(
            session,
            settings(),
            user_id,
            DAY,
            now=MORNING,
            provider=None,
            daily_context=ctx_builder(context),
        )
    assert planning.calls and planning.calls[0]["trigger"] == "morning"
    assert planning.calls[0]["start"] == DAY and planning.calls[0]["commit"] is False
    assert [(blk.n, blk.block_id) for blk in b.blocks] == [(1, blocks[0].id), (2, blocks[1].id)]
    assert [(t.n, t.task_id, t.overdue) for t in b.tasks] == [(3, overdue.id, True)]
    assert [(r.n, r.kind) for r in b.refs] == [(1, "plan_block"), (2, "plan_block"), (3, "task")]
    assert b.ref_titles() == {"1": "Essay draft", "2": "Lab report", "3": "Pay rent"}
    body, keyboard = render_morning(b)
    assert "1. 10:00-11:00 Essay draft" in body
    assert "3. Pay rent" in body and "overdue" in body
    assert "Team sync" in body and "Prof X — Exam moved" in body
    assert "Maybe due (unconfirmed)" in body
    assert keyboard["inline_keyboard"][0][0]["callback_data"] == "pl:ok:20261222"
    assert briefing_title(b) == "☀️ Good morning — Tuesday 22 December"


async def test_hostile_titles_are_escaped(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    use_planning(monkeypatch, None)
    async with session_factory() as session:
        user_id = await make_owner(session)
        task = await make_task(session, user_id, HOSTILE, due_at=local(DAY, 22))
        await make_plan(session, user_id, DAY, [(task, 10, 11, 60)])
        await session.commit()
        context = fake_context(
            events=[event(HOSTILE, 12, 13)],
            emails=[EmailItem(message_id="m", sender=HOSTILE, subject=HOSTILE, is_important=True)],
            notes=[HOSTILE],
        )
        b = await build_morning(
            session,
            settings(),
            user_id,
            DAY,
            now=MORNING,
            provider=None,
            daily_context=ctx_builder(context),
        )
    body, _ = render_morning(b)
    assert "<script>" not in body and "<b>pwn" not in body
    assert "&lt;script&gt;" in body and "&lt;b&gt;pwn&lt;/b&gt;" in body
    assert len(body) <= MAX_MESSAGE_LENGTH


async def test_long_briefing_fits_one_message(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    use_planning(monkeypatch, None)
    async with session_factory() as session:
        user_id = await make_owner(session)
        context = fake_context(
            events=[event("E" * 300, 9 + i % 10, 10 + i % 10) for i in range(40)],
            notes=["N" * 400 for _ in range(20)],
        )
        b = await build_morning(
            session,
            settings(),
            user_id,
            DAY,
            now=MORNING,
            provider=None,
            daily_context=ctx_builder(context),
        )
    body, _ = render_morning(b)
    assert len(briefing_title(b)) + len(body) + 10 <= MAX_MESSAGE_LENGTH


async def test_overload_and_planner_failure(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    planning = FakePlanning(
        warnings=(
            PlanWarning(code="overloaded", date=DAY, detail={"deficit_minutes": 90}),
            PlanWarning(code="deadline_risk", task_id=uuid.uuid4()),
        )
    )
    use_planning(monkeypatch, planning)
    async with session_factory() as session:
        user_id = await make_owner(session)
        b = await build_morning(
            session,
            settings(),
            user_id,
            DAY,
            now=MORNING,
            provider=None,
            daily_context=ctx_builder(fake_context()),
        )
        body, _ = render_morning(b)
        assert b.overload_minutes == 90 and b.deadline_risk_tasks == 1
        assert "Overloaded: about 90 min" in body

        planning.fail = True
        b2 = await build_morning(
            session,
            settings(),
            user_id,
            DAY,
            now=MORNING,
            provider=None,
            daily_context=ctx_builder(fake_context()),
        )
    assert any("plan could not be updated" in n for n in b2.notes)


async def test_pending_changes_are_folded_in(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    use_planning(monkeypatch, None)
    async with session_factory() as session:
        user_id = await make_owner(session)
        for importance, title in (
            (ChangeImportance.HIGH, "Exam moved to Friday"),
            (ChangeImportance.LOW, "Low noise"),
        ):
            session.add(
                ExternalChange(
                    user_id=user_id,
                    source=ChangeSource.GOOGLE_CALENDAR,
                    entity_type="event",
                    entity_key=uuid.uuid4().hex,
                    change_kind=ChangeKind.UPDATED,
                    fingerprint=uuid.uuid4().hex,
                    importance=importance,
                    observed_at=MORNING.replace(hour=0),
                    summary={"title": title},
                )
            )
        await session.commit()
        b = await build_morning(
            session,
            settings(),
            user_id,
            DAY,
            now=MORNING,
            provider=None,
            daily_context=ctx_builder(fake_context()),
        )
    assert [c.title for c in b.changes] == ["Exam moved to Friday"]


# --- AI focus note -----------------------------------------------------------------------------


def test_validate_focus_accepts_only_known_ids() -> None:
    known = uuid.uuid4()
    other = uuid.uuid4()
    ok = json.dumps({"focus_task_ids": [str(known)], "note": "Start with the essay."})
    note = validate_focus(ok, {known})
    assert note is not None and note.task_ids == (known,)
    assert validate_focus(f"```json\n{ok}\n```", {known}) is not None
    bad = [
        json.dumps({"focus_task_ids": [str(other)], "note": "x"}),  # unknown id
        json.dumps({"focus_task_ids": [str(known)] * 4, "note": "x"}),  # > 3
        json.dumps({"focus_task_ids": [], "note": "x" * 301}),  # too long
        json.dumps({"focus_task_ids": [], "note": "x", "extra": 1}),  # extra key
        json.dumps({"focus_task_ids": ["nope"], "note": "x"}),  # not a uuid
        json.dumps({"focus_task_ids": [], "note": "   "}),  # empty
        json.dumps(["not", "an", "object"]),
        "not json",
        "",
        None,
    ]
    for raw in bad:
        assert validate_focus(raw, {known}) is None


async def test_focus_note_call_validation_and_fallback(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    use_planning(monkeypatch, None)
    async with session_factory() as session:
        user_id = await make_owner(session)
        task = await make_task(session, user_id, "Essay <draft>", due_at=local(DAY, 22))
        await session.commit()
        cfg = settings(briefing_ai_summary=True, briefing_ai_timeout_seconds=0.2)
        reply = json.dumps({"focus_task_ids": [str(task.id)], "note": "Do <the> essay first"})
        provider = FakeProvider(script=[text(reply)])
        b = await build_morning(
            session,
            cfg,
            user_id,
            DAY,
            now=MORNING,
            provider=provider,
            daily_context=ctx_builder(fake_context()),
        )
        assert b.focus is not None and b.focus.task_ids == (task.id,)
        call = provider.calls[0]
        assert call.tools is None  # tool-less
        assert str(task.id) in (call.messages[1].content or "")
        body, _ = render_morning(b)
        assert "Do &lt;the&gt; essay first" in body
        assert "Focus on: Essay &lt;draft&gt;" in body

        # Invented id -> no note; provider error -> no note; timeout -> no note.
        for step in (
            text(json.dumps({"focus_task_ids": [str(uuid.uuid4())], "note": "x"})),
            RuntimeError("groq down"),
        ):
            assert await focus_note(cfg, FakeProvider(script=[step]), b) is None
        slow = FakeProvider(script=[text("{}")], delay=1.0)
        assert await focus_note(cfg, slow, b) is None
        # Disabled setting: no call at all.
        idle = FakeProvider(script=[])
        assert await focus_note(settings(briefing_ai_summary=False), idle, b) is None
        assert idle.calls == []


async def test_focus_note_needs_items() -> None:
    from app.briefings.morning import MorningBriefing

    provider = FakeProvider(script=[])
    empty = MorningBriefing(day=DAY, timezone="Asia/Dhaka", generated_at=MORNING)
    assert await focus_note(settings(briefing_ai_summary=True), provider, empty) is None
    assert provider.calls == []
    await asyncio.sleep(0)


async def test_pending_changes_window(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Suppressed changes come back for 48 h; nothing observed after ``now`` is shown."""
    use_planning(monkeypatch, None)
    async with session_factory() as session:
        user_id = await make_owner(session)
        for title, status, observed in (
            ("Suppressed 47h", ChangeNotifyStatus.SUPPRESSED, MORNING - timedelta(hours=47)),
            ("Suppressed 49h", ChangeNotifyStatus.SUPPRESSED, MORNING - timedelta(hours=49)),
            ("Pending 49h", ChangeNotifyStatus.PENDING, MORNING - timedelta(hours=49)),
            ("Future pending", ChangeNotifyStatus.PENDING, MORNING + timedelta(minutes=1)),
            ("Future suppressed", ChangeNotifyStatus.SUPPRESSED, MORNING + timedelta(minutes=1)),
        ):
            session.add(
                ExternalChange(
                    user_id=user_id,
                    source=ChangeSource.GOOGLE_CALENDAR,
                    entity_type="event",
                    entity_key=uuid.uuid4().hex,
                    change_kind=ChangeKind.UPDATED,
                    fingerprint=uuid.uuid4().hex,
                    importance=ChangeImportance.HIGH,
                    observed_at=observed,
                    summary={"title": title},
                    notify_status=status,
                )
            )
        await session.commit()
        b = await build_morning(
            session,
            settings(),
            user_id,
            DAY,
            now=MORNING,
            provider=None,
            daily_context=ctx_builder(fake_context()),
        )
    # Pending rows have no age limit (held back by quiet hours, never shown yet).
    assert [c.title for c in b.changes] == ["Pending 49h", "Suppressed 47h"]

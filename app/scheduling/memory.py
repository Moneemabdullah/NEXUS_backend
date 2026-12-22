"""The working-memory block appended to the system prompt each turn.

``build_working_memory`` returns a plain string (the caller adds the header) or None when
there is nothing to say. It lists, with ids so the model can say "it" / "that exam":

- the last 5 schedule items and tasks touched by tools in this conversation (id, kind,
  local date/time, status; the title only when the user typed it, never document- or
  Classroom-derived text);
- pending approvals (id and tool name only);
- open document imports (id, kind, status, counts, revision);
- the latest morning briefing / evening check-in of the last 24 h (numbered refs + ids);
- today's plan blocks (ids, local times, status).

Everything comes from the database and is scoped to the user. Bounded to
``MAX_CHARS`` characters.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.activity import AgentActivity
from app.models.approval import ApprovalRequest
from app.models.documents import DocumentImport
from app.models.enums import (
    ApprovalStatus,
    DataSource,
    DocumentImportStatus,
    NotificationStatus,
    NotificationType,
    Verification,
)
from app.models.notification import Notification
from app.models.planning import PlanBlock
from app.models.schedule import Schedule
from app.models.scheduling import ScheduleItem
from app.models.task import Task
from app.scheduling.conflicts import user_timezone
from app.scheduling.dates import as_utc, zone

MAX_CHARS = 3500
MAX_TOUCHED = 5
ACTIVITY_SCAN = 60
MAX_TITLE = 60
MAX_BLOCKS = 12
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_ID_KEYS = {"id", "item_id", "task_id", "schedule_item_id"}
_CONTROL = re.compile(r"[\x00-\x1f\x7f\"\\`<>\[\]{}]")
OPEN_IMPORT_STATUSES = (
    DocumentImportStatus.READY,
    DocumentImportStatus.NEEDS_CLARIFICATION,
    DocumentImportStatus.IMPORTING,
    DocumentImportStatus.PARTIALLY_IMPORTED,
    DocumentImportStatus.EXTRACTING,
)
PROACTIVE_TYPES = (NotificationType.BRIEFING, NotificationType.CHECK_IN)
REF_KINDS = {"task", "plan_block", "schedule_item", "event", "reminder"}
TRUSTED_TASK_SOURCES = (DataSource.MANUAL, DataSource.AGENT, DataSource.TELEGRAM)


def _safe_title(value: str | None) -> str | None:
    if not value:
        return None
    text = " ".join(_CONTROL.sub(" ", value).split())
    if not text:
        return None
    return text if len(text) <= MAX_TITLE else text[: MAX_TITLE - 1] + "…"


def _collect_ids(value: Any, found: list[uuid.UUID], depth: int = 0) -> None:
    """UUIDs under id-like keys anywhere in a tool's stored input/output, in order."""
    if depth > 6 or len(found) > 200:
        return
    if isinstance(value, dict):
        for key, inner in value.items():
            if key in _ID_KEYS and isinstance(inner, str) and _UUID.match(inner):
                found.append(uuid.UUID(inner))
            else:
                _collect_ids(inner, found, depth + 1)
    elif isinstance(value, list):
        for inner in value[:60]:
            _collect_ids(inner, found, depth + 1)


def _local(value: datetime, tz: str) -> str:
    return as_utc(value).astimezone(zone(tz)).strftime("%a %Y-%m-%d %H:%M")


def _item_line(item: ScheduleItem, tz: str) -> str:
    item_tz = item.timezone or tz
    try:
        zone(item_tz)
    except ValueError:
        item_tz = tz
    local = as_utc(item.starts_at).astimezone(zone(item_tz))
    if item.all_day or not item.time_known:
        when = local.strftime("%a %Y-%m-%d") + (" all day" if item.all_day else " (time unknown)")
    else:
        when = local.strftime("%a %Y-%m-%d %H:%M")
        if item.ends_at is not None:
            when += "-" + as_utc(item.ends_at).astimezone(zone(item_tz)).strftime("%H:%M")
    line = f"- schedule_item {item.id}: {item.kind.value}, {when} {item_tz}, {item.status.value}"
    if item.is_fixed_commitment:
        line += " (fixed commitment)"
    user_typed = (
        item.source != DataSource.DOCUMENT and item.verification == Verification.USER_STATED
    )
    title = _safe_title(item.title) if user_typed else None
    if title:
        line += f', title "{title}"'
    elif item.course_code:
        line += f", course {item.course_code}"
    return line


def _task_line(task: Task, tz: str) -> str:
    due = f"due {_local(task.due_at, tz)}" if task.due_at is not None else "no due date"
    line = f"- task {task.id}: {task.kind.value}, {due}, {task.status.value}"
    user_typed = task.source in TRUSTED_TASK_SOURCES and task.external_record_id is None
    title = _safe_title(task.title) if user_typed else None
    if title:
        line += f', title "{title}"'
    return line


async def _touched(
    session: AsyncSession, user_id: uuid.UUID, conversation_id: uuid.UUID, tz: str
) -> list[str]:
    activities = await session.scalars(
        select(AgentActivity)
        .where(
            AgentActivity.user_id == user_id,
            AgentActivity.conversation_id == conversation_id,
            AgentActivity.tool_name.is_not(None),
        )
        .order_by(AgentActivity.created_at.desc(), AgentActivity.id.desc())
        .limit(ACTIVITY_SCAN)
    )
    ordered: list[uuid.UUID] = []
    for activity in activities:
        found: list[uuid.UUID] = []
        _collect_ids(activity.output, found)
        _collect_ids(activity.input, found)
        if activity.task_id is not None:
            found.append(activity.task_id)
        for value in found:
            if value not in ordered:
                ordered.append(value)
        if len(ordered) >= 100:
            break
    if not ordered:
        return []
    items = {
        i.id: i
        for i in await session.scalars(
            select(ScheduleItem).where(
                ScheduleItem.user_id == user_id, ScheduleItem.id.in_(ordered)
            )
        )
    }
    tasks = {
        t.id: t
        for t in await session.scalars(
            select(Task).where(Task.user_id == user_id, Task.id.in_(ordered))
        )
    }
    lines: list[str] = []
    for value in ordered:
        if value in items:
            lines.append(_item_line(items[value], tz))
        elif value in tasks:
            lines.append(_task_line(tasks[value], tz))
        if len(lines) >= MAX_TOUCHED:
            break
    return lines


async def _approvals(session: AsyncSession, user_id: uuid.UUID, now: datetime) -> list[str]:
    rows = await session.scalars(
        select(ApprovalRequest)
        .where(
            ApprovalRequest.user_id == user_id,
            ApprovalRequest.status == ApprovalStatus.PENDING,
            ApprovalRequest.expires_at > now,
        )
        .order_by(ApprovalRequest.created_at.desc())
        .limit(5)
    )
    return [f"- approval {row.id}: {row.tool_name} (waiting for the user's button)" for row in rows]


async def _imports(session: AsyncSession, user_id: uuid.UUID, now: datetime) -> list[str]:
    rows = await session.scalars(
        select(DocumentImport)
        .where(
            DocumentImport.user_id == user_id,
            DocumentImport.status.in_(OPEN_IMPORT_STATUSES),
            DocumentImport.expires_at > now,
        )
        .order_by(DocumentImport.created_at.desc())
        .limit(3)
    )
    return [
        f"- import {row.id}: {row.kind_hint.value}, {row.status.value}, {row.item_count} items "
        f"({row.ready_count} ready, {row.ambiguous_count} need clarification, "
        f"{row.duplicate_count} duplicates), revision {row.revision}"
        for row in rows
    ]


def _refs(payload: dict[str, Any]) -> Iterable[str]:
    refs = payload.get("refs")
    if not isinstance(refs, list):
        return []
    out: list[str] = []
    for ref in refs[:12]:
        if not isinstance(ref, dict):
            continue
        n, kind, ref_id = ref.get("n"), ref.get("kind"), ref.get("id")
        if (
            isinstance(n, int)
            and not isinstance(n, bool)
            and kind in REF_KINDS
            and isinstance(ref_id, str)
            and _UUID.match(ref_id)
        ):
            out.append(f"{n}={kind} {ref_id}")
    return out


async def _proactive(
    session: AsyncSession, user_id: uuid.UUID, now: datetime, tz: str
) -> list[str]:
    rows = await session.scalars(
        select(Notification)
        .where(
            Notification.user_id == user_id,
            Notification.notification_type.in_(PROACTIVE_TYPES),
            Notification.status == NotificationStatus.SENT,
            Notification.created_at >= now - timedelta(hours=24),
        )
        .order_by(Notification.created_at.desc())
        .limit(10)
    )
    lines: list[str] = []
    seen: set[NotificationType] = set()
    for row in rows:
        if row.notification_type in seen or not isinstance(row.payload, dict):
            continue
        seen.add(row.notification_type)
        refs = list(_refs(row.payload))
        if not refs:
            continue
        kind = (
            "morning briefing"
            if row.notification_type == NotificationType.BRIEFING
            else ("evening check-in")
        )
        sent = row.sent_at or row.created_at
        lines.append(f"- {kind} sent {_local(sent, tz)}: " + ", ".join(refs))
    return lines


async def _plan_blocks(
    session: AsyncSession, user_id: uuid.UUID, now: datetime, tz: str
) -> list[str]:
    today = as_utc(now).astimezone(zone(tz)).date()
    plan = await session.scalar(
        select(Schedule).where(Schedule.user_id == user_id, Schedule.plan_date == today)
    )
    if plan is None:
        return []
    blocks = await session.scalars(
        select(PlanBlock)
        .where(PlanBlock.plan_id == plan.id, PlanBlock.user_id == user_id)
        .order_by(PlanBlock.position, PlanBlock.starts_at)
        .limit(MAX_BLOCKS)
    )
    lines: list[str] = []
    for block in blocks:
        start = as_utc(block.starts_at).astimezone(zone(tz)).strftime("%H:%M")
        end = as_utc(block.ends_at).astimezone(zone(tz)).strftime("%H:%M")
        target = f" task {block.task_id}" if block.task_id else ""
        pinned = ", pinned" if block.pinned else ""
        lines.append(
            f"- plan_block {block.id}: {start}-{end} {block.kind.value}{target}, "
            f"{block.status.value}{pinned}"
        )
    return lines


async def build_working_memory(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID | None,
    now: datetime,
) -> str | None:
    """The working-memory text (no header), or None when every section is empty."""
    tz = await user_timezone(session, settings, user_id)
    now = as_utc(now)
    sections: list[tuple[str, list[str]]] = []
    if conversation_id is not None:
        sections.append(
            (
                "Schedule items and tasks touched in this conversation (newest first):",
                await _touched(session, user_id, conversation_id, tz),
            )
        )
    sections += [
        ("Pending approvals:", await _approvals(session, user_id, now)),
        ("Open document imports:", await _imports(session, user_id, now)),
        (
            "Latest proactive messages (24 h), numbered refs:",
            await _proactive(session, user_id, now, tz),
        ),
        ("Today's plan blocks:", await _plan_blocks(session, user_id, now, tz)),
    ]
    parts = [f"{heading}\n" + "\n".join(lines) for heading, lines in sections if lines]
    if not parts:
        return None
    text = f"Timezone {tz}; now {_local(now, tz)}.\n" + "\n".join(parts)
    if len(text) > MAX_CHARS:
        text = text[: MAX_CHARS - 1].rsplit("\n", 1)[0] + "\n…"
    return text

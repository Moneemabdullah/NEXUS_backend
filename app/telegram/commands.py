"""Deterministic Telegram commands for a linked owner: texts, /tasks, /today and /status.

Everything shown comes from the database or from a registered tool's result; nothing is
invented. /tasks runs the existing ``list_tasks`` tool through the policy and executor so it
is audited like any agent tool call.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.activity import ActivityLogger
from app.agent.executor import execute_tool
from app.agent.policy import Decision, PermissionPolicy
from app.agent.tools.base import ToolContext
from app.agent.tools.builtin import PENDING_TASK_STATUSES
from app.agent.tools.registry import ArgumentValidationError, ToolRegistry
from app.core.config import Settings
from app.models import (
    AutonomyLevel,
    Conversation,
    Priority,
    Schedule,
    Task,
    TelegramAccount,
    User,
    UserProfile,
)
from app.telegram.api import InlineKeyboard
from app.telegram.formatting import bold, escape
from app.utils.time import ensure_aware

PENDING_STATUSES = PENDING_TASK_STATUSES
MAX_LISTED = 25
TOOL_LIMIT = 50

PRIORITY_EMOJI = {
    Priority.URGENT.value: "🔴",
    Priority.HIGH.value: "🔴",
    Priority.MEDIUM.value: "🟡",
    Priority.LOW.value: "🟢",
}

BRIEFING_REQUEST = (
    "Give me a concise daily briefing for today: overdue and due-today tasks, what's pending, "
    "and what to focus on."
)

UNLINK_CONFIRM = "unl:yes"
UNLINK_CANCEL = "unl:no"

LINK_INSTRUCTIONS = (
    "🔗 <b>Link your NEXUS account</b>\n\n"
    "1. In the NEXUS admin panel, create a Telegram link code "
    "(POST /api/v1/integrations/telegram/link-code).\n"
    "2. Send it here as: <code>/start YOUR_CODE</code>\n\n"
    "Codes are single-use and expire after a few minutes."
)
UNLINKED_REPLY = "This is a private NEXUS bot. Link your account first: /link"
LINKED_REPLY = "✅ Telegram is linked to your NEXUS account.\n\nSend /help to see what I can do."
INVALID_CODE_REPLY = (
    "That link code is invalid or has expired. Create a new one in the NEXUS admin panel."
)
CONFLICT_REPLY = "This Telegram account can't be linked to that NEXUS account."

HELP_TEXT = (
    "<b>NEXUS on Telegram</b>\n\n"
    "Just write to me to chat with your NEXUS assistant.\n\n"
    "/tasks - pending tasks\n"
    "/today - due today, overdue and today's schedule\n"
    "/briefing - a short daily briefing\n"
    "/new - start a new conversation\n"
    "/status - connection status\n"
    "/link - how linking works\n"
    "/unlink - disconnect this Telegram account\n"
    "/help - this list"
)
ALREADY_LINKED = (
    "This Telegram account is already linked to NEXUS.\n\n"
    "To link a different account, send /unlink first, then create a new link code in the "
    "NEXUS admin panel and send <code>/start CODE</code>."
)
NEW_CONVERSATION = "🆕 Started a new conversation. Your next message begins a fresh chat."
UNLINK_PROMPT = (
    "Unlink this Telegram account from NEXUS? You will stop receiving NEXUS messages here."
)


def unlink_keyboard() -> InlineKeyboard:
    return {
        "inline_keyboard": [
            [
                {"text": "Unlink", "callback_data": UNLINK_CONFIRM},
                {"text": "Cancel", "callback_data": UNLINK_CANCEL},
            ]
        ]
    }


@dataclass(frozen=True)
class Command:
    name: str  # lower-case, with the leading slash, e.g. "/tasks"
    args: str


def parse_command(text: str) -> Command | None:
    """``/Start@NexusBot  abc`` -> Command("/start", "abc"). None for non-commands."""
    stripped = text.strip()
    if not stripped.startswith("/"):
        return None
    head, _, rest = stripped.partition(" ")
    name = head.split("@", 1)[0].lower()
    if len(name) < 2:
        return None
    return Command(name, rest.strip())


@dataclass(frozen=True)
class UserPrefs:
    timezone: str
    autonomy: AutonomyLevel


async def user_prefs(session: AsyncSession, user_id: uuid.UUID, settings: Settings) -> UserPrefs:
    profile = await session.scalar(select(UserProfile).where(UserProfile.user_id == user_id))
    tz = profile.timezone if profile else settings.default_timezone
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        tz = settings.default_timezone
    autonomy = profile.autonomy_level if profile else AutonomyLevel.ASK_BEFORE_ACTING
    return UserPrefs(tz, autonomy)


def _local_due(value: datetime | str | None, tz: str) -> datetime | None:
    if value is None:
        return None
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    return ensure_aware(parsed).astimezone(ZoneInfo(tz))


def _format_due(due: datetime | None, today: date) -> str:
    if due is None:
        return ""
    if due.date() == today:
        label = f"today {due:%H:%M}"
    elif due.date() == today + timedelta(days=1):
        label = f"tomorrow {due:%H:%M}"
    else:
        label = f"{due:%a %d %b %H:%M}"
    overdue = " ⚠️ overdue" if due.date() < today else ""
    return f" — due {label}{overdue}"


def format_task_line(
    title: str, priority: str, due_at: datetime | str | None, tz: str, today: date
) -> str:
    emoji = PRIORITY_EMOJI.get(priority, "⚪")
    return f"{emoji} {escape(title)}{_format_due(_local_due(due_at, tz), today)}"


# --- /tasks ---------------------------------------------------------------------------------


class CommandUnavailableError(Exception):
    """The command's tool is missing, denied, or failed. Message is safe to show."""


async def _list_tasks_tool(
    *,
    session: AsyncSession,
    settings: Settings,
    registry: ToolRegistry,
    policy: PermissionPolicy,
    now: Callable[[], datetime],
    user_id: uuid.UUID,
    prefs: UserPrefs,
) -> list[dict[str, Any]]:
    tool = registry.get("list_tasks")
    if tool is None:
        raise CommandUnavailableError("Task listing is not available right now.")
    if policy.evaluate(tool, prefs.autonomy).decision is not Decision.ALLOW:
        raise CommandUnavailableError("Task listing is not allowed right now.")
    try:
        args = registry.validate_arguments(tool, {"pending": True, "limit": TOOL_LIMIT})
    except ArgumentValidationError:
        raise CommandUnavailableError("Task listing is not available right now.") from None
    ctx = ToolContext(
        session=session, user_id=user_id, settings=settings, timezone=prefs.timezone, now=now
    )
    outcome = await execute_tool(
        tool,
        args,
        ctx,
        ActivityLogger(session, user_id),
        default_timeout=settings.agent_default_tool_timeout_seconds,
    )
    if outcome.status != "succeeded" or outcome.result is None:
        raise CommandUnavailableError("I couldn't load your tasks. Please try again.")
    tasks = outcome.result.get("tasks", [])
    return [t for t in tasks if isinstance(t, dict)]


async def tasks_text(
    *,
    session: AsyncSession,
    settings: Settings,
    registry: ToolRegistry,
    policy: PermissionPolicy,
    now: Callable[[], datetime],
    user_id: uuid.UUID,
) -> str:
    """Pending tasks via one audited call of the registered ``list_tasks`` tool.
    The caller commits."""
    prefs = await user_prefs(session, user_id, settings)
    tasks = await _list_tasks_tool(
        session=session,
        settings=settings,
        registry=registry,
        policy=policy,
        now=now,
        user_id=user_id,
        prefs=prefs,
    )
    if not tasks:
        return "✅ You have no pending tasks."

    def sort_key(task: dict[str, Any]) -> tuple[int, str]:
        due = task.get("due_at")
        local = _local_due(due, "UTC") if isinstance(due, str) else None
        return (0, local.isoformat()) if local else (1, str(task.get("created_at") or ""))

    tasks.sort(key=sort_key)
    today = now().astimezone(ZoneInfo(prefs.timezone)).date()
    lines = [bold(f"Pending tasks ({len(tasks)})"), ""]
    for task in tasks[:MAX_LISTED]:
        due = task.get("due_at")
        lines.append(
            format_task_line(
                str(task.get("title", "")),
                str(task.get("priority", "")),
                due if isinstance(due, str) else None,
                prefs.timezone,
                today,
            )
        )
    if len(tasks) > MAX_LISTED:
        lines.append(f"…and {len(tasks) - MAX_LISTED} more.")
    return "\n".join(lines)


# --- /today ---------------------------------------------------------------------------------


def _block_line(block: dict[str, Any]) -> str | None:
    start = block.get("start") or block.get("start_time") or block.get("starts_at")
    end = block.get("end") or block.get("end_time") or block.get("ends_at")
    label = block.get("title") or block.get("label") or block.get("task") or block.get("name")
    if not (start or end or label):
        return None
    times = "-".join(str(v) for v in (start, end) if v)
    text = " ".join(part for part in (times, str(label) if label else "") if part)
    return f"• {escape(text)}"


async def today_text(
    *, session: AsyncSession, settings: Settings, now: Callable[[], datetime], user_id: uuid.UUID
) -> str:
    prefs = await user_prefs(session, user_id, settings)
    zone = ZoneInfo(prefs.timezone)
    local_now = now().astimezone(zone)
    today = local_now.date()
    end_of_today = datetime.combine(today + timedelta(days=1), time.min, tzinfo=zone)
    rows = await session.scalars(
        select(Task)
        .where(
            Task.user_id == user_id,
            Task.status.in_(PENDING_STATUSES),
            Task.due_at.is_not(None),
            Task.due_at < end_of_today.astimezone(ZoneInfo("UTC")),
        )
        .order_by(Task.due_at.asc(), Task.created_at.asc())
        .limit(TOOL_LIMIT)
    )
    tasks = list(rows.all())
    overdue: list[Task] = []
    due_today: list[Task] = []
    for task in tasks:
        local = _local_due(task.due_at, prefs.timezone)
        (overdue if local is not None and local.date() < today else due_today).append(task)

    lines = [bold(f"Today — {local_now:%A %d %B}"), ""]
    if not tasks:
        lines.append("No tasks due today or overdue.")
    if overdue:
        lines.append(bold(f"Overdue ({len(overdue)})"))
        lines += [
            format_task_line(t.title, t.priority.value, t.due_at, prefs.timezone, today)
            for t in overdue[:MAX_LISTED]
        ]
    if due_today:
        if overdue:
            lines.append("")
        lines.append(bold(f"Due today ({len(due_today)})"))
        lines += [
            format_task_line(t.title, t.priority.value, t.due_at, prefs.timezone, today)
            for t in due_today[:MAX_LISTED]
        ]

    schedule = await session.scalar(
        select(Schedule).where(Schedule.user_id == user_id, Schedule.plan_date == today)
    )
    lines.append("")
    if schedule is None:
        lines.append("No schedule planned for today.")
    else:
        lines.append(bold(f"Schedule ({schedule.status.value})"))
        if schedule.summary:
            lines.append(escape(schedule.summary))
        blocks = [b for b in (schedule.blocks or []) if isinstance(b, dict)]
        rendered = [line for line in (_block_line(b) for b in blocks) if line]
        lines += rendered[:MAX_LISTED]
        if not schedule.summary and not rendered:
            lines.append("The schedule has no blocks yet.")
    return "\n".join(lines)


# --- /status --------------------------------------------------------------------------------


async def status_text(
    *, session: AsyncSession, settings: Settings, account: TelegramAccount, user: User
) -> str:
    who = account.first_name or ""
    if account.username:
        who = f"{who} (@{account.username})" if who else f"@{account.username}"
    key = settings.groq_api_key
    ai_ready = key is not None and bool(key.get_secret_value().strip())
    lines = [
        bold("NEXUS status"),
        "",
        f"Linked as: {escape(who or 'your Telegram account')}",
        f"AI provider configured: {'yes' if ai_ready else 'no'}",
        f"Environment: {escape(settings.environment)}",
    ]
    if account.conversation_id is not None:
        conversation = await session.scalar(
            select(Conversation).where(
                Conversation.id == account.conversation_id, Conversation.user_id == user.id
            )
        )
        if conversation is not None:
            title = conversation.title or "Untitled"
            lines.append(f"Current conversation: {escape(title)}")
    else:
        lines.append("Current conversation: none (your next message starts one)")
    return "\n".join(lines)

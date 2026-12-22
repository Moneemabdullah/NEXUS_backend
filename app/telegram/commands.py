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
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.activity import ActivityLogger
from app.agent.executor import execute_tool
from app.agent.policy import Decision, PermissionPolicy
from app.agent.tools.base import ToolContext
from app.agent.tools.builtin import PENDING_TASK_STATUSES
from app.agent.tools.registry import ArgumentValidationError, ToolRegistry
from app.core.config import Settings
from app.core.logging import get_logger
from app.integrations.context.daily import DailyContextService
from app.integrations.google.scopes import granted_capabilities
from app.integrations.types import CalendarEventItem, WeatherReport
from app.models import (
    AutonomyLevel,
    Conversation,
    Integration,
    IntegrationProvider,
    IntegrationStatus,
    PlanBlock,
    PlanBlockKind,
    PlanBlockStatus,
    Priority,
    Reminder,
    ReminderStatus,
    Schedule,
    ScheduleItem,
    Task,
    TelegramAccount,
    User,
    UserProfile,
)
from app.telegram.api import InlineKeyboard
from app.telegram.formatting import bold, escape
from app.utils.time import ensure_aware

logger = get_logger(__name__)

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

# Inline navigation. "v:" edits the pressed message in place (refresh / switch view);
# "n:" sends the view as a new message (used under agent replies, which must stay visible).
VIEW_TASKS = "v:tasks"
VIEW_TODAY = "v:today"
NEW_TASKS = "n:tasks"
NEW_TODAY = "n:today"
VIEW_PLAN = "v:plan"
VIEW_WEEK = "v:week"
VIEW_REMINDERS = "v:reminders"
VIEW_CALLBACKS = {
    VIEW_TASKS: "/tasks",
    VIEW_TODAY: "/today",
    VIEW_PLAN: "/plan",
    VIEW_WEEK: "/week",
    VIEW_REMINDERS: "/reminders",
}
NEW_CALLBACKS = {NEW_TASKS: "/tasks", NEW_TODAY: "/today"}

# Per-task actions: "tsk:<action>:<task uuid hex>" (max 38 bytes; Telegram allows 64).
TASK_PREFIX = "tsk:"
TASK_DONE = "d"
TASK_TOMORROW = "t"
MAX_TASK_BUTTONS = 8
BUTTON_TITLE_LENGTH = 22
DEFAULT_DUE_TIME = time(9, 0)

# Phase 6 buttons (PLAN6 I.4). Data is only a pointer: the handler re-checks the presser
# and every service/tool scopes the row by the linked user.
CHECKIN_PREFIX = "ci:"
CHECKIN_ACTIONS = ("d", "p", "t")  # done, partly, tomorrow: "ci:<a>:<32 hex>"
CHECKIN_ALL = "a"  # "ci:a:<yyyymmdd>"
REMINDER_PREFIX = "rm:"
REMINDER_SNOOZE = "s"
REMINDER_DONE = "d"
REMINDER_CANCEL = "c"
REMINDER_ACTIONS = (REMINDER_SNOOZE, REMINDER_DONE, REMINDER_CANCEL)
PLAN_PREFIX = "pl:"
PLAN_OK = "ok"

# Persistent quick-reply keyboard under the text box. A tap sends the label as a message,
# which the handler maps back to the command.
QUICK_BUTTONS = {
    "📋 Tasks": "/tasks",
    "📅 Today": "/today",
    "📰 Briefing": "/briefing",
    "❓ Help": "/help",
}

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
    "/plan - today's plan\n"
    "/week - this week's plan\n"
    "/reminders - upcoming reminders\n"
    "/new - start a new conversation\n"
    "/status - connection status\n"
    "/link - how linking works\n"
    "/unlink - disconnect this Telegram account\n"
    "/help - this list\n\n"
    "Send a PDF, a photo or a text file of a routine or exam schedule and I'll read it; "
    "nothing is saved until you confirm.\n\n"
    "Use the buttons under the text box for quick access, and the ✅ / ⏰ buttons under "
    "/tasks to complete or postpone a task."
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


def quick_keyboard() -> dict[str, Any]:
    """Reply keyboard shown under the text box for a linked owner."""
    labels = list(QUICK_BUTTONS)
    return {
        "keyboard": [[{"text": t} for t in labels[:2]], [{"text": t} for t in labels[2:]]],
        "resize_keyboard": True,
        "is_persistent": True,
        "input_field_placeholder": "Message NEXUS…",
    }


def remove_keyboard() -> dict[str, Any]:
    return {"remove_keyboard": True}


def today_keyboard() -> InlineKeyboard:
    return {
        "inline_keyboard": [
            [
                {"text": "📋 Tasks", "callback_data": VIEW_TASKS},
                {"text": "🔄 Refresh", "callback_data": VIEW_TODAY},
            ]
        ]
    }


def followup_keyboard() -> InlineKeyboard:
    """Under an agent reply such as /briefing: open a view as a new message."""
    return {
        "inline_keyboard": [
            [
                {"text": "📋 Tasks", "callback_data": NEW_TASKS},
                {"text": "📅 Today", "callback_data": NEW_TODAY},
            ]
        ]
    }


def _short(title: str) -> str:
    title = " ".join(title.split())
    if len(title) <= BUTTON_TITLE_LENGTH:
        return title
    return title[: BUTTON_TITLE_LENGTH - 1].rstrip() + "…"


def tasks_keyboard(tasks: list[dict[str, Any]]) -> InlineKeyboard:
    rows: list[list[dict[str, str]]] = []
    for index, task in enumerate(tasks[:MAX_TASK_BUTTONS], start=1):
        try:
            task_hex = uuid.UUID(str(task.get("id"))).hex
        except ValueError:
            continue
        title = _short(str(task.get("title", "")))
        rows.append(
            [
                {
                    "text": f"✅ {index}. {title}",
                    "callback_data": f"{TASK_PREFIX}{TASK_DONE}:{task_hex}",
                },
                {
                    "text": "⏰ Tomorrow",
                    "callback_data": f"{TASK_PREFIX}{TASK_TOMORROW}:{task_hex}",
                },
            ]
        )
    rows.append(
        [
            {"text": "🔄 Refresh", "callback_data": VIEW_TASKS},
            {"text": "📅 Today", "callback_data": VIEW_TODAY},
        ]
    )
    return {"inline_keyboard": rows}


def parse_task_callback(data: str) -> tuple[str, uuid.UUID] | None:
    if not data.startswith(TASK_PREFIX):
        return None
    action, _, raw = data[len(TASK_PREFIX) :].partition(":")
    if action not in (TASK_DONE, TASK_TOMORROW) or len(raw) != 32:
        return None
    try:
        return action, uuid.UUID(hex=raw)
    except ValueError:
        return None


def _hex_id(raw: str) -> uuid.UUID | None:
    if len(raw) != 32 or any(c not in "0123456789abcdef" for c in raw):
        return None
    return uuid.UUID(hex=raw)


def _yyyymmdd(raw: str) -> date | None:
    if len(raw) != 8 or not raw.isdigit():
        return None
    try:
        return date(int(raw[:4]), int(raw[4:6]), int(raw[6:]))
    except ValueError:
        return None


def parse_checkin_callback(data: str) -> tuple[str, uuid.UUID | date] | None:
    """``ci:d|p|t:<hex>`` -> (action, id); ``ci:a:<yyyymmdd>`` -> ("a", date)."""
    if not data.startswith(CHECKIN_PREFIX):
        return None
    action, _, raw = data[len(CHECKIN_PREFIX) :].partition(":")
    if action == CHECKIN_ALL:
        day = _yyyymmdd(raw)
        return (action, day) if day is not None else None
    ref = _hex_id(raw) if action in CHECKIN_ACTIONS else None
    return (action, ref) if ref is not None else None


def reminder_data(action: str, reminder_id: uuid.UUID) -> str:
    return f"{REMINDER_PREFIX}{action}:{reminder_id.hex}"


def parse_reminder_callback(data: str) -> tuple[str, uuid.UUID] | None:
    if not data.startswith(REMINDER_PREFIX):
        return None
    action, _, raw = data[len(REMINDER_PREFIX) :].partition(":")
    ref = _hex_id(raw) if action in REMINDER_ACTIONS else None
    return (action, ref) if ref is not None else None


def plan_ok_data(day: date) -> str:
    return f"{PLAN_PREFIX}{PLAN_OK}:{day:%Y%m%d}"


def parse_plan_callback(data: str) -> date | None:
    """``pl:ok:<yyyymmdd>`` -> the day whose proposed blocks to confirm."""
    if not data.startswith(f"{PLAN_PREFIX}{PLAN_OK}:"):
        return None
    return _yyyymmdd(data[len(PLAN_PREFIX) + len(PLAN_OK) + 1 :])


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
    text, _ = await tasks_view(
        session=session,
        settings=settings,
        registry=registry,
        policy=policy,
        now=now,
        user_id=user_id,
    )
    return text


async def tasks_view(
    *,
    session: AsyncSession,
    settings: Settings,
    registry: ToolRegistry,
    policy: PermissionPolicy,
    now: Callable[[], datetime],
    user_id: uuid.UUID,
) -> tuple[str, InlineKeyboard]:
    """Pending tasks via one audited call of the registered ``list_tasks`` tool, with
    per-task buttons for the first few. The caller commits."""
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
        return "✅ You have no pending tasks.", tasks_keyboard([])

    def sort_key(task: dict[str, Any]) -> tuple[int, str]:
        due = task.get("due_at")
        local = _local_due(due, "UTC") if isinstance(due, str) else None
        return (0, local.isoformat()) if local else (1, str(task.get("created_at") or ""))

    tasks.sort(key=sort_key)
    today = now().astimezone(ZoneInfo(prefs.timezone)).date()
    lines = [bold(f"Pending tasks ({len(tasks)})"), ""]
    for index, task in enumerate(tasks[:MAX_LISTED], start=1):
        due = task.get("due_at")
        line = format_task_line(
            str(task.get("title", "")),
            str(task.get("priority", "")),
            due if isinstance(due, str) else None,
            prefs.timezone,
            today,
        )
        lines.append(f"{index}. {line}" if index <= MAX_TASK_BUTTONS else line)
    if len(tasks) > MAX_LISTED:
        lines.append(f"…and {len(tasks) - MAX_LISTED} more.")
    return "\n".join(lines), tasks_keyboard(tasks)


# --- task buttons ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskActionResult:
    ok: bool
    message: str  # short toast for answerCallbackQuery


def _tomorrow_due(current: datetime | None, tz: str, now: datetime) -> datetime:
    zone = ZoneInfo(tz)
    tomorrow = now.astimezone(zone).date() + timedelta(days=1)
    local_time = (
        ensure_aware(current).astimezone(zone).timetz().replace(tzinfo=None)
        if current is not None
        else DEFAULT_DUE_TIME
    )
    return datetime.combine(tomorrow, local_time, tzinfo=zone)


async def run_task_action(
    action: str,
    task_id: uuid.UUID,
    *,
    session: AsyncSession,
    settings: Settings,
    registry: ToolRegistry,
    policy: PermissionPolicy,
    now: Callable[[], datetime],
    user_id: uuid.UUID,
) -> TaskActionResult:
    """Apply a task button through the registered tool, the permission policy and the
    audited executor, exactly as an agent tool call would be. The pressed button is only a
    request: ownership is enforced by the tool's user scoping. The caller commits."""
    prefs = await user_prefs(session, user_id, settings)
    if action == TASK_DONE:
        tool_name, raw_args, done_text = (
            "update_task_status",
            {"task_id": str(task_id), "status": "done"},
            "✅ Marked as done",
        )
    else:
        current = await session.scalar(
            select(Task.due_at).where(Task.id == task_id, Task.user_id == user_id)
        )
        due = _tomorrow_due(current, prefs.timezone, now())
        tool_name, raw_args, done_text = (
            "reschedule_task",
            {"task_id": str(task_id), "due_at": due.isoformat()},
            f"⏰ Moved to tomorrow {due:%H:%M}",
        )
    return await run_tool_action(
        tool_name,
        raw_args,
        done_text,
        session=session,
        settings=settings,
        registry=registry,
        policy=policy,
        now=now,
        user_id=user_id,
        prefs=prefs,
        failed_text="That task no longer exists or couldn't be updated.",
    )


async def run_tool_action(
    tool_name: str,
    raw_args: dict[str, Any],
    ok_text: str,
    *,
    session: AsyncSession,
    settings: Settings,
    registry: ToolRegistry,
    policy: PermissionPolicy,
    now: Callable[[], datetime],
    user_id: uuid.UUID,
    prefs: UserPrefs | None = None,
    failed_text: str = "That couldn't be done. Please try again in chat.",
) -> TaskActionResult:
    """Run one registered tool for a button press: policy, argument validation and the
    audited executor, like an agent tool call. Only ALLOW runs (a button never creates an
    approval). The tool scopes every row by ``user_id``. The caller commits."""
    prefs = prefs or await user_prefs(session, user_id, settings)
    tool = registry.get(tool_name)
    if tool is None:
        return TaskActionResult(False, "That action is not available right now.")
    decision = policy.evaluate(tool, prefs.autonomy).decision
    if decision is Decision.DENY:
        return TaskActionResult(False, "That action is not allowed.")
    if decision is not Decision.ALLOW:
        return TaskActionResult(
            False, "Your autonomy setting requires approval for changes. Ask me in chat."
        )
    try:
        args = registry.validate_arguments(tool, raw_args)
    except ArgumentValidationError:
        return TaskActionResult(False, "That action is not available right now.")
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
    if outcome.status != "succeeded":
        return TaskActionResult(False, failed_text)
    return TaskActionResult(True, ok_text)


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

    lines.append("")
    lines += await plan_section(session, user_id, prefs.timezone, today)
    reminder_lines = await reminders_today(session, user_id, prefs.timezone, today)
    if reminder_lines:
        lines += ["", *reminder_lines]
    lines += await _context_lines(
        session=session, settings=settings, now=now, user_id=user_id, tz=prefs.timezone, day=today
    )
    return "\n".join(lines)


# --- plans: read from the stored plan (schedules + plan_blocks, written by the planner) -------

HIDDEN_BLOCK_STATUSES = (PlanBlockStatus.MOVED, PlanBlockStatus.CANCELLED)
BLOCK_MARKS = {
    PlanBlockStatus.DONE: "✅ ",
    PlanBlockStatus.PARTIAL: "½ ",
    PlanBlockStatus.SKIPPED: "⏭ ",
    PlanBlockStatus.IN_PROGRESS: "▶️ ",
}
WEEK_DAYS = 7
WEEK_TITLES_PER_DAY = 3
MAX_PLAN_ROWS = 200


@dataclass(frozen=True)
class PlanEntry:
    day: date
    starts_at: datetime
    ends_at: datetime
    kind: PlanBlockKind
    status: PlanBlockStatus
    title: str | None
    pinned: bool
    minutes: int


async def plan_entries(
    session: AsyncSession, user_id: uuid.UUID, start: date, days: int
) -> list[PlanEntry]:
    """Visible blocks (not moved/cancelled) of the user's plans for ``days`` days."""
    rows = await session.execute(
        select(PlanBlock, Schedule.plan_date, Task.title)
        .join(Schedule, PlanBlock.plan_id == Schedule.id)
        .outerjoin(Task, (PlanBlock.task_id == Task.id) & (Task.user_id == user_id))
        .where(
            PlanBlock.user_id == user_id,
            Schedule.user_id == user_id,
            Schedule.plan_date >= start,
            Schedule.plan_date < start + timedelta(days=days),
            PlanBlock.status.not_in(HIDDEN_BLOCK_STATUSES),
        )
        .order_by(Schedule.plan_date, PlanBlock.starts_at, PlanBlock.position)
        .limit(MAX_PLAN_ROWS)
    )
    return [
        PlanEntry(
            day=plan_date,
            starts_at=ensure_aware(block.starts_at),
            ends_at=ensure_aware(block.ends_at),
            kind=block.kind,
            status=block.status,
            title=title,
            pinned=block.pinned,
            minutes=block.planned_minutes,
        )
        for block, plan_date, title in rows.all()
    ]


def plan_entry_line(entry: PlanEntry, tz: str) -> str:
    zone = ZoneInfo(tz)
    start, end = entry.starts_at.astimezone(zone), entry.ends_at.astimezone(zone)
    label = "☕ Break" if entry.kind is PlanBlockKind.BREAK else (entry.title or "Task")
    pin = " 📌" if entry.pinned else ""
    mark = BLOCK_MARKS.get(entry.status, "")
    return f"• {start:%H:%M}-{end:%H:%M} {mark}{escape(label)}{pin}"


def _duration(minutes: int) -> str:
    hours, rest = divmod(max(minutes, 0), 60)
    if hours and rest:
        return f"{hours} h {rest} min"
    return f"{hours} h" if hours else f"{rest} min"


async def plan_section(session: AsyncSession, user_id: uuid.UUID, tz: str, day: date) -> list[str]:
    """Today's plan from the planner's blocks; a legacy JSON-only schedule as the fallback."""
    schedule = await session.scalar(
        select(Schedule).where(Schedule.user_id == user_id, Schedule.plan_date == day)
    )
    entries = await plan_entries(session, user_id, day, 1)
    if entries:
        tasks = [e for e in entries if e.kind is PlanBlockKind.TASK]
        minutes = sum(e.minutes for e in tasks)
        lines = [bold(f"Plan ({len(tasks)} blocks, {_duration(minutes)})")]
        lines += [plan_entry_line(e, tz) for e in entries[:MAX_LISTED]]
        if len(entries) > MAX_LISTED:
            lines.append(f"…and {len(entries) - MAX_LISTED} more.")
        if schedule is not None and (schedule.overload_minutes or 0) > 0:
            lines.append(f"⚠️ More work is due than fits: {_duration(schedule.overload_minutes)}")
        return lines
    if schedule is None:
        return ["No schedule planned for today."]
    lines = [bold(f"Schedule ({schedule.status.value})")]
    if schedule.summary:
        lines.append(escape(schedule.summary))
    blocks = [b for b in (schedule.blocks or []) if isinstance(b, dict)]
    rendered = [line for line in (_block_line(b) for b in blocks) if line]
    lines += rendered[:MAX_LISTED]
    if not schedule.summary and not rendered:
        lines.append("The schedule has no blocks yet.")
    return lines


def plan_keyboard(day: date, *, can_confirm: bool) -> InlineKeyboard:
    rows: list[list[dict[str, str]]] = []
    if can_confirm:
        rows.append([{"text": "👍 Plan OK", "callback_data": plan_ok_data(day)}])
    rows.append(
        [
            {"text": "📆 Week", "callback_data": VIEW_WEEK},
            {"text": "🔄 Refresh", "callback_data": VIEW_PLAN},
        ]
    )
    return {"inline_keyboard": rows}


async def plan_view(
    *, session: AsyncSession, settings: Settings, now: Callable[[], datetime], user_id: uuid.UUID
) -> tuple[str, InlineKeyboard]:
    prefs = await user_prefs(session, user_id, settings)
    local_now = now().astimezone(ZoneInfo(prefs.timezone))
    today = local_now.date()
    lines = [bold(f"Plan — {local_now:%A %d %B}"), ""]
    lines += await plan_section(session, user_id, prefs.timezone, today)
    proposed = any(
        e.status is PlanBlockStatus.PROPOSED and e.kind is PlanBlockKind.TASK
        for e in await plan_entries(session, user_id, today, 1)
    )
    return "\n".join(lines), plan_keyboard(today, can_confirm=proposed)


async def week_view(
    *, session: AsyncSession, settings: Settings, now: Callable[[], datetime], user_id: uuid.UUID
) -> tuple[str, InlineKeyboard]:
    prefs = await user_prefs(session, user_id, settings)
    today = now().astimezone(ZoneInfo(prefs.timezone)).date()
    entries = await plan_entries(session, user_id, today, WEEK_DAYS)
    result = await session.execute(
        select(Schedule.plan_date, Schedule.overload_minutes).where(
            Schedule.user_id == user_id,
            Schedule.plan_date >= today,
            Schedule.plan_date < today + timedelta(days=WEEK_DAYS),
        )
    )
    overloads: dict[date, int] = {day: minutes or 0 for day, minutes in result.all()}
    lines = [bold("This week's plan"), ""]
    for offset in range(WEEK_DAYS):
        day = today + timedelta(days=offset)
        tasks = [e for e in entries if e.day == day and e.kind is PlanBlockKind.TASK]
        minutes = sum(e.minutes for e in tasks)
        summary = f"{len(tasks)} blocks, {_duration(minutes)}" if tasks else "nothing planned"
        lines.append(f"{bold(f'{day:%a %d %b}')} — {summary}")
        lines += [plan_entry_line(e, prefs.timezone) for e in tasks[:WEEK_TITLES_PER_DAY]]
        if len(tasks) > WEEK_TITLES_PER_DAY:
            lines.append(f"…and {len(tasks) - WEEK_TITLES_PER_DAY} more")
        if overloads.get(day, 0) > 0:
            lines.append(f"⚠️ Over capacity by {_duration(overloads[day])}")
    keyboard: InlineKeyboard = {
        "inline_keyboard": [
            [
                {"text": "📅 Today's plan", "callback_data": VIEW_PLAN},
                {"text": "🔄 Refresh", "callback_data": VIEW_WEEK},
            ]
        ]
    }
    return "\n".join(lines), keyboard


# --- reminders ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReminderEntry:
    id: uuid.UUID
    remind_at: datetime
    label: str
    task_id: uuid.UUID | None


async def scheduled_reminders(
    session: AsyncSession, user_id: uuid.UUID, start: datetime, end: datetime
) -> list[ReminderEntry]:
    rows = await session.execute(
        select(Reminder, Task.title, ScheduleItem.title)
        .outerjoin(Task, (Reminder.task_id == Task.id) & (Task.user_id == user_id))
        .outerjoin(
            ScheduleItem,
            (Reminder.schedule_item_id == ScheduleItem.id) & (ScheduleItem.user_id == user_id),
        )
        .where(
            Reminder.user_id == user_id,
            Reminder.status == ReminderStatus.SCHEDULED,
            Reminder.remind_at >= start,
            Reminder.remind_at < end,
        )
        .order_by(Reminder.remind_at, Reminder.id)
        .limit(MAX_LISTED + 1)
    )
    return [
        ReminderEntry(
            id=reminder.id,
            remind_at=ensure_aware(reminder.remind_at),
            label=reminder.title
            or task_title
            or item_title
            or reminder.kind.value.replace("_", " "),
            task_id=reminder.task_id,
        )
        for reminder, task_title, item_title in rows.all()
    ]


def _reminder_line(entry: ReminderEntry, tz: str, today: date) -> str:
    local = entry.remind_at.astimezone(ZoneInfo(tz))
    when = f"{local:%H:%M}" if local.date() == today else f"{local:%a %d %b %H:%M}"
    return f"⏰ {escape(when)} {escape(entry.label)}"


async def reminders_today(
    session: AsyncSession, user_id: uuid.UUID, tz: str, day: date
) -> list[str]:
    start = datetime.combine(day, time.min, tzinfo=ZoneInfo(tz))
    entries = await scheduled_reminders(session, user_id, start, start + timedelta(days=1))
    if not entries:
        return []
    return [
        bold(f"Reminders ({len(entries)})"),
        *[_reminder_line(e, tz, day) for e in entries[:MAX_LISTED]],
    ]


async def reminders_view(
    *, session: AsyncSession, settings: Settings, now: Callable[[], datetime], user_id: uuid.UUID
) -> tuple[str, InlineKeyboard]:
    prefs = await user_prefs(session, user_id, settings)
    current = now()
    today = current.astimezone(ZoneInfo(prefs.timezone)).date()
    entries = await scheduled_reminders(
        session, user_id, current, current + timedelta(days=WEEK_DAYS)
    )
    rows: list[list[dict[str, str]]] = []
    if not entries:
        lines = ["⏰ No reminders scheduled for the next 7 days."]
    else:
        lines = [bold("Upcoming reminders"), ""]
        for index, entry in enumerate(entries[:MAX_LISTED], start=1):
            lines.append(f"{index}. {_reminder_line(entry, prefs.timezone, today)}")
            if index <= MAX_TASK_BUTTONS:
                rows.append(
                    [
                        {
                            "text": f"✖ {index}. {_short(entry.label)}",
                            "callback_data": reminder_data(REMINDER_CANCEL, entry.id),
                        }
                    ]
                )
        if len(entries) > MAX_LISTED:
            lines.append("…and more.")
        lines += ["", "Reminders are sent to Telegram when they are due."]
    rows.append([{"text": "🔄 Refresh", "callback_data": VIEW_REMINDERS}])
    return "\n".join(lines), {"inline_keyboard": rows}


# Calendar events and weather appended to /today. Reads stored data only (never calls Google)
# plus the cached WeatherService; any failure leaves /today exactly as it was before.


async def _google_connected(session: AsyncSession, user_id: uuid.UUID) -> bool:
    integration = await session.scalar(
        select(Integration).where(
            Integration.user_id == user_id, Integration.provider == IntegrationProvider.GOOGLE
        )
    )
    return (
        integration is not None
        and integration.encrypted_credentials is not None
        and integration.status in (IntegrationStatus.CONNECTED, IntegrationStatus.ERROR)
    )


def _event_line(event: CalendarEventItem, tz: str) -> str:
    if event.is_all_day:
        when = "All day"
    else:
        zone = ZoneInfo(tz)
        start = ensure_aware(event.starts_at).astimezone(zone)
        end = ensure_aware(event.ends_at).astimezone(zone)
        when = f"{start:%H:%M}-{end:%H:%M}"
    return f"• {escape(when)} {escape(event.title)}"


def _weather_line(report: WeatherReport, day: date) -> str | None:
    forecast = next((d for d in report.daily if d.date == day), None)
    parts: list[str] = []
    condition = (forecast.condition if forecast else None) or (
        report.current.condition if report.current else None
    )
    if condition:
        parts.append(condition)
    if (
        forecast
        and forecast.temperature_min_c is not None
        and forecast.temperature_max_c is not None
    ):
        parts.append(f"{forecast.temperature_min_c:.0f}-{forecast.temperature_max_c:.0f}°C")
    elif report.current and report.current.temperature_c is not None:
        parts.append(f"{report.current.temperature_c:.0f}°C")
    if forecast and forecast.precipitation_probability_max is not None:
        parts.append(f"rain {forecast.precipitation_probability_max}%")
    if not parts:
        return None
    stale = " (cached)" if report.stale else ""
    return f"🌤 Weather in {escape(report.location.name)}: {escape(', '.join(parts))}{stale}"


async def _context_lines(
    *,
    session: AsyncSession,
    settings: Settings,
    now: Callable[[], datetime],
    user_id: uuid.UUID,
    tz: str,
    day: date,
) -> list[str]:
    try:
        connected = await _google_connected(session, user_id)
        if not connected and not settings.weather_default_location:
            return []
        daily = await DailyContextService(session, settings, user_id, now=now).build(day)
    except SQLAlchemyError:
        logger.warning("telegram_today_context_failed", error_type="database")
        await session.rollback()  # /today only read before this point
        return []
    except Exception as exc:  # never break /today because of an integration
        logger.warning("telegram_today_context_failed", error_type=type(exc).__name__)
        return []
    lines: list[str] = []
    if connected:
        events = [e for e in daily.events if e.status != "cancelled"]
        lines += ["", bold(f"Calendar ({len(events)})")]
        if events:
            lines += [_event_line(e, tz) for e in events[:MAX_LISTED]]
            if len(events) > MAX_LISTED:
                lines.append(f"…and {len(events) - MAX_LISTED} more.")
        else:
            lines.append("No calendar events today.")
    weather = _weather_line(daily.weather, day) if daily.weather is not None else None
    if weather:
        lines += ["", weather]
    return lines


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
    lines += await _google_status_lines(session, user.id)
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


CALENDAR_WRITE_DISABLED = (
    "Calendar changes: not enabled — reconnect Google with calendar changes enabled"
)


async def _google_status_lines(session: AsyncSession, user_id: uuid.UUID) -> list[str]:
    """Whether Google is connected and Calendar changes (the calendar_write capability, i.e.
    the scope actually granted) are enabled. Never shows scopes or tokens."""
    integration = await session.scalar(
        select(Integration).where(
            Integration.user_id == user_id, Integration.provider == IntegrationProvider.GOOGLE
        )
    )
    if (
        integration is None
        or integration.encrypted_credentials is None
        or integration.status not in (IntegrationStatus.CONNECTED, IntegrationStatus.ERROR)
    ):
        return ["Google: not connected"]
    attention = " (needs attention)" if integration.status is IntegrationStatus.ERROR else ""
    lines = [f"Google: connected{attention}"]
    if "calendar_write" in granted_capabilities(list(integration.scopes or [])):
        lines.append("Calendar changes: enabled (each change needs your approval)")
    else:
        lines.append(CALENDAR_WRITE_DISABLED)
    return lines

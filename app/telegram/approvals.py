"""Telegram approval buttons on top of the Phase 3 ApprovalService.

Callback data is only a pointer: every press is re-checked against the linked account, and
ApprovalService scopes the lookup to the account's user, so another user's approval id is
simply "not found". Only this callback path resolves approvals from Telegram; a text message
saying "approve" never does.
"""

import asyncio
import json
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.approvals import ApprovalConflictError, ApprovalService
from app.core.config import Settings
from app.core.errors import NotFoundError
from app.core.logging import get_logger
from app.models import ApprovalRequest, ApprovalStatus, NotificationType, TelegramAccount
from app.notifications.service import NotificationDraft, NotificationService
from app.telegram.api import BotApi, InlineKeyboard
from app.telegram.errors import TelegramError
from app.telegram.formatting import (
    MAX_MESSAGE_LENGTH,
    bold,
    code,
    escape,
    italic,
    truncate,
)
from app.telegram.handler import TelegramDeps
from app.telegram.render import telegram_length
from app.telegram.schemas import TgCallbackQuery
from app.utils.redaction import redact_text, sanitize
from app.utils.time import ensure_aware

logger = get_logger(__name__)

CALLBACK_PREFIX = "apr"
# Upper bound for sending approval notifications after a turn (keeps requests bounded).
APPROVAL_NOTIFY_BUDGET_SECONDS = 20.0
MAX_CALLBACK_BYTES = 64
ARGS_SUMMARY_LIMIT = 300
ARGS_VALUE_LIMIT = 200
MAX_ARGUMENT_LINES = 12
INCOMPLETE_DETAILS_NOTE = (
    "Some details are shortened or hidden here. Review the full request in NEXUS before approving."
)
# Room left for the outcome line appended when the approval is resolved.
MAX_DESCRIPTION_LENGTH = MAX_MESSAGE_LENGTH - 600
RESULT_SUMMARY_LIMIT = 300
ERROR_SUMMARY_LIMIT = 300
REJECT_REASON = "Rejected in Telegram"

_ACTION_CODES: dict[str, Literal["approve", "reject"]] = {"a": "approve", "r": "reject"}

OUTCOME_EXECUTED = "callback:approval_executed"
OUTCOME_FAILED = "callback:approval_failed"
OUTCOME_REJECTED = "callback:approval_rejected"
OUTCOME_CONFLICT = "callback:approval_conflict"
OUTCOME_NOT_FOUND = "callback:approval_not_found"
OUTCOME_INVALID = "callback:invalid"
OUTCOME_UNAUTHORIZED = "ignored:callback_unauthorized"


@dataclass(frozen=True)
class ApprovalCallback:
    approval_id: uuid.UUID
    action: Literal["approve", "reject"]


def _callback_data(approval_id: uuid.UUID, code_: str) -> str:
    return f"{CALLBACK_PREFIX}:{code_}:{approval_id.hex}"


def approval_keyboard(approval_id: uuid.UUID) -> InlineKeyboard:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ Approve", "callback_data": _callback_data(approval_id, "a")},
                {"text": "❌ Reject", "callback_data": _callback_data(approval_id, "r")},
            ]
        ]
    }


def parse_callback(data: str | None) -> ApprovalCallback | None:
    if not data or len(data.encode("utf-8")) > MAX_CALLBACK_BYTES:
        return None
    parts = data.split(":")
    if len(parts) != 3:
        return None
    prefix, action_code, raw_id = parts
    action = _ACTION_CODES.get(action_code)
    if prefix != CALLBACK_PREFIX or action is None:
        return None
    # Exactly 32 lowercase hex digits: the form approval_keyboard produces.
    if len(raw_id) != 32 or any(c not in "0123456789abcdef" for c in raw_id):
        return None
    try:
        approval_id = uuid.UUID(hex=raw_id)
    except ValueError:
        return None
    return ApprovalCallback(approval_id=approval_id, action=action)


# --- message text ---------------------------------------------------------------------------


def _compact(value: Any, limit: int) -> str:
    """Sanitized (secrets redacted), compact JSON, truncated to ``limit`` characters."""
    text = json.dumps(
        sanitize(value, max_string=limit), ensure_ascii=False, separators=(", ", ": ")
    )
    return truncate(text, limit)


def _argument_lines(arguments: Any) -> tuple[list[str], bool]:
    """One escaped line per argument, every key shown. Returns (lines, complete): complete is
    False when any value was shortened or redacted, so the message can say so instead of
    letting the owner approve something they could not fully see."""
    if not isinstance(arguments, dict):
        text = _compact(arguments, ARGS_SUMMARY_LIMIT)
        return [code(text)], text == json.dumps(arguments, ensure_ascii=False)
    lines: list[str] = []
    complete = True
    for index, (key, value) in enumerate(arguments.items()):
        if index >= MAX_ARGUMENT_LINES:
            lines.append(escape(f"…and {len(arguments) - index} more field(s)"))
            return lines, False
        shown = sanitize({key: value}, max_string=ARGS_VALUE_LIMIT).get(key)
        raw = json.dumps(value, ensure_ascii=False, default=str)
        text = json.dumps(shown, ensure_ascii=False, default=str)
        if len(text) > ARGS_VALUE_LIMIT:
            text = truncate(text, ARGS_VALUE_LIMIT)
        if text != raw:
            complete = False
        lines.append(f"• {escape(str(key))}: {code(text)}")
    return lines, complete


# --- approval preview (server-computed by the tool's approval_preview hook) -----------------
# Values may quote untrusted text (Google event titles, document items): every line is
# escaped, cut to PREVIEW_LINE_CHARS and the whole preview to PREVIEW_MAX_LINES lines.

PREVIEW_MAX_LINES = 25
PREVIEW_LINE_CHARS = 160
PREVIEW_DESCRIPTION_CHARS = 330
_PREVIEW_HIDDEN = frozenset(
    {"etag", "action", "event_id", "schedule_item_id", "import_id", "id", "nexus_key"}
)
# Machine forms of a time range, hidden next to its human-readable "when".
_TIME_DETAIL = frozenset(
    {"start_date", "end_date", "starts_at", "ends_at", "start", "end", "all_day", "timezone"}
)
_PREVIEW_ORDER = (
    "title",
    "new_title",
    "calendar",
    "when",
    "before",
    "after",
    "changes",
    "location",
    "new_location",
    "reminders",
    "conflict_count",
    "conflicts",
    "items",
    "notifications",
)
_ENTRY_ORDER = (
    "position",
    "type",
    "course_code",
    "title",
    "when",
    "location",
    "kind",
    "change",
    "status",
)


def _label(key: str) -> str:
    return key.replace("_", " ").strip().capitalize() or "Detail"


def _scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def _ordered_items(mapping: dict[str, Any], order: Sequence[str]) -> list[tuple[str, Any]]:
    keys = [k for k in order if k in mapping] + [k for k in mapping if k not in order]
    hidden = _PREVIEW_HIDDEN | (_TIME_DETAIL if "when" in mapping else frozenset())
    return [
        (k, mapping[k])
        for k in keys
        if k not in hidden and k != "conflicts_checked" and mapping[k] not in (None, "", [], {})
    ]


def _entry(value: Any) -> str:
    """One list element on one line: a dict's values joined in a stable order."""
    if isinstance(value, dict):
        parts = [
            _scalar(v) if not isinstance(v, dict | list) else json.dumps(v, ensure_ascii=False)
            for _, v in _ordered_items(value, _ENTRY_ORDER)
        ]
        return " · ".join(parts)
    return _scalar(value)


def preview_lines(preview: dict[str, Any], *, prefix: str = "") -> list[str]:
    """Plain-text (unescaped) lines describing a preview dict, most important keys first."""
    lines: list[str] = []
    if "conflict_count" in preview and preview.get("conflicts_checked") is False:
        preview = {**preview, "conflict_count": "not checked"}
    for key, value in _ordered_items(preview, _PREVIEW_ORDER):
        label = f"{prefix}{key.replace('_', ' ')}" if prefix else _label(key)
        if isinstance(value, dict):
            if "when" in value:
                rest = [_scalar(v) for k, v in _ordered_items(value, ()) if k != "when"]
                lines.append(f"{label}: {' · '.join([str(value['when']), *rest])}")
            else:
                lines.extend(preview_lines(value, prefix=f"{label} "))
        elif isinstance(value, list):
            if all(not isinstance(v, dict | list) for v in value):
                lines.append(f"{label}: {', '.join(_scalar(v) for v in value)}")
            else:
                if not (key == "conflicts" and "conflict_count" in preview):
                    lines.append(f"{label}:")
                lines.extend(f"• {_entry(v)}" for v in value)
        elif key == "conflict_count":
            lines.append(f"Conflicts: {'none' if value == 0 else _scalar(value)}")
        else:
            lines.append(f"{label}: {_scalar(value)}")
    return lines


def render_preview(preview: dict[str, Any], *, max_lines: int = PREVIEW_MAX_LINES) -> list[str]:
    """Escaped HTML lines: at most ``max_lines`` (the last one says how many were left out)."""
    # Description lines get more room: they carry text the model will write to Google, and
    # the user must see it before approving (calendar previews cap it at 300 characters).
    lines = [
        truncate(
            " ".join(line.split()),
            PREVIEW_DESCRIPTION_CHARS
            if line.startswith(("Description:", "New description:"))
            else PREVIEW_LINE_CHARS,
        )
        for line in preview_lines(preview)
    ]
    if len(lines) > max_lines:
        hidden = len(lines) - (max_lines - 1)
        lines = [*lines[: max_lines - 1], f"…and {hidden} more"]
    return [escape(line) for line in lines]


def _describe(approval: ApprovalRequest) -> str:
    """HTML description of the request; every dynamic part is escaped. With a server-built
    preview, the preview is shown instead of the raw arguments. Always ≤ 4096 characters."""
    expires = ensure_aware(approval.expires_at).astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    head = [
        bold("Approval needed"),
        f"Action: {escape(approval.action)}",
        f"Tool: {code(approval.tool_name)}",
    ]
    tail = [f"Expires: {escape(expires)}"]
    preview = approval.preview if isinstance(approval.preview, dict) else None
    if preview:
        max_lines = PREVIEW_MAX_LINES
        while True:
            body = [bold("Preview"), *render_preview(preview, max_lines=max_lines)]
            text = "\n".join([*head, *body, *tail])
            if telegram_length(text) <= MAX_DESCRIPTION_LENGTH or max_lines <= 2:
                break
            max_lines -= 3
        return text
    lines = list(head)
    if approval.arguments:
        detail_lines, complete = _argument_lines(approval.arguments)
        lines.append("Details:")
        lines.extend(detail_lines)
        if not complete:
            lines.append(italic(INCOMPLETE_DETAILS_NOTE))
    lines.extend(tail)
    return "\n".join(lines)


def _outcome_line(approval: ApprovalRequest) -> str:
    """What the ApprovalRequest row says now. Never claims more than the row does."""
    status = approval.status
    if status is ApprovalStatus.EXECUTED:
        line = "✅ Approved and done"
        if approval.result:
            line += f"\nResult: {code(_compact(approval.result, RESULT_SUMMARY_LIMIT))}"
        return line
    if status is ApprovalStatus.FAILED:
        error = redact_text(
            approval.error_message or "unknown error", max_length=ERROR_SUMMARY_LIMIT
        )
        return f"⚠️ Approved, but it failed: {escape(error)}"
    if status is ApprovalStatus.REJECTED:
        return "❌ Rejected"
    if status is ApprovalStatus.EXPIRED:
        return "⌛ Expired"
    if status is ApprovalStatus.APPROVED:
        return "Approved (outcome not recorded yet)"
    return escape(f"Status: {status.value}")


def _resolved_text(approval: ApprovalRequest) -> str:
    text = f"{_describe(approval)}\n\n{_outcome_line(approval)}"
    if len(text) > MAX_MESSAGE_LENGTH:  # never cut through HTML tags: fall back to the outcome
        text = _outcome_line(approval)
    return text


def approval_draft(approval: ApprovalRequest) -> NotificationDraft:
    """Notification asking the owner to approve/reject, with buttons in payload."""
    return NotificationDraft(
        user_id=approval.user_id,
        notification_type=NotificationType.APPROVAL_REQUEST,
        title="Approval needed",
        message=_describe(approval),
        payload={
            "approval_id": str(approval.id),
            "reply_markup": approval_keyboard(approval.id),
        },
        dedupe_key=f"approval:{approval.id}",
    )


# --- callback handling ----------------------------------------------------------------------


async def _answer(deps: TelegramDeps, query: TgCallbackQuery, text: str) -> None:
    try:
        await deps.bot.answer_callback_query(query.id, text=text)
    except TelegramError as exc:
        logger.warning("telegram_callback_answer_failed", error_type=type(exc).__name__)


async def _edit(deps: TelegramDeps, query: TgCallbackQuery, text: str) -> None:
    if query.message is None:  # inline message: nothing to edit
        return
    try:
        await deps.bot.edit_message_text(
            query.message.chat.id, query.message.message_id, text, reply_markup=None
        )
    except TelegramError as exc:
        logger.warning("telegram_callback_edit_failed", error_type=type(exc).__name__)


async def handle_approval_callback(
    query: TgCallbackQuery, account: TelegramAccount, deps: TelegramDeps
) -> str:
    """Resolve the approval via ApprovalService, answer the callback, edit the message with
    the real outcome. Returns an outcome label like "callback:approval_executed"."""
    if not account.is_active or query.from_user.id != account.telegram_user_id:
        await _answer(deps, query, "Not authorized")
        return OUTCOME_UNAUTHORIZED

    parsed = parse_callback(query.data)
    if parsed is None:
        await _answer(deps, query, "Unknown button")
        return OUTCOME_INVALID

    # Captured as a plain value: a rollback below expires ``account`` (loaded in this session),
    # and touching an expired attribute would trigger a lazy load outside the async context.
    user_id = account.user_id
    service = ApprovalService(
        deps.session, user_id, deps.settings, deps.registry, deps.policy, deps.now
    )
    try:
        if parsed.action == "approve":
            approval = await service.approve(parsed.approval_id)
        else:
            approval = await service.reject(parsed.approval_id, REJECT_REASON)
    except NotFoundError:
        await deps.session.rollback()
        await _answer(deps, query, "Approval not found")
        return OUTCOME_NOT_FOUND
    except ApprovalConflictError as exc:
        await deps.session.rollback()
        details = exc.details if isinstance(exc.details, dict) else {}
        status = str(details.get("status") or "resolved")
        await _answer(deps, query, f"Already {status}")
        current = await deps.session.scalar(
            select(ApprovalRequest).where(
                ApprovalRequest.id == parsed.approval_id,
                ApprovalRequest.user_id == user_id,
            )
        )
        if current is not None:
            await _edit(deps, query, _resolved_text(current))
        return OUTCOME_CONFLICT

    # Report only what the stored row says after the service returned.
    if approval.status is ApprovalStatus.EXECUTED:
        outcome, answer = OUTCOME_EXECUTED, "Approved and done"
    elif approval.status is ApprovalStatus.REJECTED:
        outcome, answer = OUTCOME_REJECTED, "Rejected"
    else:
        outcome, answer = OUTCOME_FAILED, "Approved, but it failed"
    await _answer(deps, query, answer)
    await _edit(deps, query, _resolved_text(approval))
    return outcome


async def notify_pending_approvals(
    session: AsyncSession,
    settings: Settings,
    bot: BotApi,
    user_id: uuid.UUID,
    approval_ids: Sequence[uuid.UUID],
    *,
    require_configured: bool = True,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """Best effort: send an Approve/Reject message to the user's linked Telegram for each
    still-pending approval. Shared by Telegram turns and API turns; never raises.

    Skipped when the user has no active link (and, with ``require_configured``, when no bot
    token is set), so no failed rows pile up for owners who don't use Telegram. The whole
    loop is bounded by ``APPROVAL_NOTIFY_BUDGET_SECONDS``: a notification cut off by the
    budget stays QUEUED in the history and the approval stays visible via the API.
    """
    if not approval_ids or (require_configured and settings.telegram_bot_token is None):
        return
    try:
        async with asyncio.timeout(APPROVAL_NOTIFY_BUDGET_SECONDS):
            service = NotificationService(session, settings, bot, now)
            if not await service.is_linked(user_id):
                return
            rows = await session.scalars(
                select(ApprovalRequest).where(
                    ApprovalRequest.id.in_(list(approval_ids)),
                    ApprovalRequest.user_id == user_id,
                    ApprovalRequest.status == ApprovalStatus.PENDING,
                )
            )
            for approval in rows.all():
                await service.notify(approval_draft(approval))
    except Exception as exc:  # the turn already succeeded; don't fail the response
        logger.warning("approval_notify_failed", error_type=type(exc).__name__)
        await session.rollback()

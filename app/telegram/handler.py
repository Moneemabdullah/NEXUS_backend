"""Routes one validated update: commands, ordinary messages (through the existing
ConversationService) and callback queries.

Telegram is only another interface to the NEXUS agent: ordinary messages run the same
``ConversationService`` turn as the HTTP API, with ``channel=telegram``. Unlinked senders
never reach the LLM, the tools or the owner's data. Message text and link codes are never
logged.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.orchestrator import ToolCallStatus
from app.agent.policy import PermissionPolicy
from app.agent.tools.registry import ToolRegistry
from app.ai.errors import (
    LLMAuthenticationError,
    LLMError,
    LLMNotConfiguredError,
    LLMRateLimitError,
)
from app.ai.provider import LLMProvider
from app.conversations.repository import ConversationBusyError
from app.conversations.service import AgentTimeoutError, ConversationService
from app.core.config import Settings
from app.core.errors import NotFoundError
from app.core.logging import get_logger
from app.models import (
    Conversation,
    ConversationChannel,
    ConversationStatus,
    TelegramAccount,
    User,
)
from app.telegram import commands
from app.telegram.api import BotApi, InlineKeyboard
from app.telegram.errors import TelegramError
from app.telegram.linking import (
    LinkCodeError,
    TelegramAccountConflictError,
    TelegramLinkService,
)
from app.telegram.render import render_markdown, split_html
from app.telegram.schemas import TgCallbackQuery, TgMessage, TgUpdate

logger = get_logger(__name__)

# Ordinary messages longer than this are refused (the schema allows up to 8192).
MAX_INPUT_LENGTH = 4000

TOO_LONG_REPLY = "That message is too long. Please keep it under 4000 characters."
NON_TEXT_REPLY = "I can only read text messages for now."
EMPTY_REPLY = "I didn't get a reply for that. Please try again."
UNKNOWN_COMMAND = "Unknown command. Send /help to see what I can do."
USER_INACTIVE_REPLY = "This NEXUS account is disabled."
WELCOME_BACK = "👋 Welcome back! You're linked to NEXUS. Just write to me, or send /help."
NOT_AUTHORIZED = "Not authorized"
STALE_BUTTON = "This button is no longer valid"
UNLINKED_DONE = (
    "Telegram unlinked. NEXUS will no longer respond here. To link again, create a new code "
    "in the NEXUS admin panel."
)
UNLINK_CANCELLED = "Cancelled"

ERROR_REPLIES = {
    "conversation_busy": "Still working on your previous message… please wait a moment.",
    "agent_timeout": "That took too long, so I stopped. Please try again.",
    "rate_limited": "The AI service is busy right now. Please try again in a minute.",
    "ai_not_configured": "AI is not configured for NEXUS yet, so I can't answer messages.",
    "llm_error": "Something went wrong while answering. Please try again.",
}


@dataclass
class TelegramDeps:
    session: AsyncSession
    settings: Settings
    bot: BotApi
    provider: LLMProvider
    registry: ToolRegistry
    policy: PermissionPolicy
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))


def _link_service(deps: TelegramDeps) -> TelegramLinkService:
    return TelegramLinkService(deps.session, deps.settings, deps.now)


async def _send(
    deps: TelegramDeps, chat_id: int, text: str, *, reply_markup: dict[str, Any] | None = None
) -> None:
    """Send one message. Delivery failures are logged and swallowed: the update itself was
    handled, and retrying it would repeat side effects (e.g. a second agent turn)."""
    try:
        await deps.bot.send_message(chat_id, text, reply_markup=reply_markup)
    except TelegramError as exc:
        logger.warning("telegram_send_failed", error_type=type(exc).__name__)


async def _send_long(
    deps: TelegramDeps, chat_id: int, html: str, *, reply_markup: dict[str, Any] | None = None
) -> None:
    """Send a long HTML text in chunks; the buttons go under the last chunk."""
    chunks = split_html(html)
    for index, chunk in enumerate(chunks):
        last = index == len(chunks) - 1
        await _send(deps, chat_id, chunk, reply_markup=reply_markup if last else None)


async def _answer(deps: TelegramDeps, query: TgCallbackQuery, text: str | None = None) -> None:
    try:
        await deps.bot.answer_callback_query(query.id, text=text)
    except TelegramError as exc:
        logger.warning("telegram_answer_callback_failed", error_type=type(exc).__name__)


async def handle_update(update: TgUpdate, deps: TelegramDeps) -> str:
    """Handle one update and return a short outcome label for the update ledger, e.g.
    "message", "command:/tasks", "callback:approval", "ignored:unlinked",
    "ignored:not_private", "ignored:unsupported". Raises only on unexpected failures."""
    if update.message is not None:
        return await _handle_message(update.message, deps)
    if update.callback_query is not None:
        return await _handle_callback(update.callback_query, deps)
    return "ignored:unsupported"


# --- messages -------------------------------------------------------------------------------


async def _handle_message(message: TgMessage, deps: TelegramDeps) -> str:
    sender = message.from_user
    if sender is None:
        return "ignored:no_sender"
    if sender.is_bot:
        return "ignored:bot"
    if message.chat.type != "private" or message.chat.id != sender.id:
        return "ignored:not_private"
    chat_id = message.chat.id

    service = _link_service(deps)
    account = await service.active_account_for_telegram_user(sender.id)
    if account is None:
        return await _handle_unlinked(message, chat_id, deps)

    user = await deps.session.get(User, account.user_id, populate_existing=True)
    if user is None or not user.is_active:
        await _send(deps, chat_id, USER_INACTIVE_REPLY)
        return "ignored:user_inactive"

    account.last_interaction_at = deps.now()
    if account.telegram_chat_id != chat_id:
        account.telegram_chat_id = chat_id
    await deps.session.commit()

    if message.text is None:
        await _send(deps, chat_id, NON_TEXT_REPLY)
        return "ignored:unsupported"

    command = commands.parse_command(message.text)
    if command is None and (quick := commands.QUICK_BUTTONS.get(message.text.strip())):
        command = commands.Command(quick, "")
    if command is not None:
        return await _handle_command(command, account, user, chat_id, deps)

    if len(message.text) > MAX_INPUT_LENGTH:
        await _send(deps, chat_id, TOO_LONG_REPLY)
        return "message:too_long"
    if not message.text.strip():
        return "ignored:empty"
    error = await _agent_turn(message.text, account, user, chat_id, deps)
    return "message" if error is None else f"message:error:{error}"


async def _handle_unlinked(message: TgMessage, chat_id: int, deps: TelegramDeps) -> str:
    """Only linking is possible. No LLM, no tools, no owner data."""
    command = commands.parse_command(message.text) if message.text else None
    if command is not None and command.name == "/start" and command.args:
        assert message.from_user is not None
        code = command.args.split()[0]
        try:
            await _link_service(deps).redeem(code, telegram_user=message.from_user, chat_id=chat_id)
        except LinkCodeError:
            await _send(deps, chat_id, commands.INVALID_CODE_REPLY)
            return "command:/start:invalid_code"
        except TelegramAccountConflictError:
            await _send(deps, chat_id, commands.CONFLICT_REPLY)
            return "command:/start:conflict"
        await _send(deps, chat_id, commands.LINKED_REPLY, reply_markup=commands.quick_keyboard())
        return "command:/start:linked"
    if command is not None and command.name in ("/start", "/help", "/link"):
        await _send(deps, chat_id, commands.LINK_INSTRUCTIONS)
        return f"command:{command.name}:unlinked"
    await _send(deps, chat_id, commands.UNLINKED_REPLY)
    return "ignored:unlinked"


async def _handle_command(
    command: commands.Command,
    account: TelegramAccount,
    user: User,
    chat_id: int,
    deps: TelegramDeps,
) -> str:
    name = command.name
    outcome = f"command:{name}"
    if name == "/start":
        await _send(deps, chat_id, WELCOME_BACK, reply_markup=commands.quick_keyboard())
    elif name == "/help":
        await _send(deps, chat_id, commands.HELP_TEXT, reply_markup=commands.quick_keyboard())
    elif name == "/status":
        text = await commands.status_text(
            session=deps.session, settings=deps.settings, account=account, user=user
        )
        await _send(deps, chat_id, text)
    elif name in ("/tasks", "/today"):
        view = await _view(name, user.id, deps)
        if isinstance(view, str):
            await _send(deps, chat_id, view)
            return f"{outcome}:error"
        await _send_long(deps, chat_id, view[0], reply_markup=view[1])
    elif name == "/briefing":
        error = await _agent_turn(
            commands.BRIEFING_REQUEST,
            account,
            user,
            chat_id,
            deps,
            reply_markup=commands.followup_keyboard(),
        )
        return outcome if error is None else f"{outcome}:error:{error}"
    elif name == "/new":
        account.conversation_id = None
        await deps.session.commit()
        await _send(deps, chat_id, commands.NEW_CONVERSATION)
    elif name == "/link":
        await _send(deps, chat_id, commands.ALREADY_LINKED)
    elif name == "/unlink":
        await _send(deps, chat_id, commands.UNLINK_PROMPT, reply_markup=commands.unlink_keyboard())
    else:
        await _send(deps, chat_id, UNKNOWN_COMMAND)
        return "command:unknown"
    return outcome


async def _view(
    name: str, user_id: uuid.UUID, deps: TelegramDeps
) -> tuple[str, InlineKeyboard] | str:
    """Render /tasks or /today with its buttons. A str result is a safe error message."""
    if name == "/today":
        text = await commands.today_text(
            session=deps.session, settings=deps.settings, now=deps.now, user_id=user_id
        )
        return text, commands.today_keyboard()
    try:
        view = await commands.tasks_view(
            session=deps.session,
            settings=deps.settings,
            registry=deps.registry,
            policy=deps.policy,
            now=deps.now,
            user_id=user_id,
        )
    except commands.CommandUnavailableError as exc:
        await deps.session.commit()  # keep the audit record of a failed tool call
        return str(exc)
    await deps.session.commit()
    return view


# --- agent turns ----------------------------------------------------------------------------


def _error_code(exc: Exception) -> str:
    if isinstance(exc, ConversationBusyError):
        return "conversation_busy"
    if isinstance(exc, AgentTimeoutError):
        return "agent_timeout"
    if isinstance(exc, LLMRateLimitError):
        return "rate_limited"
    if isinstance(exc, LLMNotConfiguredError | LLMAuthenticationError):
        return "ai_not_configured"
    return "llm_error"


async def _usable_conversation_id(
    session: AsyncSession, user_id: uuid.UUID, conversation_id: uuid.UUID | None
) -> uuid.UUID | None:
    if conversation_id is None:
        return None
    status = await session.scalar(
        select(Conversation.status).where(
            Conversation.id == conversation_id, Conversation.user_id == user_id
        )
    )
    if status is None or status == ConversationStatus.ARCHIVED:
        return None
    return conversation_id


async def _set_account_conversation(
    session: AsyncSession, account_id: uuid.UUID, conversation_id: uuid.UUID
) -> None:
    # A statement, not attribute access: after a failed turn the session was rolled back and
    # loaded objects are expired.
    await session.execute(
        update(TelegramAccount)
        .where(TelegramAccount.id == account_id)
        .values(conversation_id=conversation_id)
    )
    await session.commit()


async def _agent_turn(
    content: str,
    account: TelegramAccount,
    user: User,
    chat_id: int,
    deps: TelegramDeps,
    *,
    reply_markup: InlineKeyboard | None = None,
) -> str | None:
    """One ConversationService turn in the account's conversation. Returns None on success
    or a short error code (the friendly message has been sent)."""
    session = deps.session
    account_id, user_id = account.id, user.id
    try:
        await deps.bot.send_chat_action(chat_id, "typing")
    except TelegramError:
        pass

    service = ConversationService(
        session=session,
        user=user,
        settings=deps.settings,
        provider=deps.provider,
        registry=deps.registry,
        policy=deps.policy,
        now=deps.now,
    )
    conversation_id = await _usable_conversation_id(session, user_id, account.conversation_id)
    try:
        try:
            outcome = await service.send_message(
                content, conversation_id=conversation_id, channel=ConversationChannel.TELEGRAM
            )
        except NotFoundError:
            if conversation_id is None:
                raise
            # Deleted between the check and the lock: continue in a fresh conversation.
            outcome = await service.send_message(
                content, conversation_id=None, channel=ConversationChannel.TELEGRAM
            )
    except (ConversationBusyError, AgentTimeoutError, LLMError) as exc:
        code = _error_code(exc)
        logger.warning("telegram_turn_failed", error_code=code)
        if isinstance(exc, ConversationBusyError):
            await session.rollback()
        failed_conversation = (exc.details or {}).get("conversation_id")
        if conversation_id is None and isinstance(failed_conversation, str):
            # The service kept the user's message in a new conversation; continue there.
            await _set_account_conversation(session, account_id, uuid.UUID(failed_conversation))
        await _send(deps, chat_id, ERROR_REPLIES[code])
        return code

    await _set_account_conversation(session, account_id, outcome.conversation.id)

    html = render_markdown(outcome.assistant_message.content or "")
    if html.strip():
        await _send_long(deps, chat_id, html, reply_markup=reply_markup)
    else:
        await _send(deps, chat_id, EMPTY_REPLY)

    pending = [
        record.approval_id
        for record in outcome.tool_calls
        if record.status == ToolCallStatus.APPROVAL_REQUIRED and record.approval_id is not None
    ]
    if pending:
        from app.telegram import approvals  # local: approvals imports this module

        # Never raises: the turn is saved and answered, and the approvals stay visible in
        # NEXUS. Failing the update here would make Telegram retry it.
        await approvals.notify_pending_approvals(
            session,
            deps.settings,
            deps.bot,
            user_id,
            pending,
            require_configured=False,  # we are answering through this bot right now
            now=deps.now,
        )
    return None


# --- callbacks ------------------------------------------------------------------------------


async def _handle_callback(query: TgCallbackQuery, deps: TelegramDeps) -> str:
    account = None
    if not query.from_user.is_bot:
        account = await _link_service(deps).active_account_for_telegram_user(query.from_user.id)
    user = (
        await deps.session.get(User, account.user_id, populate_existing=True)
        if account is not None
        else None
    )
    if (
        account is None
        or user is None
        or not user.is_active
        or query.message is None
        or query.message.chat.id != account.telegram_chat_id
    ):
        await _answer(deps, query, NOT_AUTHORIZED)
        return "ignored:callback_unauthorized"

    data = query.data or ""
    if data.startswith("apr:"):
        from app.telegram import approvals  # local: approvals imports this module

        try:
            return await approvals.handle_approval_callback(query, account, deps)
        except Exception:
            await _answer(deps, query)
            raise
    if data.startswith(commands.TASK_PREFIX):
        return await _task_callback(query, query.message, data, user.id, deps)
    if data in commands.VIEW_CALLBACKS or data in commands.NEW_CALLBACKS:
        return await _view_callback(query, query.message, data, user.id, deps)
    if data == commands.UNLINK_CONFIRM:
        await _answer(deps, query)
        chat_id = query.message.chat.id
        await _link_service(deps).unlink(account.user_id)
        await _edit(deps, query.message, "Unlinked.")
        await _send(deps, chat_id, UNLINKED_DONE, reply_markup=commands.remove_keyboard())
        return "callback:unlink"
    if data == commands.UNLINK_CANCEL:
        await _answer(deps, query)
        await _edit(deps, query.message, UNLINK_CANCELLED)
        return "callback:unlink_cancelled"
    await _answer(deps, query, STALE_BUTTON)
    return "ignored:callback_unknown"


async def _task_callback(
    query: TgCallbackQuery, message: TgMessage, data: str, user_id: uuid.UUID, deps: TelegramDeps
) -> str:
    parsed = commands.parse_task_callback(data)
    if parsed is None:
        await _answer(deps, query, STALE_BUTTON)
        return "ignored:callback_unknown"
    action, task_id = parsed
    result = await commands.run_task_action(
        action,
        task_id,
        session=deps.session,
        settings=deps.settings,
        registry=deps.registry,
        policy=deps.policy,
        now=deps.now,
        user_id=user_id,
    )
    await deps.session.commit()  # the change and its audit record
    await _answer(deps, query, result.message)
    outcome = f"callback:task:{'done' if action == commands.TASK_DONE else 'tomorrow'}"
    if not result.ok:
        return f"{outcome}:refused"
    view = await _view("/tasks", user_id, deps)
    if not isinstance(view, str):
        await _edit(deps, message, split_html(view[0])[0], reply_markup=view[1])
    return outcome


async def _view_callback(
    query: TgCallbackQuery, message: TgMessage, data: str, user_id: uuid.UUID, deps: TelegramDeps
) -> str:
    await _answer(deps, query)
    in_place = data in commands.VIEW_CALLBACKS
    name = commands.VIEW_CALLBACKS[data] if in_place else commands.NEW_CALLBACKS[data]
    view = await _view(name, user_id, deps)
    if isinstance(view, str):
        await _send(deps, message.chat.id, view)
        return f"callback:view:{name[1:]}:error"
    text, markup = view
    if in_place:
        await _edit(deps, message, split_html(text)[0], reply_markup=markup)
    else:
        await _send_long(deps, message.chat.id, text, reply_markup=markup)
    return f"callback:view:{name[1:]}"


async def _edit(
    deps: TelegramDeps,
    message: TgMessage,
    text: str,
    *,
    reply_markup: InlineKeyboard | None = None,
) -> None:
    try:
        await deps.bot.edit_message_text(
            message.chat.id, message.message_id, text, reply_markup=reply_markup
        )
    except TelegramError as exc:
        logger.warning("telegram_edit_failed", error_type=type(exc).__name__)

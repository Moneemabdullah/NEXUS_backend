"""One chat turn: store the user's message, run the agent, store the reply.

Transaction model: the whole turn (messages, tool changes, approvals, activity) commits
atomically. If the provider fails or the turn times out, everything is rolled back, then the
user's message and a failed ``chat_turn`` activity are saved in a fresh transaction and the
error is returned to the client.

Proactive messages (briefings, check-ins, reminders) are appended to the owner's
conversation by ``append_assistant_notice`` so a later reply to them has their context.
"""

import asyncio
import json
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.activity import ActivityLogger
from app.agent.context import UserContext, build_context_window
from app.agent.orchestrator import Orchestrator, OrchestratorLimits, ToolCallRecord, TurnResult
from app.agent.policy import PermissionPolicy
from app.agent.tools.base import ToolContext
from app.agent.tools.registry import ToolRegistry
from app.ai.errors import LLMError
from app.ai.provider import LLMProvider
from app.ai.types import LLMMessage
from app.conversations.repository import (
    ConversationBusyError,
    ConversationRepository,
    NewMessage,
)
from app.core.config import Settings
from app.core.errors import AppError, NotFoundError
from app.core.logging import get_logger
from app.models import (
    ActivityType,
    AgentActivityStatus,
    AutonomyLevel,
    Conversation,
    ConversationChannel,
    ConversationStatus,
    DocumentImport,
    Message,
    MessageRole,
    TelegramAccount,
    User,
    UserProfile,
)
from app.scheduling.memory import build_working_memory

logger = get_logger(__name__)

TITLE_LENGTH = 80
# Proactive notices are plain text and count against the history budget (PLAN6 F.3).
MAX_NOTICE_CHARS = 1200
MAX_CONTEXT_NOTE_CHARS = 2000
MAX_ATTACHMENTS = 5


class AgentTimeoutError(AppError):
    status_code = 504
    code = "agent_timeout"


@dataclass(frozen=True)
class TurnOutcome:
    conversation: Conversation
    user_message: Message
    assistant_message: Message
    result: TurnResult

    @property
    def tool_calls(self) -> list[ToolCallRecord]:
        return self.result.tool_calls


def _title_from(content: str) -> str:
    line = " ".join(content.split())
    return line if len(line) <= TITLE_LENGTH else line[: TITLE_LENGTH - 1].rstrip() + "…"


def _to_new_message(message: LLMMessage) -> NewMessage:
    if message.role == "tool":
        return NewMessage(
            role=MessageRole.TOOL,
            content=message.content or "",
            meta={"tool_call_id": message.tool_call_id, "tool_name": message.name},
        )
    meta = (
        {
            "tool_calls": [
                {"id": c.id, "name": c.name, "arguments": c.arguments} for c in message.tool_calls
            ]
        }
        if message.tool_calls
        else {}
    )
    return NewMessage(role=MessageRole.ASSISTANT, content=message.content or "", meta=meta)


def _json_safe(value: dict[str, Any]) -> dict[str, Any]:
    safe = json.loads(json.dumps(value, default=str))
    return safe if isinstance(safe, dict) else {}


class ConversationService:
    """``provider``, ``registry`` and ``policy`` are needed only by ``send_message``: a
    background job that only appends notices may leave them out."""

    def __init__(
        self,
        *,
        session: AsyncSession,
        user: User,
        settings: Settings,
        provider: LLMProvider | None = None,
        registry: ToolRegistry | None = None,
        policy: PermissionPolicy | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.session = session
        self.user = user
        self.user_id = user.id
        self.settings = settings
        self.provider = provider
        self.registry = registry
        self.policy = policy
        self.now = now
        self.repo = ConversationRepository(session, self.user_id)

    async def create_conversation(self, title: str | None) -> Conversation:
        conversation = await self.repo.create(title)
        await self.session.commit()
        return conversation

    async def send_message(
        self,
        content: str,
        *,
        conversation_id: uuid.UUID | None = None,
        title: str | None = None,
        channel: ConversationChannel = ConversationChannel.API,
        context_note: str | None = None,
        attachments: Sequence[dict[str, Any]] | None = None,
    ) -> TurnOutcome:
        """Run one turn. ``channel`` applies to a new conversation; an existing one keeps its
        own channel, which also selects the reply style in the system prompt.

        ``context_note`` is server-built context for this message (e.g. which NEXUS
        check-in it replies to); ``attachments`` are ``{"type": "document_import", "id":
        ...}`` dicts. Both are stored in the user message's meta and rendered as server notes
        after the user's text, now and when the history is replayed."""
        if self.provider is None or self.registry is None or self.policy is None:
            raise RuntimeError("send_message needs a provider, a registry and a policy")
        if conversation_id is None:
            conversation = await self.repo.create(title or _title_from(content), channel=channel)
        else:
            conversation = await self.repo.get(conversation_id, for_update=True)
            if conversation.title is None:
                conversation.title = _title_from(content)
        conv_id = conversation.id
        started = self.now()
        user_meta = await self._user_meta(context_note, attachments)
        try:
            return await self._run_turn(conversation, content, user_meta, started)
        except (LLMError, AgentTimeoutError) as exc:
            if not await self._safe_rollback():
                raise
            await self._record_failed_turn(
                conv_id,
                conversation_id is None,
                title or _title_from(content),
                channel,
                content,
                user_meta,
                started,
                exc,
            )
            raise

    async def append_assistant_notice(
        self,
        content: str,
        meta: dict[str, Any],
        *,
        conversation_id: uuid.UUID | None,
        channel: ConversationChannel = ConversationChannel.TELEGRAM,
    ) -> Message | None:
        """Append a proactive NEXUS message (briefing, check-in, reminder) as an assistant
        message, so a later reply has its context. Commits; returns None if another turn
        holds the conversation lock (the caller retries later).

        ``conversation_id`` is the conversation to continue (the Telegram account's); when
        it is None, missing or archived, a new one is created and, for Telegram, set as the
        account's conversation. ``meta`` is stored with ``proactive: true`` (expected keys:
        notification_id, kind, refs = [{n, kind, id}]). Call with no pending changes in the
        session: a busy lock rolls it back.
        """
        text = content.strip()
        if len(text) > MAX_NOTICE_CHARS:
            text = text[: MAX_NOTICE_CHARS - 1].rstrip() + "…"
        stored_meta = {**_json_safe(meta), "proactive": True}
        conversation: Conversation | None = None
        try:
            if conversation_id is not None:
                try:
                    conversation = await self.repo.get(conversation_id, for_update=True)
                except NotFoundError:
                    conversation = None
                if conversation is not None and conversation.status is ConversationStatus.ARCHIVED:
                    conversation = None
        except ConversationBusyError:
            logger.info("assistant_notice_busy")
            return None
        created = conversation is None
        if conversation is None:
            conversation = await self.repo.create(None, channel=channel)
        (message,) = await self.repo.append(
            conversation,
            [NewMessage(MessageRole.ASSISTANT, text, stored_meta)],
            at=self.now(),
        )
        if created and channel is ConversationChannel.TELEGRAM:
            await self.session.execute(
                update(TelegramAccount)
                .where(TelegramAccount.user_id == self.user_id)
                .values(conversation_id=conversation.id)
            )
        await self.session.commit()
        return message

    async def _safe_rollback(self) -> bool:
        """Roll back; if a cancelled DB call left the connection unusable, discard it."""
        try:
            await self.session.rollback()
        except Exception:
            logger.warning("turn_rollback_failed")
            await self.session.invalidate()
            return False
        return True

    async def _user_meta(
        self, context_note: str | None, attachments: Sequence[dict[str, Any]] | None
    ) -> dict[str, Any]:
        meta: dict[str, Any] = {}
        if context_note and context_note.strip():
            meta["context_note"] = context_note.strip()[:MAX_CONTEXT_NOTE_CHARS]
        stored = [
            snapshot
            for attachment in (attachments or [])[:MAX_ATTACHMENTS]
            if (snapshot := await self._attachment_snapshot(attachment)) is not None
        ]
        if stored:
            meta["attachments"] = stored
        return meta

    async def _attachment_snapshot(self, attachment: dict[str, Any]) -> dict[str, Any] | None:
        """The stored form of one attachment: the import's id plus a snapshot of its kind,
        status, revision and counts (never its file name or extracted text)."""
        if attachment.get("type") != "document_import":
            logger.warning("attachment_ignored", reason="unknown_type")
            return None
        try:
            import_id = uuid.UUID(str(attachment.get("id")))
        except ValueError:
            logger.warning("attachment_ignored", reason="invalid_id")
            return None
        row = await self.session.scalar(
            select(DocumentImport).where(
                DocumentImport.id == import_id, DocumentImport.user_id == self.user_id
            )
        )
        if row is None:
            return {"type": "document_import", "id": str(import_id), "missing": True}
        return {
            "type": "document_import",
            "id": str(row.id),
            "kind": row.kind_hint.value,
            "status": row.status.value,
            "revision": row.revision,
            "item_count": row.item_count,
            "ready_count": row.ready_count,
            "ambiguous_count": row.ambiguous_count,
            "duplicate_count": row.duplicate_count,
        }

    async def _working_memory(self, conversation_id: uuid.UUID, now: datetime) -> str | None:
        """The working-memory block (WS1 ``build_working_memory``), or None. Optional
        context: a failure is logged and only skips the block. Runs in a SAVEPOINT so a
        failed query leaves the turn's transaction usable."""
        try:
            async with self.session.begin_nested():
                block = await build_working_memory(
                    self.session, self.settings, self.user_id, conversation_id, now
                )
        except Exception as exc:
            logger.warning("working_memory_failed", error_type=type(exc).__name__)
            return None
        return block if isinstance(block, str) and block.strip() else None

    async def _run_turn(
        self,
        conversation: Conversation,
        content: str,
        user_meta: dict[str, Any],
        started: datetime,
    ) -> TurnOutcome:
        assert self.provider is not None and self.registry is not None
        assert self.policy is not None
        display_name = self.user.display_name
        profile = await self.session.scalar(
            select(UserProfile).where(UserProfile.user_id == self.user_id)
        )
        timezone = profile.timezone if profile else self.settings.default_timezone
        autonomy = profile.autonomy_level if profile else AutonomyLevel.ASK_BEFORE_ACTING

        history = await self.repo.recent_messages(
            conversation.id, self.settings.context_max_history_messages
        )
        messages, untrusted_context = build_context_window(
            user=UserContext(
                display_name, timezone, profile is not None, channel=conversation.channel.value
            ),
            history=history,
            user_message=content,
            now=started,
            max_history_messages=self.settings.context_max_history_messages,
            max_history_tokens=self.settings.context_max_history_tokens,
            user_meta=user_meta,
            working_memory=await self._working_memory(conversation.id, started),
        )
        (user_message,) = await self.repo.append(
            conversation, [NewMessage(MessageRole.USER, content, user_meta)], at=started
        )

        activity = ActivityLogger(self.session, self.user_id, conversation.id)
        ctx = ToolContext(
            session=self.session,
            user_id=self.user_id,
            settings=self.settings,
            timezone=timezone,
            now=self.now,
            conversation_id=conversation.id,
            user_message=content,
        )
        orchestrator = Orchestrator(
            self.provider,
            self.registry,
            self.policy,
            OrchestratorLimits(
                max_iterations=self.settings.agent_max_iterations,
                max_tool_calls=self.settings.agent_max_tool_calls_per_turn,
                default_tool_timeout=self.settings.agent_default_tool_timeout_seconds,
                tool_budget_tokens=self.settings.agent_tool_budget_tokens or None,
            ),
            approval_ttl=timedelta(minutes=self.settings.approval_ttl_minutes),
            now=self.now,
        )
        try:
            async with asyncio.timeout(self.settings.agent_turn_timeout_seconds):
                result = await orchestrator.run(
                    messages,
                    ctx=ctx,
                    autonomy=autonomy,
                    activity=activity,
                    untrusted_context=untrusted_context,
                )
        except TimeoutError:
            raise AgentTimeoutError("The assistant took too long to respond.") from None

        new = [_to_new_message(m) for m in result.new_messages]
        usage = {
            "prompt_tokens": result.usage.prompt_tokens,
            "completion_tokens": result.usage.completion_tokens,
            "total_tokens": result.usage.total_tokens,
            "model": result.model,
        }
        new[-1] = NewMessage(new[-1].role, new[-1].content, new[-1].meta, token_usage=usage)
        stored = await self.repo.append(conversation, new, at=self.now())

        completed = self.now()
        await activity.record(
            activity_type=ActivityType.CHAT_TURN,
            action="chat.turn",
            status=AgentActivityStatus.SUCCEEDED,
            summary=f"Chat turn {result.state.value}: {len(result.tool_calls)} tool call(s)",
            input={"user_message_id": str(user_message.id)},
            output={
                "state": result.state.value,
                "iterations": result.iterations,
                "tool_calls": [
                    {"name": t.name, "status": t.status.value} for t in result.tool_calls
                ],
                "usage": usage,
                "events": [{"type": e.type, **e.data} for e in result.events],
            },
            started_at=started,
            completed_at=completed,
        )
        await self.session.commit()
        await self.session.refresh(conversation)
        return TurnOutcome(conversation, user_message, stored[-1], result)

    async def _record_failed_turn(
        self,
        conversation_id: uuid.UUID,
        is_new: bool,
        title: str,
        channel: ConversationChannel,
        content: str,
        user_meta: dict[str, Any],
        started: datetime,
        exc: AppError,
    ) -> None:
        """Keep the user's message and an audit record even though the turn failed."""
        try:
            if is_new:
                conversation = Conversation(
                    id=conversation_id, user_id=self.user_id, title=title, channel=channel
                )
                self.session.add(conversation)
                await self.session.flush()
                await self.session.refresh(conversation)
            else:
                conversation = await self.repo.get(conversation_id, for_update=True)
            await self.repo.append(
                conversation, [NewMessage(MessageRole.USER, content, user_meta)], at=started
            )
            await ActivityLogger(self.session, self.user_id, conversation_id).record(
                activity_type=ActivityType.CHAT_TURN,
                action="chat.turn",
                status=AgentActivityStatus.FAILED,
                summary=f"Chat turn failed: {exc.code}",
                error=exc.message,
                output={"error_code": exc.code},
                started_at=started,
                completed_at=self.now(),
            )
            await self.session.commit()
        except Exception:  # never mask the original error
            logger.exception("failed_turn_record_error")
            await self.session.rollback()
        else:
            exc.details = {**(exc.details or {}), "conversation_id": str(conversation_id)}

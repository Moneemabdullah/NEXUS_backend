"""One chat turn: store the user's message, run the agent, store the reply.

Transaction model: the whole turn (messages, tool changes, approvals, activity) commits
atomically. If the provider fails or the turn times out, everything is rolled back, then the
user's message and a failed ``chat_turn`` activity are saved in a fresh transaction and the
error is returned to the client.
"""

import asyncio
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.activity import ActivityLogger
from app.agent.context import UserContext, build_context
from app.agent.orchestrator import Orchestrator, OrchestratorLimits, ToolCallRecord, TurnResult
from app.agent.policy import PermissionPolicy
from app.agent.tools.base import ToolContext
from app.agent.tools.registry import ToolRegistry
from app.ai.errors import LLMError
from app.ai.provider import LLMProvider
from app.ai.types import LLMMessage
from app.conversations.repository import ConversationRepository, NewMessage
from app.core.config import Settings
from app.core.errors import AppError
from app.core.logging import get_logger
from app.models import (
    ActivityType,
    AgentActivityStatus,
    AutonomyLevel,
    Conversation,
    ConversationChannel,
    Message,
    MessageRole,
    User,
    UserProfile,
)

logger = get_logger(__name__)

TITLE_LENGTH = 80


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


class ConversationService:
    def __init__(
        self,
        *,
        session: AsyncSession,
        user: User,
        settings: Settings,
        provider: LLMProvider,
        registry: ToolRegistry,
        policy: PermissionPolicy,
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
    ) -> TurnOutcome:
        """Run one turn. ``channel`` applies to a new conversation; an existing one keeps its
        own channel, which also selects the reply style in the system prompt."""
        if conversation_id is None:
            conversation = await self.repo.create(title or _title_from(content), channel=channel)
        else:
            conversation = await self.repo.get(conversation_id, for_update=True)
            if conversation.title is None:
                conversation.title = _title_from(content)
        conv_id = conversation.id
        started = self.now()
        try:
            return await self._run_turn(conversation, content, started)
        except (LLMError, AgentTimeoutError) as exc:
            if not await self._safe_rollback():
                raise
            await self._record_failed_turn(
                conv_id,
                conversation_id is None,
                title or _title_from(content),
                channel,
                content,
                started,
                exc,
            )
            raise

    async def _safe_rollback(self) -> bool:
        """Roll back; if a cancelled DB call left the connection unusable, discard it."""
        try:
            await self.session.rollback()
        except Exception:
            logger.warning("turn_rollback_failed")
            await self.session.invalidate()
            return False
        return True

    async def _run_turn(
        self, conversation: Conversation, content: str, started: datetime
    ) -> TurnOutcome:
        display_name = self.user.display_name
        profile = await self.session.scalar(
            select(UserProfile).where(UserProfile.user_id == self.user_id)
        )
        timezone = profile.timezone if profile else self.settings.default_timezone
        autonomy = profile.autonomy_level if profile else AutonomyLevel.ASK_BEFORE_ACTING

        history = await self.repo.recent_messages(
            conversation.id, self.settings.context_max_history_messages
        )
        messages = build_context(
            user=UserContext(
                display_name, timezone, profile is not None, channel=conversation.channel.value
            ),
            history=history,
            user_message=content,
            now=started,
            max_history_messages=self.settings.context_max_history_messages,
            max_history_tokens=self.settings.context_max_history_tokens,
        )
        (user_message,) = await self.repo.append(
            conversation, [NewMessage(MessageRole.USER, content, {})], at=started
        )

        activity = ActivityLogger(self.session, self.user_id, conversation.id)
        ctx = ToolContext(
            session=self.session,
            user_id=self.user_id,
            settings=self.settings,
            timezone=timezone,
            now=self.now,
            conversation_id=conversation.id,
        )
        orchestrator = Orchestrator(
            self.provider,
            self.registry,
            self.policy,
            OrchestratorLimits(
                max_iterations=self.settings.agent_max_iterations,
                max_tool_calls=self.settings.agent_max_tool_calls_per_turn,
                default_tool_timeout=self.settings.agent_default_tool_timeout_seconds,
            ),
            approval_ttl=timedelta(minutes=self.settings.approval_ttl_minutes),
            now=self.now,
        )
        try:
            async with asyncio.timeout(self.settings.agent_turn_timeout_seconds):
                result = await orchestrator.run(
                    messages, ctx=ctx, autonomy=autonomy, activity=activity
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
                conversation, [NewMessage(MessageRole.USER, content, {})], at=started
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

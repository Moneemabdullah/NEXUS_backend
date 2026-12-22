"""Database access for conversations and messages. Every query is scoped to one user."""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, NotFoundError
from app.models import (
    Conversation,
    ConversationChannel,
    ConversationStatus,
    Message,
    MessageRole,
)

VISIBLE_ROLES = (MessageRole.USER, MessageRole.ASSISTANT)
# How long a send waits for another in-flight turn on the same conversation before giving up.
LOCK_TIMEOUT = "5s"


class ConversationBusyError(AppError):
    status_code = 409
    code = "conversation_busy"


@dataclass(frozen=True)
class NewMessage:
    role: MessageRole
    content: str
    meta: dict[str, Any]
    token_usage: dict[str, Any] | None = None


class ConversationRepository:
    def __init__(self, session: AsyncSession, user_id: uuid.UUID) -> None:
        self.session = session
        self.user_id = user_id

    async def create(
        self, title: str | None, *, channel: ConversationChannel = ConversationChannel.API
    ) -> Conversation:
        conversation = Conversation(user_id=self.user_id, title=title, channel=channel)
        self.session.add(conversation)
        await self.session.flush()
        await self.session.refresh(conversation)
        return conversation

    async def get(self, conversation_id: uuid.UUID, *, for_update: bool = False) -> Conversation:
        query = select(Conversation).where(
            Conversation.id == conversation_id, Conversation.user_id == self.user_id
        )
        if for_update:
            # FOR NO KEY UPDATE: serialises turns on one conversation without blocking inserts
            # of rows that reference it (activity, approvals resolved meanwhile).
            query = query.with_for_update(key_share=True)
            if self.session.get_bind().dialect.name == "postgresql":
                await self.session.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
        try:
            conversation = await self.session.scalar(query)
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) == "55P03":  # lock_not_available
                await self.session.rollback()
                raise ConversationBusyError(
                    "This conversation is already answering another message. Try again shortly."
                ) from None
            raise
        if conversation is None:  # also for other users' conversations: no existence leak
            raise NotFoundError("Conversation not found.")
        return conversation

    async def list_conversations(
        self, *, status: ConversationStatus | None, limit: int, offset: int
    ) -> tuple[list[Conversation], int]:
        base = select(Conversation).where(Conversation.user_id == self.user_id)
        if status is not None:
            base = base.where(Conversation.status == status)
        total = await self.session.scalar(select(func.count()).select_from(base.subquery())) or 0
        rows = await self.session.scalars(
            base.order_by(
                Conversation.last_message_at.desc().nulls_last(),
                Conversation.created_at.desc(),
                Conversation.id,
            )
            .limit(limit)
            .offset(offset)
        )
        return list(rows.all()), total

    async def recent_messages(self, conversation_id: uuid.UUID, limit: int) -> list[Message]:
        """The latest ``limit`` messages in chronological order (for LLM context)."""
        if limit <= 0:
            return []
        rows = await self.session.scalars(
            select(Message)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.sequence.desc())
            .limit(limit)
        )
        return list(reversed(rows.all()))

    async def visible_messages(
        self, conversation_id: uuid.UUID, *, limit: int, offset: int
    ) -> tuple[list[Message], int]:
        """User and assistant messages with text, oldest first. Tool traffic stays internal."""
        base = select(Message).where(
            Message.conversation_id == conversation_id,
            Message.role.in_(VISIBLE_ROLES),
            Message.content != "",
        )
        total = await self.session.scalar(select(func.count()).select_from(base.subquery())) or 0
        rows = await self.session.scalars(
            base.order_by(Message.sequence.asc()).limit(limit).offset(offset)
        )
        return list(rows.all()), total

    async def append(
        self, conversation: Conversation, messages: Sequence[NewMessage], *, at: datetime
    ) -> list[Message]:
        """Append in order. Callers must hold the conversation row lock (get(for_update=True))."""
        created: list[Message] = []
        for new in messages:
            conversation.message_count += 1
            message = Message(
                conversation_id=conversation.id,
                sequence=conversation.message_count,
                role=new.role,
                content=new.content,
                meta=new.meta,
                token_usage=new.token_usage,
            )
            self.session.add(message)
            created.append(message)
        conversation.last_message_at = at
        await self.session.flush()
        for message in created:
            await self.session.refresh(message)
        return created

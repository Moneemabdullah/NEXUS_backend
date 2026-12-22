"""Conversation API contracts. Only user/assistant text is ever exposed; system prompts,
tool payloads and internal metadata are not."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.agent.orchestrator import ToolCallStatus, TurnState
from app.models import ConversationChannel, ConversationStatus

MAX_MESSAGE_CHARS = 8000


class _Content(BaseModel):
    @field_validator("content", check_fields=False)
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value


class MessageCreate(_Content):
    """A user message. There is no role field: clients can only send user messages."""

    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)


class ConversationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=200)
    # Optional first message: the conversation is created and the turn runs immediately.
    message: str | None = Field(default=None, min_length=1, max_length=MAX_MESSAGE_CHARS)

    @field_validator("message")
    @classmethod
    def _not_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("must not be blank")
        return value


class ConversationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str | None
    status: ConversationStatus
    channel: ConversationChannel
    created_at: datetime
    updated_at: datetime
    last_message_at: datetime | None


class MessageRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    conversation_id: uuid.UUID
    sequence: int
    role: Literal["user", "assistant"]
    content: str
    created_at: datetime


class ToolCallSummary(BaseModel):
    name: str
    status: ToolCallStatus
    approval_id: uuid.UUID | None = None


class TokenUsageRead(BaseModel):
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


class TurnRead(BaseModel):
    conversation: ConversationRead
    user_message: MessageRead
    assistant_message: MessageRead
    state: TurnState
    tool_calls: list[ToolCallSummary]
    pending_approval_ids: list[uuid.UUID]
    usage: TokenUsageRead
    model: str


class ConversationCreated(BaseModel):
    conversation: ConversationRead
    turn: TurnRead | None = None

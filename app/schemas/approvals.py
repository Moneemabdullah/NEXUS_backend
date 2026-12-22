"""Request/response schemas for approval requests."""

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.models import ApprovalStatus


class ApprovalRead(BaseModel):
    """A tool call held for the user's explicit decision."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    conversation_id: uuid.UUID | None
    action: str
    tool_name: str
    arguments: dict[str, Any]
    status: ApprovalStatus
    created_at: datetime
    expires_at: datetime
    resolved_at: datetime | None
    result: dict[str, Any] | None
    error_message: str | None
    # Server-computed summary of what approving will do (local times, before -> after,
    # conflicts, items to import). Titles inside it are user or external data.
    preview: dict[str, Any] | None = None


class ApprovalRejectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=500, description="Optional reason.")

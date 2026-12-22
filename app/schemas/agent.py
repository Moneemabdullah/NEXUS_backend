"""Response schemas for the agent tools catalogue and the activity log."""

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.agent.tools.base import Access, PermissionLevel
from app.models import ActivityType, AgentActivityStatus


class ToolRead(BaseModel):
    """A tool the assistant may request, as exposed to the admin panel."""

    name: str
    description: str
    permission: PermissionLevel
    access: Access
    requires_approval: bool = Field(
        description="True when every call needs an explicit user approval."
    )
    timeout_seconds: float = Field(description="Effective execution timeout in seconds.")
    parameters: dict[str, Any] = Field(description="JSON Schema of the tool's arguments.")


class ActivityRead(BaseModel):
    """One audit record of something the agent proposed or performed."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    conversation_id: uuid.UUID | None
    activity_type: ActivityType
    agent: str
    action: str
    tool_name: str | None
    status: AgentActivityStatus
    summary: str
    requires_approval: bool
    error_message: str | None
    started_at: datetime | None
    completed_at: datetime | None
    duration_ms: int | None
    created_at: datetime
    # Already sanitized (secrets redacted) when stored.
    input: dict[str, Any] | None
    output: dict[str, Any] | None

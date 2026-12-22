"""Writes AgentActivity audit records. All inputs are sanitized first."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ActivityType, AgentActivity, AgentActivityStatus
from app.utils.redaction import redact_text, sanitize

AGENT_NAME = "assistant"


class ActivityLogger:
    def __init__(
        self, session: AsyncSession, user_id: uuid.UUID, conversation_id: uuid.UUID | None = None
    ) -> None:
        self.session = session
        self.user_id = user_id
        self.conversation_id = conversation_id

    async def record(
        self,
        *,
        activity_type: ActivityType,
        action: str,
        status: AgentActivityStatus,
        summary: str,
        tool_name: str | None = None,
        input: dict[str, Any] | None = None,
        output: dict[str, Any] | None = None,
        error: str | None = None,
        started_at: datetime | None = None,
        completed_at: datetime | None = None,
        requires_approval: bool = False,
        task_id: uuid.UUID | None = None,
    ) -> AgentActivity:
        duration_ms = (
            int((completed_at - started_at).total_seconds() * 1000)
            if started_at is not None and completed_at is not None
            else None
        )
        activity = AgentActivity(
            user_id=self.user_id,
            conversation_id=self.conversation_id,
            agent=AGENT_NAME,
            activity_type=activity_type,
            action=action[:100],
            status=status,
            summary=redact_text(summary, max_length=1000),
            tool_name=tool_name,
            input=sanitize(input) if input is not None else None,
            output=sanitize(output) if output is not None else None,
            error_message=redact_text(error) if error else None,
            requires_approval=requires_approval,
            started_at=started_at,
            completed_at=completed_at,
            duration_ms=duration_ms,
            task_id=task_id,
        )
        self.session.add(activity)
        await self.session.flush()
        return activity

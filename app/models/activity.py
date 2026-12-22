from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, JSONType, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import ActivityType, AgentActivityStatus, enum_type

if TYPE_CHECKING:
    from app.models.task import Task
    from app.models.user import User


class AgentActivity(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Audit record of one action an agent proposed or performed."""

    __tablename__ = "agent_activities"
    __table_args__ = (
        Index("ix_agent_activities_user_id_created_at", "user_id", text("created_at DESC")),
        Index("ix_agent_activities_user_id_status", "user_id", "status"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="SET NULL"), index=True
    )
    activity_type: Mapped[ActivityType] = mapped_column(
        enum_type(ActivityType, "activity_type"),
        nullable=False,
        default=ActivityType.TOOL_EXECUTION,
        server_default=ActivityType.TOOL_EXECUTION.value,
    )
    tool_name: Mapped[str | None] = mapped_column(String(64))
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tasks.id", ondelete="SET NULL"), index=True
    )
    # Which agent acted, e.g. "assistant", "daily_planner". Free-form until agents exist.
    agent: Mapped[str] = mapped_column(String(64), nullable=False)
    # Machine-readable verb, e.g. "task.create".
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    status: Mapped[AgentActivityStatus] = mapped_column(
        enum_type(AgentActivityStatus, "agent_activity_status"),
        nullable=False,
        default=AgentActivityStatus.PENDING,
        server_default=AgentActivityStatus.PENDING.value,
    )
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    input: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    output: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    error_message: Mapped[str | None] = mapped_column(Text)
    requires_approval: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped[User] = relationship(back_populates="agent_activities")
    task: Mapped[Task | None] = relationship()

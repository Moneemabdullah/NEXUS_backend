from __future__ import annotations

import uuid
from datetime import time
from typing import TYPE_CHECKING, Any

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Index, String, Time, func, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, JSONType, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import AutonomyLevel, enum_type

if TYPE_CHECKING:
    from app.models.activity import AgentActivity
    from app.models.approval import ApprovalRequest
    from app.models.calendar import CalendarEvent
    from app.models.conversation import Conversation
    from app.models.integration import Integration
    from app.models.project import Project
    from app.models.schedule import Schedule
    from app.models.task import Task


class User(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "users"
    __table_args__ = (
        # Case-insensitive uniqueness: "A@x.com" and "a@x.com" are the same account.
        Index("uq_users_email_lower", func.lower(text("email")), unique=True),
    )

    email: Mapped[str] = mapped_column(String(320), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(120))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))

    profile: Mapped[UserProfile | None] = relationship(
        back_populates="user", uselist=False, cascade="all, delete-orphan", passive_deletes=True
    )
    projects: Mapped[list[Project]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
    tasks: Mapped[list[Task]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
    schedules: Mapped[list[Schedule]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
    calendar_events: Mapped[list[CalendarEvent]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
    integrations: Mapped[list[Integration]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
    agent_activities: Mapped[list[AgentActivity]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
    conversations: Mapped[list[Conversation]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
    approval_requests: Mapped[list[ApprovalRequest]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )


class UserProfile(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "user_profiles"
    __table_args__ = (CheckConstraint("workday_end > workday_start", name="workday_order"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    # IANA zone name, e.g. "Asia/Dhaka". Stored timestamps are UTC; this is for planning.
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, server_default="UTC")
    locale: Mapped[str] = mapped_column(String(16), nullable=False, server_default="en")
    workday_start: Mapped[time] = mapped_column(Time, nullable=False, server_default="09:00:00")
    workday_end: Mapped[time] = mapped_column(Time, nullable=False, server_default="18:00:00")
    autonomy_level: Mapped[AutonomyLevel] = mapped_column(
        enum_type(AutonomyLevel, "autonomy_level"),
        nullable=False,
        default=AutonomyLevel.ASK_BEFORE_ACTING,
        server_default=AutonomyLevel.ASK_BEFORE_ACTING.value,
    )
    preferences: Mapped[dict[str, Any]] = mapped_column(
        JSONType, nullable=False, default=dict, server_default=text("'{}'")
    )

    user: Mapped[User] = relationship(back_populates="profile")

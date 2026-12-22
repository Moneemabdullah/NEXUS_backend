from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, JSONType, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import ScheduleStatus, enum_type

if TYPE_CHECKING:
    from app.models.planning import PlanBlock
    from app.models.user import User


class Schedule(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """The plan for one local calendar day (the daily plan header, alias ``DailyPlan``).
    One per user per day; regenerating updates it. Its blocks live in ``plan_blocks``;
    ``blocks`` is a render snapshot ``[{start: "HH:MM", end: "HH:MM", title}]``."""

    __tablename__ = "schedules"
    __table_args__ = (
        UniqueConstraint("user_id", "plan_date"),
        CheckConstraint("revision >= 0", name="revision_non_negative"),
        CheckConstraint(
            "capacity_override_minutes IS NULL "
            "OR (capacity_override_minutes >= 0 AND capacity_override_minutes <= 1440)",
            name="capacity_override_range",
        ),
        Index("ix_schedules_user_id_needs_regeneration", "user_id", "needs_regeneration"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    plan_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[ScheduleStatus] = mapped_column(
        enum_type(ScheduleStatus, "schedule_status"),
        nullable=False,
        default=ScheduleStatus.DRAFT,
        server_default=ScheduleStatus.DRAFT.value,
    )
    summary: Mapped[str | None] = mapped_column(Text)
    # Ordered time blocks; shape is validated by a Pydantic schema when planning lands.
    blocks: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONType, nullable=False, default=list, server_default=text("'[]'")
    )
    # --- Phase 6: daily plan --------------------------------------------------------------
    # IANA zone the plan was generated in.
    timezone: Mapped[str | None] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    generated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # SHA-256 of the planning inputs: regeneration with unchanged inputs writes nothing.
    inputs_hash: Mapped[str | None] = mapped_column(String(64))
    needs_regeneration: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    dirty_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    capacity_minutes: Mapped[int | None] = mapped_column(Integer)
    planned_minutes: Mapped[int | None] = mapped_column(Integer)
    overload_minutes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    # From "I only have 2 hours today"; NULL = no override.
    capacity_override_minutes: Mapped[int | None] = mapped_column(Integer)
    # Warnings, unscheduled tasks and priority hints (codes and ids only).
    meta: Mapped[dict[str, Any]] = mapped_column(
        JSONType, nullable=False, default=dict, server_default=text("'{}'")
    )

    user: Mapped[User] = relationship(back_populates="schedules")
    plan_blocks: Mapped[list[PlanBlock]] = relationship(
        back_populates="plan",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="PlanBlock.position",
    )


# Phase 6 name for the same table: a Schedule row is the daily plan header.
DailyPlan = Schedule

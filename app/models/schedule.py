from __future__ import annotations

import uuid
from datetime import date
from typing import TYPE_CHECKING, Any

from sqlalchemy import Date, ForeignKey, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, JSONType, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import ScheduleStatus, enum_type

if TYPE_CHECKING:
    from app.models.user import User


class Schedule(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """The plan for one local calendar day. One per user per day; regenerating updates it."""

    __tablename__ = "schedules"
    __table_args__ = (UniqueConstraint("user_id", "plan_date"),)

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

    user: Mapped[User] = relationship(back_populates="schedules")

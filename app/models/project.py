from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import DataSource, ProjectStatus, enum_type

if TYPE_CHECKING:
    from app.models.task import Task
    from app.models.user import User


class Project(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "projects"
    __table_args__ = (
        UniqueConstraint("user_id", "source", "external_id"),
        Index("ix_projects_user_id_status", "user_id", "status"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[ProjectStatus] = mapped_column(
        enum_type(ProjectStatus, "project_status"),
        nullable=False,
        default=ProjectStatus.ACTIVE,
        server_default=ProjectStatus.ACTIVE.value,
    )
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source: Mapped[DataSource] = mapped_column(
        enum_type(DataSource, "project_source"),
        nullable=False,
        default=DataSource.MANUAL,
        server_default=DataSource.MANUAL.value,
    )
    external_id: Mapped[str | None] = mapped_column(String(255))

    user: Mapped[User] = relationship(back_populates="projects")
    # Deleting a project keeps its tasks (project_id is set to NULL by the database).
    tasks: Mapped[list[Task]] = relationship(back_populates="project", passive_deletes=True)

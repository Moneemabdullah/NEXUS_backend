from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import DateTime, ForeignKey, Index, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, JSONType, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import IntegrationProvider, IntegrationStatus, enum_type

if TYPE_CHECKING:
    from app.models.calendar import CalendarEvent
    from app.models.user import User


class Integration(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A user's connection to one external provider.

    Credentials are never stored in plain text: ``encrypted_credentials`` only ever holds
    Fernet ciphertext from ``app.integrations.crypto.CredentialCipher``.
    """

    __tablename__ = "integrations"
    __table_args__ = (
        UniqueConstraint("user_id", "provider"),
        Index("ix_integrations_user_id_status", "user_id", "status"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[IntegrationProvider] = mapped_column(
        enum_type(IntegrationProvider, "integration_provider"), nullable=False
    )
    status: Mapped[IntegrationStatus] = mapped_column(
        enum_type(IntegrationStatus, "integration_status"),
        nullable=False,
        default=IntegrationStatus.NOT_CONNECTED,
        server_default=IntegrationStatus.NOT_CONNECTED.value,
    )
    account_label: Mapped[str | None] = mapped_column(String(320))
    external_account_id: Mapped[str | None] = mapped_column(String(255))
    scopes: Mapped[list[str]] = mapped_column(
        JSONType, nullable=False, default=list, server_default=text("'[]'")
    )
    encrypted_credentials: Mapped[str | None] = mapped_column(Text)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    # Non-secret per-integration options, e.g. {"calendar_categories": {"<calendar id>": "work"}}.
    settings: Mapped[dict[str, Any]] = mapped_column(
        JSONType, nullable=False, default=dict, server_default=text("'{}'")
    )

    user: Mapped[User] = relationship(back_populates="integrations")
    calendar_events: Mapped[list[CalendarEvent]] = relationship(
        back_populates="integration", passive_deletes=True
    )

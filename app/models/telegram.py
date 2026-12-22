"""Telegram channel: the owner's linked Telegram account, link codes and received updates."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import TelegramUpdateStatus, enum_type


class TelegramAccount(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """The Telegram account linked to a NEXUS user (at most one per user).

    Identity is the numeric Telegram user id proven by redeeming a link code, never the
    username. ``telegram_user_id`` is unique, so one Telegram account can serve one user only.
    Unlinking keeps the row with ``is_active = false``; relinking updates it.
    """

    __tablename__ = "telegram_accounts"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, unique=True)
    telegram_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    username: Mapped[str | None] = mapped_column(String(64))
    first_name: Mapped[str | None] = mapped_column(String(128))
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    linked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    unlinked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_interaction_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The conversation Telegram messages continue; replaced when it is missing or archived.
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="SET NULL")
    )


class TelegramLinkCode(UUIDPrimaryKeyMixin, Base):
    """A single-use, short-lived code that links a Telegram account. Only its hash is stored."""

    __tablename__ = "telegram_link_codes"
    __table_args__ = (Index("ix_telegram_link_codes_user_id_created_at", "user_id", "created_at"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # SHA-256 hex of the code. Codes are high-entropy random strings, so a fast hash suffices.
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set when a newer code is issued or the account is unlinked; the code can no longer be used.
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    used_by_telegram_user_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class TelegramUpdate(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One received webhook update. The unique update id makes processing idempotent.

    Rows are also the rate-limit ledger: recent updates per ``telegram_user_id`` are counted.
    """

    __tablename__ = "telegram_updates"
    __table_args__ = (
        Index("ix_telegram_updates_telegram_user_id_created_at", "telegram_user_id", "created_at"),
    )

    telegram_update_id: Mapped[int] = mapped_column(BigInteger, nullable=False, unique=True)
    update_type: Mapped[str] = mapped_column(String(32), nullable=False)
    telegram_user_id: Mapped[int | None] = mapped_column(BigInteger)
    processing_status: Mapped[TelegramUpdateStatus] = mapped_column(
        enum_type(TelegramUpdateStatus, "telegram_update_status"),
        nullable=False,
        default=TelegramUpdateStatus.PROCESSING,
        server_default=TelegramUpdateStatus.PROCESSING.value,
    )
    # Short machine-readable result, e.g. "command:/tasks", "message", "ignored:unlinked".
    outcome: Mapped[str | None] = mapped_column(String(64))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_summary: Mapped[str | None] = mapped_column(Text)  # sanitized, never message text

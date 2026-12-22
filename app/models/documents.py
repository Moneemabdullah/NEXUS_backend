"""Phase 6: document imports (exam/class routines, assignment lists, work schedules).

Only normalized rows are stored. The uploaded bytes and the extracted text are never kept;
``content_sha256`` identifies a re-sent file. Every field that came out of a document is
untrusted data.
"""

from __future__ import annotations

import datetime as dt
import uuid
from datetime import datetime, time
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Time,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, JSONType, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import (
    DateOrder,
    DocumentImportStatus,
    DocumentKindHint,
    ImportItemStatus,
    ImportItemType,
    enum_type,
)

# How the content was read: the PDF text layer, the vision model, or both.
EXTRACTOR_VALUES = ("text", "vision", "text+vision")
DOCUMENT_IMPORT_TTL_DAYS = 7


class DocumentImport(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One document the user sent, its extraction state and counts. ``revision`` is bumped
    by every edit of its items, so an approval for an older preview can be refused."""

    __tablename__ = "document_imports"
    __table_args__ = (
        UniqueConstraint("user_id", "content_sha256"),
        CheckConstraint(
            "extractor IS NULL OR extractor IN ('text', 'vision', 'text+vision')",
            name="extractor_values",
        ),
        CheckConstraint("revision >= 0", name="revision_non_negative"),
        Index("ix_document_imports_user_id_created_at", "user_id", "created_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="SET NULL"), index=True
    )
    telegram_file_unique_id: Mapped[str | None] = mapped_column(String(128))
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    # Sniffed from the magic bytes, never the declared MIME type.
    mime_type: Mapped[str] = mapped_column(String(100), nullable=False)
    # Sanitized file name (display only).
    file_name: Mapped[str | None] = mapped_column(String(200))
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    page_count: Mapped[int | None] = mapped_column(Integer)
    kind_hint: Mapped[DocumentKindHint] = mapped_column(
        enum_type(DocumentKindHint, "document_kind_hint"),
        nullable=False,
        default=DocumentKindHint.OTHER,
        server_default=DocumentKindHint.OTHER.value,
    )
    date_order: Mapped[DateOrder] = mapped_column(
        enum_type(DateOrder, "date_order"),
        nullable=False,
        default=DateOrder.UNKNOWN,
        server_default=DateOrder.UNKNOWN.value,
    )
    status: Mapped[DocumentImportStatus] = mapped_column(
        enum_type(DocumentImportStatus, "document_import_status"),
        nullable=False,
        default=DocumentImportStatus.EXTRACTING,
        server_default=DocumentImportStatus.EXTRACTING.value,
    )
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    # One of EXTRACTOR_VALUES once extraction ran.
    extractor: Mapped[str | None] = mapped_column(String(16))
    model: Mapped[str | None] = mapped_column(String(100))
    error_code: Mapped[str | None] = mapped_column(String(64))
    item_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    ready_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    ambiguous_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    duplicate_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    imported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # created_at + DOCUMENT_IMPORT_TTL_DAYS; housekeeping marks older imports expired.
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    items: Mapped[list[DocumentImportItem]] = relationship(
        back_populates="document_import",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="DocumentImportItem.position",
    )


class DocumentImportItem(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One normalized row extracted from a document (an exam, a class slot, ...)."""

    __tablename__ = "document_import_items"
    __table_args__ = (
        UniqueConstraint("import_id", "position"),
        CheckConstraint("position >= 1", name="position_positive"),
        CheckConstraint("weekday IS NULL OR weekday BETWEEN 0 AND 6", name="weekday_range"),
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="confidence_range"),
    )

    import_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("document_imports.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # 1..n, the order in the document.
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    item_type: Mapped[ImportItemType] = mapped_column(
        enum_type(ImportItemType, "import_item_type"), nullable=False
    )
    title: Mapped[str | None] = mapped_column(String(200))
    # Normalized ^[A-Z]{2,5}[ -]?\d{3,4}[A-Z]?$, else NULL.
    course_code: Mapped[str | None] = mapped_column(String(32))
    course_name: Mapped[str | None] = mapped_column(String(200))
    date: Mapped[dt.date | None] = mapped_column(Date)
    # 0 = Monday (Python weekday()).
    weekday: Mapped[int | None] = mapped_column(SmallInteger)
    start_time: Mapped[time | None] = mapped_column(Time)
    end_time: Mapped[time | None] = mapped_column(Time)
    all_day: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    location: Mapped[str | None] = mapped_column(String(120))
    section: Mapped[str | None] = mapped_column(String(32))
    # The date exactly as printed (<= 40 chars), re-parsed deterministically.
    date_text: Mapped[str | None] = mapped_column(String(40))
    # Codes such as "date_order_ambiguous", "time_missing", "low_confidence".
    flags: Mapped[list[str]] = mapped_column(
        JSONType, nullable=False, default=list, server_default=text("'[]'")
    )
    # Alternative readings, e.g. both DMY and MDY dates.
    candidates: Mapped[list[Any]] = mapped_column(
        JSONType, nullable=False, default=list, server_default=text("'[]'")
    )
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    status: Mapped[ImportItemStatus] = mapped_column(
        enum_type(ImportItemStatus, "import_item_status"),
        nullable=False,
        default=ImportItemStatus.NEEDS_CLARIFICATION,
        server_default=ImportItemStatus.NEEDS_CLARIFICATION.value,
    )
    dedupe_key: Mapped[str | None] = mapped_column(String(64))
    # "<kind>:<uuid>" of the existing row this item duplicates or changes.
    match_ref: Mapped[str | None] = mapped_column(String(80))
    # "<kind>:<uuid>" of the row created or updated by the import.
    result_ref: Mapped[str | None] = mapped_column(String(80))

    document_import: Mapped[DocumentImport] = relationship(back_populates="items")

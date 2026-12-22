"""Response schemas for document imports. Text fields hold data extracted from a document
the user sent: clients must render them as untrusted text (escaped, never as markup)."""

import uuid
from datetime import date, datetime, time
from typing import Any

from pydantic import BaseModel, ConfigDict

from app.models import (
    DateOrder,
    DocumentImportStatus,
    DocumentKindHint,
    ImportItemStatus,
    ImportItemType,
)


class DocumentImportRead(BaseModel):
    """One import and its counts. The file's bytes and text are never stored."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    conversation_id: uuid.UUID | None
    mime_type: str
    file_name: str | None
    size_bytes: int
    page_count: int | None
    kind_hint: DocumentKindHint
    date_order: DateOrder
    status: DocumentImportStatus
    revision: int
    extractor: str | None
    model: str | None
    error_code: str | None
    item_count: int
    ready_count: int
    ambiguous_count: int
    duplicate_count: int
    imported_at: datetime | None
    expires_at: datetime
    created_at: datetime
    updated_at: datetime


class DocumentImportItemRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    position: int
    item_type: ImportItemType
    status: ImportItemStatus
    title: str | None
    course_code: str | None
    course_name: str | None
    date: date | None
    # 0 = Monday.
    weekday: int | None
    start_time: time | None
    end_time: time | None
    all_day: bool
    location: str | None
    section: str | None
    date_text: str | None
    flags: list[str]
    candidates: list[dict[str, Any]]
    confidence: float
    match_ref: str | None
    result_ref: str | None


class DocumentImportDetail(DocumentImportRead):
    items: list[DocumentImportItemRead]

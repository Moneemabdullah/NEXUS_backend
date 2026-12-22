"""Document imports (read-only): what was extracted from the documents the user sent to the
Telegram bot. Importing happens only through the approval-gated agent tool."""

import uuid
from collections.abc import Sequence
from typing import Annotated

from fastapi import APIRouter, Depends, Path

from app.api.v1.google_sync import NO_STORE, AppSettings, Clock, UserId
from app.database.session import DbSession
from app.documents.service import DocumentImportService, user_timezone
from app.models import DocumentImportItem
from app.schemas.documents import DocumentImportDetail, DocumentImportItemRead, DocumentImportRead
from app.schemas.pagination import Page, PageParams, page_params

router = APIRouter(prefix="/documents", tags=["documents"], dependencies=NO_STORE)


@router.get(
    "/imports",
    response_model=Page[DocumentImportRead],
    summary="List document imports, newest first",
)
async def list_imports(
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
    page: Annotated[PageParams, Depends(page_params)],
) -> Page[DocumentImportRead]:
    service = DocumentImportService(session, settings, user_id, now=now)
    rows, total = await service.list_imports(limit=page.limit, offset=page.offset)
    return Page[DocumentImportRead](
        items=[DocumentImportRead.model_validate(row) for row in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get(
    "/imports/{import_id}",
    response_model=DocumentImportDetail,
    summary="One document import with its extracted items (untrusted text)",
)
async def get_import(
    import_id: Annotated[uuid.UUID, Path()],
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
) -> DocumentImportDetail:
    timezone = await user_timezone(session, settings, user_id)
    service = DocumentImportService(session, settings, user_id, timezone=timezone, now=now)
    row = await service.get(import_id)
    items: Sequence[DocumentImportItem] = await service.items(row.id)
    base = DocumentImportRead.model_validate(row)
    return DocumentImportDetail(
        **base.model_dump(),
        items=[DocumentImportItemRead.model_validate(item) for item in items],
    )

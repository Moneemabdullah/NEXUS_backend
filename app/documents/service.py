"""The document import service: ingest (download → sniff → extract → validate → normalize →
dedupe → store), clarification edits, and the import of approved items into schedule items,
assignment tasks and class routines.

Rules:
- Raw bytes and extracted text never leave this module's local variables: only normalized
  rows are stored, and the activity log records counts and error codes only.
- The same file (same SHA-256 for the same user) reuses its import; a failed, expired or
  discarded one is extracted again in place.
- Extraction runs under ``DOCUMENT_EXTRACTION_BUDGET_SECONDS``; PDF parsing and image work
  run in worker threads.
- ``commit=True`` (webhook intake, API) commits; ``commit=False`` (agent tools, inside the
  turn's transaction) only flushes.
"""

import asyncio
import re
import time as time_module
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.activity import ActivityLogger
from app.ai.errors import (
    LLMError,
    LLMNotConfiguredError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from app.ai.extraction import (
    MAX_IMAGES_PER_REQUEST,
    ExtractionOutputError,
    StructuredExtractor,
    VisionNotSupportedError,
)
from app.ai.types import ContentPart, ImagePart, TextPart
from app.core.config import Settings
from app.core.errors import NotFoundError
from app.core.logging import get_logger
from app.documents import normalize as norm
from app.documents.download import FileDownloader, IncomingFile, download
from app.documents.errors import UNSUPPORTED_TYPE, DocumentError, rate_limited
from app.documents.images import prepare_image
from app.documents.pdf import PDF_TIMEOUT, read_pdf
from app.documents.prompts import IMAGES_NOTE, SYSTEM_PROMPT, wrap_text
from app.documents.schema import EXTRACTION_SCHEMA, MAX_ITEMS, ExtractionResult
from app.documents.sniff import IMAGE_TYPES, decode_text, sha256_hex, sniff
from app.domain.contracts import TargetRef, TaskCreate
from app.models import (
    ActivityType,
    AgentActivity,
    AgentActivityStatus,
    ClassRoutine,
    ClassSlot,
    ClassSlotType,
    DataSource,
    DateOrder,
    DocumentImport,
    DocumentImportItem,
    DocumentImportStatus,
    DocumentKindHint,
    ImportItemStatus,
    ImportItemType,
    ReminderKind,
    ReminderTargetType,
    RoutineStatus,
    ScheduleItem,
    ScheduleItemKind,
    ScheduleItemStatus,
    Task,
    TaskKind,
    UserProfile,
    Verification,
)
from app.models.documents import DOCUMENT_IMPORT_TTL_DAYS
from app.planning.dirty import mark_plans_dirty
from app.reminders import hooks as reminder_hooks
from app.scheduling.service import default_reminder_kind
from app.tasks.service import TaskService, TaskServiceError
from app.utils.time import ensure_aware

logger = get_logger(__name__)

# Text sent to the text model (the rest is cut; the user is told items may be missing).
MAX_TEXT_CHARS = 40_000
# Images sent to the vision model per document (in requests of at most three).
MAX_VISION_IMAGES = 12
EXTRACTION_MAX_TOKENS = 8192
# Assignments without a printed time are due at the end of their day.
DEFAULT_DUE_TIME = time(23, 59)
_FILE_NAME_UNSAFE = re.compile(r"[\x00-\x1f\x7f-\x9f/\\\u200b-\u200f\u202a-\u202e\u2066-\u2069]")

# Statuses whose import can be shown, edited and imported.
OPEN_STATUSES = frozenset(
    {
        DocumentImportStatus.READY,
        DocumentImportStatus.NEEDS_CLARIFICATION,
        DocumentImportStatus.PARTIALLY_IMPORTED,
        DocumentImportStatus.IMPORTED,
    }
)
# A re-sent file with one of these statuses is extracted again in place.
RETRY_STATUSES = frozenset(
    {
        DocumentImportStatus.FAILED,
        DocumentImportStatus.EXPIRED,
        DocumentImportStatus.DISCARDED,
        DocumentImportStatus.EXTRACTING,
    }
)
# Item statuses an import may write.
IMPORTABLE = frozenset({ImportItemStatus.READY, ImportItemStatus.CHANGED})
# Item statuses that are settled and never re-matched.
SETTLED = frozenset({ImportItemStatus.IMPORTED, ImportItemStatus.SKIPPED, ImportItemStatus.FAILED})

SCHEDULE_KIND: dict[ImportItemType, ScheduleItemKind] = {
    ImportItemType.EXAM: ScheduleItemKind.EXAM,
    ImportItemType.EVENT: ScheduleItemKind.EVENT,
    ImportItemType.WORK_SHIFT: ScheduleItemKind.WORK_SHIFT,
    ImportItemType.OTHER: ScheduleItemKind.OTHER,
}
KIND_HINTS = {hint.value: hint for hint in DocumentKindHint}

ExtractorFactory = Callable[[Settings], StructuredExtractor]
# Activity action logged once per extraction (counted by the hourly upload limit).
EXTRACT_ACTION = "document.extract"


def _default_extractor(settings: Settings) -> StructuredExtractor:
    from app.ai.groq_provider import GroqProvider

    return GroqProvider(settings)


def sanitize_file_name(name: str | None) -> str | None:
    """Display-only file name: no path, control or bidi characters, at most 200 chars."""
    if not name:
        return None
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = _FILE_NAME_UNSAFE.sub("", base).strip()
    return cleaned[:200] or None


def zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


async def user_timezone(session: AsyncSession, settings: Settings, user_id: uuid.UUID) -> str:
    """The user's profile timezone, else ``DEFAULT_TIMEZONE``."""
    value = await session.scalar(select(UserProfile.timezone).where(UserProfile.user_id == user_id))
    if value and value != "UTC":
        return value
    return settings.default_timezone


# --- results ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class IngestResult:
    import_id: uuid.UUID
    status: DocumentImportStatus
    reused: bool
    revision: int
    kind_hint: DocumentKindHint
    item_count: int
    ready_count: int
    ambiguous_count: int
    duplicate_count: int
    error_code: str | None = None

    @classmethod
    def of(cls, row: DocumentImport, *, reused: bool) -> "IngestResult":
        return cls(
            import_id=row.id,
            status=row.status,
            reused=reused,
            revision=row.revision,
            kind_hint=row.kind_hint,
            item_count=row.item_count,
            ready_count=row.ready_count,
            ambiguous_count=row.ambiguous_count,
            duplicate_count=row.duplicate_count,
            error_code=row.error_code,
        )

    def counts(self) -> dict[str, int]:
        return {
            "items": self.item_count,
            "ready": self.ready_count,
            "needs_clarification": self.ambiguous_count,
            "duplicates": self.duplicate_count,
        }


@dataclass(frozen=True)
class Extraction:
    result: ExtractionResult
    extractor: Literal["text", "vision", "text+vision"]
    model: str
    page_count: int | None
    truncated: bool = False


@dataclass
class ItemPlan:
    """Where an item lands: local times resolved in the import's timezone."""

    starts_at: datetime | None = None
    ends_at: datetime | None = None
    time_known: bool = True
    all_day: bool = False


@dataclass
class ImportOutcome:
    import_id: uuid.UUID
    status: DocumentImportStatus
    revision: int
    imported: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    failed: list[dict[str, Any]] = field(default_factory=list)
    routine_id: uuid.UUID | None = None
    # Rows created or updated, for an optional Google Calendar step.
    schedule_items: list[tuple[DocumentImportItem, ScheduleItem]] = field(default_factory=list)
    class_slots: list[tuple[DocumentImportItem, ClassSlot]] = field(default_factory=list)


# --- service ---------------------------------------------------------------------------------


class DocumentImportService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        user_id: uuid.UUID,
        *,
        timezone: str | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        extractor_factory: ExtractorFactory = _default_extractor,
    ) -> None:
        self.session = session
        self.settings = settings
        self.user_id = user_id
        self.timezone = timezone or settings.default_timezone
        self.now = now
        self.extractor_factory = extractor_factory

    @property
    def zone(self) -> ZoneInfo:
        return zone(self.timezone)

    def today(self) -> date:
        return self.now().astimezone(self.zone).date()

    # --- gate ---------------------------------------------------------------------------------

    async def check_upload_allowed(self) -> None:
        """``DocumentError("rate_limited")`` once DOCUMENT_MAX_UPLOADS_PER_HOUR extractions
        ran in the last hour. Every extraction, including the in-place re-extraction of a
        re-sent failed or expired file (which reuses its row), logs one ``document.extract``
        activity, so those are counted; new import rows are counted too."""
        since = self.now() - timedelta(hours=1)
        rows = await self.session.scalar(
            select(func.count())
            .select_from(DocumentImport)
            .where(
                DocumentImport.user_id == self.user_id,
                DocumentImport.created_at >= since,
            )
        )
        extractions = await self.session.scalar(
            select(func.count())
            .select_from(AgentActivity)
            .where(
                AgentActivity.user_id == self.user_id,
                AgentActivity.action == EXTRACT_ACTION,
                AgentActivity.started_at >= since,
            )
        )
        count = max(rows or 0, extractions or 0)
        if count >= self.settings.document_max_uploads_per_hour:
            raise rate_limited(self.settings.document_max_uploads_per_hour)

    # --- ingest -------------------------------------------------------------------------------

    async def ingest_telegram_file(
        self,
        bot: FileDownloader,
        file: IncomingFile,
        *,
        conversation_id: uuid.UUID | None = None,
    ) -> IngestResult:
        """The whole webhook pipeline for one Telegram document or photo. Commits. Raises
        ``DocumentError`` (after storing a failed import once the bytes were read)."""
        await self.check_upload_allowed()
        data = await download(bot, file, max_bytes=self.settings.document_max_bytes)
        return await self.ingest_bytes(
            data,
            file_name=file.file_name,
            telegram_file_unique_id=file.file_unique_id,
            conversation_id=conversation_id,
            commit=True,
        )

    async def ingest_text(
        self, text: str, *, conversation_id: uuid.UUID | None = None, commit: bool = False
    ) -> IngestResult:
        """Extract schedule items from text the user typed or pasted (untrusted data)."""
        return await self.ingest_bytes(
            text.encode("utf-8"),
            file_name=None,
            telegram_file_unique_id=None,
            conversation_id=conversation_id,
            commit=commit,
        )

    async def ingest_bytes(
        self,
        data: bytes,
        *,
        file_name: str | None,
        telegram_file_unique_id: str | None,
        conversation_id: uuid.UUID | None,
        commit: bool,
    ) -> IngestResult:
        if len(data) > self.settings.document_max_bytes:
            raise DocumentError("too_large", "That file is too large.")
        digest = sha256_hex(data)
        existing = await self._by_hash(digest)
        if existing is not None and existing.status not in RETRY_STATUSES:
            return IngestResult.of(existing, reused=True)
        meta = {
            "file_name": sanitize_file_name(file_name),
            "telegram_file_unique_id": (telegram_file_unique_id or "")[:128] or None,
            "conversation_id": conversation_id,
            "size_bytes": len(data),
        }
        try:
            mime = sniff(data)
        except DocumentError as exc:
            return await self._fail(
                existing, digest, "application/octet-stream", meta, exc, commit=commit
            )
        try:
            extraction = await self._extract(mime, data)
        except DocumentError as exc:
            return await self._fail(existing, digest, mime, meta, exc, commit=commit)
        del data
        return await self._store(existing, digest, mime, meta, extraction, commit=commit)

    async def _by_hash(self, digest: str) -> DocumentImport | None:
        return await self.session.scalar(
            select(DocumentImport).where(
                DocumentImport.user_id == self.user_id, DocumentImport.content_sha256 == digest
            )
        )

    # --- extraction ---------------------------------------------------------------------------

    async def _extract(self, mime: str, data: bytes) -> Extraction:
        budget = self.settings.document_extraction_budget_seconds
        extractor: StructuredExtractor | None = None
        try:
            async with asyncio.timeout(budget):
                text_parts, images, page_count, truncated = await self._prepare(mime, data)
                vision_model = (self.settings.groq_vision_model or "").strip()
                if images and not vision_model:
                    if not text_parts:
                        raise DocumentError(
                            "vision_unavailable",
                            "I can't read images or scanned pages right now (no vision model "
                            "is configured). Send a PDF with selectable text or type it out.",
                        )
                    images = []
                if not text_parts and not images:
                    raise DocumentError("empty_document", "I couldn't find any text in that file.")
                extractor = self.extractor_factory(self.settings)
                results: list[ExtractionResult] = []
                model = ""
                if text_parts:
                    text_model = self.settings.groq_extraction_model_name
                    results.append(await self._call(extractor, text_parts, text_model))
                    model = text_model
                for start in range(0, len(images), MAX_IMAGES_PER_REQUEST):
                    chunk = images[start : start + MAX_IMAGES_PER_REQUEST]
                    parts: list[ContentPart] = [TextPart(IMAGES_NOTE), *chunk]
                    results.append(await self._call(extractor, parts, vision_model))
                    model = vision_model if not model else model
        except TimeoutError:
            raise DocumentError(
                "extraction_timeout", "Reading that document took too long. Try a shorter one."
            ) from None
        finally:
            if extractor is not None:
                await extractor.aclose()
        label: Literal["text", "vision", "text+vision"] = (
            "text+vision" if text_parts and images else "vision" if images else "text"
        )
        return Extraction(
            result=_merge(results),
            extractor=label,
            model=model[:100],
            page_count=page_count,
            truncated=truncated,
        )

    async def _prepare(
        self, mime: str, data: bytes
    ) -> tuple[list[ContentPart], list[ImagePart], int | None, bool]:
        """Text parts, prepared images, page count and whether the text was cut."""
        if mime == "text/plain":
            text = decode_text(data)
            truncated = len(text) > MAX_TEXT_CHARS
            return [TextPart(wrap_text(text[:MAX_TEXT_CHARS]))], [], None, truncated
        if mime in IMAGE_TYPES:
            prepared = await asyncio.to_thread(prepare_image, data)
            return [], [ImagePart(prepared)], None, False
        if mime != "application/pdf":
            raise DocumentError(*UNSUPPORTED_TYPE)
        # asyncio.timeout can't stop the parsing thread: it checks this deadline itself.
        deadline = time_module.monotonic() + self.settings.document_extraction_budget_seconds
        content = await asyncio.to_thread(
            read_pdf, data, max_pages=self.settings.document_max_pdf_pages, deadline=deadline
        )
        texts = [f"[Page {page.number}]\n{page.text.strip()}" for page in content.pages]
        texts = [text for page, text in zip(content.pages, texts, strict=True) if not page.scanned]
        raw_images = [image for page in content.pages if page.scanned for image in page.images]
        images: list[ImagePart] = []
        for raw in raw_images[:MAX_VISION_IMAGES]:
            if time_module.monotonic() >= deadline:
                raise DocumentError(*PDF_TIMEOUT)
            try:
                images.append(ImagePart(await asyncio.to_thread(prepare_image, raw)))
            except DocumentError:
                continue
        joined = "\n\n".join(texts)
        truncated = len(joined) > MAX_TEXT_CHARS or len(raw_images) > MAX_VISION_IMAGES
        text_parts: list[ContentPart] = (
            [TextPart(wrap_text(joined[:MAX_TEXT_CHARS]))] if joined.strip() else []
        )
        return text_parts, images, content.page_count, truncated

    async def _call(
        self, extractor: StructuredExtractor, parts: Sequence[ContentPart], model: str
    ) -> ExtractionResult:
        """One extraction call, validated; one retry when the answer has the wrong shape."""
        for attempt in (1, 2):
            try:
                answer = await extractor.extract(
                    parts,
                    EXTRACTION_SCHEMA,
                    model,
                    system_prompt=SYSTEM_PROMPT,
                    max_tokens=EXTRACTION_MAX_TOKENS,
                )
                return ExtractionResult.model_validate(answer.data)
            except ValidationError:
                logger.warning("document_extraction_invalid", attempt=attempt)
                continue
            except ExtractionOutputError:
                break
            except VisionNotSupportedError:
                raise DocumentError(
                    "vision_unavailable", "I can't read images right now."
                ) from None
            except LLMNotConfiguredError:
                raise DocumentError(
                    "llm_unavailable", "Document reading is not configured on the server."
                ) from None
            except LLMRateLimitError:
                raise DocumentError(
                    "llm_rate_limited", "The AI service is busy. Send the document again soon."
                ) from None
            except LLMTimeoutError:
                raise DocumentError(
                    "extraction_timeout", "Reading that document took too long."
                ) from None
            except LLMError:
                raise DocumentError(
                    "extraction_failed", "I couldn't read that document right now."
                ) from None
        raise DocumentError(
            "extraction_invalid", "I couldn't make sense of that document's contents."
        )

    # --- storage ------------------------------------------------------------------------------

    def _new_row(self, digest: str, mime: str, meta: dict[str, Any]) -> DocumentImport:
        return DocumentImport(
            user_id=self.user_id,
            content_sha256=digest,
            mime_type=mime,
            expires_at=self.now() + timedelta(days=DOCUMENT_IMPORT_TTL_DAYS),
            **meta,
        )

    async def _reset(self, row: DocumentImport, mime: str, meta: dict[str, Any]) -> DocumentImport:
        """Reuse a failed/expired row for a fresh extraction of the same file (still counted
        by the hourly limit: ``check_upload_allowed`` counts extraction activities)."""
        for item in list(await self._items(row.id)):
            await self.session.delete(item)
        await self.session.flush()
        row.mime_type = mime
        for key, value in meta.items():
            if value is not None:
                setattr(row, key, value)
        row.error_code = None
        row.imported_at = None
        row.revision += 1
        row.expires_at = self.now() + timedelta(days=DOCUMENT_IMPORT_TTL_DAYS)
        return row

    async def _fail(
        self,
        existing: DocumentImport | None,
        digest: str,
        mime: str,
        meta: dict[str, Any],
        error: DocumentError,
        *,
        commit: bool,
    ) -> IngestResult:
        """Store the failure (so a re-send is rate-limited and retried in place), log it,
        then raise ``error``."""

        async def write() -> DocumentImport:
            row = (
                await self._reset(existing, mime, meta)
                if existing is not None
                else self._new_row(digest, mime, meta)
            )
            row.status = DocumentImportStatus.FAILED
            row.error_code = error.code[:64]
            row.item_count = row.ready_count = row.ambiguous_count = row.duplicate_count = 0
            if existing is None:
                self.session.add(row)
            await self.session.flush()
            await self._log(row, failed=True)
            return row

        try:
            await self._write(write, commit=commit)
        except IntegrityError:
            pass  # a concurrent delivery of the same file stored it first
        raise error

    async def _store(
        self,
        existing: DocumentImport | None,
        digest: str,
        mime: str,
        meta: dict[str, Any],
        extraction: Extraction,
        *,
        commit: bool,
    ) -> IngestResult:
        today = self.today()

        async def write() -> DocumentImport:
            row = (
                await self._reset(existing, mime, meta)
                if existing is not None
                else self._new_row(digest, mime, meta)
            )
            result = extraction.result
            normalized, order = norm.normalize_items(
                result.items, date_order=DateOrder.UNKNOWN, today=today
            )
            row.kind_hint = KIND_HINTS.get(result.document_kind, DocumentKindHint.OTHER)
            row.date_order = order
            row.page_count = extraction.page_count
            row.extractor = extraction.extractor
            row.model = extraction.model or None
            if existing is None:
                self.session.add(row)
            await self.session.flush()
            items = [_to_row(row, self.user_id, item) for item in normalized]
            self.session.add_all(items)
            await self._apply_matches(row, items)
            self._recount(row, items)
            if not items:
                row.status = DocumentImportStatus.FAILED
                row.error_code = "unreadable" if result.unreadable else "no_items"
            await self.session.flush()
            await self._log(row, failed=row.status == DocumentImportStatus.FAILED)
            return row

        try:
            row = await self._write(write, commit=commit)
        except IntegrityError:
            stored = await self._by_hash(digest)
            if stored is None:
                raise
            return IngestResult.of(stored, reused=True)
        return IngestResult.of(row, reused=False)

    async def _write(
        self, work: Callable[[], Awaitable[DocumentImport]], *, commit: bool
    ) -> DocumentImport:
        if commit:
            try:
                row = await work()
                await self.session.commit()
            except BaseException:
                await self.session.rollback()
                raise
            return row
        async with self.session.begin_nested():
            row = await work()
        return row

    async def _log(self, row: DocumentImport, *, failed: bool) -> None:
        """Activity with counts and the error code only: never names, titles or text."""
        counts = {
            "items": row.item_count,
            "ready": row.ready_count,
            "needs_clarification": row.ambiguous_count,
            "duplicates": row.duplicate_count,
        }
        summary = (
            f"Document import failed ({row.error_code})"
            if failed
            else (
                f"Document import: {row.item_count} items ({row.ready_count} ready, "
                f"{row.ambiguous_count} need clarification, {row.duplicate_count} duplicates)"
            )
        )
        await ActivityLogger(self.session, self.user_id, row.conversation_id).record(
            activity_type=ActivityType.DOCUMENT_IMPORT,
            action=EXTRACT_ACTION,
            status=AgentActivityStatus.FAILED if failed else AgentActivityStatus.SUCCEEDED,
            summary=summary,
            output={
                "import_id": str(row.id),
                "status": row.status.value,
                "error_code": row.error_code,
                "extractor": row.extractor,
                "page_count": row.page_count,
                **counts,
            },
            error=row.error_code if failed else None,
            started_at=self.now(),
            completed_at=self.now(),
        )

    # --- reads --------------------------------------------------------------------------------

    async def get(self, import_id: uuid.UUID, *, for_update: bool = False) -> DocumentImport:
        query = select(DocumentImport).where(
            DocumentImport.id == import_id, DocumentImport.user_id == self.user_id
        )
        if for_update:
            query = query.with_for_update()
        row = await self.session.scalar(query)
        if row is None:
            raise NotFoundError("Document import not found.")
        if row.status in OPEN_STATUSES and ensure_aware(row.expires_at) <= self.now():
            row.status = DocumentImportStatus.EXPIRED
            await self.session.flush()
        return row

    async def _items(self, import_id: uuid.UUID) -> Sequence[DocumentImportItem]:
        return (
            await self.session.scalars(
                select(DocumentImportItem)
                .where(
                    DocumentImportItem.import_id == import_id,
                    DocumentImportItem.user_id == self.user_id,
                )
                .order_by(DocumentImportItem.position)
            )
        ).all()

    async def items(self, import_id: uuid.UUID) -> Sequence[DocumentImportItem]:
        return await self._items(import_id)

    async def list_imports(
        self, *, limit: int, offset: int
    ) -> tuple[Sequence[DocumentImport], int]:
        where = DocumentImport.user_id == self.user_id
        total = await self.session.scalar(
            select(func.count()).select_from(DocumentImport).where(where)
        )
        rows = (
            await self.session.scalars(
                select(DocumentImport)
                .where(where)
                .order_by(DocumentImport.created_at.desc(), DocumentImport.id)
                .limit(limit)
                .offset(offset)
            )
        ).all()
        return rows, total or 0

    # --- matching -----------------------------------------------------------------------------

    def plan(self, item: DocumentImportItem) -> ItemPlan:
        """Start/end in UTC for a dated item (class slots have no plan)."""
        if item.date is None:
            return ItemPlan()
        tz = self.zone
        if item.item_type == ImportItemType.ASSIGNMENT:
            due = datetime.combine(item.date, item.start_time or DEFAULT_DUE_TIME, tz)
            return ItemPlan(starts_at=due.astimezone(UTC))
        if item.all_day or item.start_time is None:
            start = datetime.combine(item.date, time(0), tz).astimezone(UTC)
            return ItemPlan(starts_at=start, time_known=False, all_day=True)
        start = datetime.combine(item.date, item.start_time, tz)
        end: datetime | None = None
        if item.end_time is not None:
            end = datetime.combine(item.date, item.end_time, tz)
            if end <= start:
                overnight = item.item_type == ImportItemType.WORK_SHIFT
                end = end + timedelta(days=1) if overnight else None
        return ItemPlan(
            starts_at=start.astimezone(UTC), ends_at=end.astimezone(UTC) if end else None
        )

    async def _apply_matches(
        self, row: DocumentImport, items: Sequence[DocumentImportItem]
    ) -> None:
        """Mark items that already exist (``duplicate``) or exist with different details
        (``changed``), in this document or in the user's schedule, tasks or active routine."""
        keys = {item.dedupe_key for item in items if item.dedupe_key}
        schedule: dict[str, ScheduleItem] = {}
        tasks: dict[str, Task] = {}
        slots: dict[str, ClassSlot] = {}
        if keys:
            schedule = {
                s.dedupe_key: s
                for s in await self.session.scalars(
                    select(ScheduleItem).where(
                        ScheduleItem.user_id == self.user_id, ScheduleItem.dedupe_key.in_(keys)
                    )
                )
            }
            tasks = {
                t.external_id: t
                for t in await self.session.scalars(
                    # Linked by an import (created there, or told in chat and linked).
                    select(Task).where(Task.user_id == self.user_id, Task.external_id.in_(keys))
                )
                if t.external_id
            }
            slots = {
                s.dedupe_key: s
                for s in await self.session.scalars(
                    select(ClassSlot)
                    .join(ClassRoutine, ClassRoutine.id == ClassSlot.routine_id)
                    .where(
                        ClassSlot.user_id == self.user_id,
                        ClassRoutine.status == RoutineStatus.ACTIVE,
                        ClassSlot.dedupe_key.in_(keys),
                    )
                )
            }
        seen: dict[str, int] = {}
        for item in items:
            if item.status in SETTLED:
                continue
            base = norm.status_for(item.flags)
            item.status = base
            item.match_ref = None
            key = item.dedupe_key
            if key is None:
                continue
            if key in seen:
                item.match_ref = f"item:{seen[key]}"
                if base == ImportItemStatus.READY:
                    item.status = ImportItemStatus.DUPLICATE
                continue
            seen[key] = item.position
            same: bool | None = None
            if item.item_type == ImportItemType.CLASS_SLOT and key in slots:
                slot = slots[key]
                item.match_ref = f"class_slot:{slot.id}"
                same = slot.end_time == item.end_time and _same_text(slot.room, item.location)
            elif item.item_type == ImportItemType.ASSIGNMENT and key in tasks:
                task = tasks[key]
                item.match_ref = f"task:{task.id}"
                due = self.plan(item).starts_at
                same = task.due_at is not None and ensure_aware(task.due_at) == due
            elif item.item_type in SCHEDULE_KIND and key in schedule:
                existing = schedule[key]
                item.match_ref = f"schedule_item:{existing.id}"
                plan = self.plan(item)
                same = (
                    existing.status != ScheduleItemStatus.CANCELLED
                    and ensure_aware(existing.starts_at) == plan.starts_at
                    and _aware_or_none(existing.ends_at) == plan.ends_at
                    and _same_text(existing.location, item.location)
                )
            if same is not None and base == ImportItemStatus.READY:
                item.status = ImportItemStatus.DUPLICATE if same else ImportItemStatus.CHANGED

    def _recount(self, row: DocumentImport, items: Sequence[DocumentImportItem]) -> None:
        row.item_count = len(items)
        row.ready_count = sum(1 for i in items if i.status in IMPORTABLE)
        row.ambiguous_count = sum(
            1 for i in items if i.status == ImportItemStatus.NEEDS_CLARIFICATION
        )
        row.duplicate_count = sum(1 for i in items if i.status == ImportItemStatus.DUPLICATE)
        if row.status in (
            DocumentImportStatus.IMPORTED,
            DocumentImportStatus.PARTIALLY_IMPORTED,
        ):
            if row.ready_count or row.ambiguous_count:
                row.status = DocumentImportStatus.PARTIALLY_IMPORTED
            return
        row.status = (
            DocumentImportStatus.NEEDS_CLARIFICATION
            if row.ambiguous_count
            else DocumentImportStatus.READY
        )

    async def refresh(self, row: DocumentImport) -> Sequence[DocumentImportItem]:
        """Re-match every open item, recount and bump the revision (after any edit)."""
        items = await self._items(row.id)
        await self._apply_matches(row, items)
        self._recount(row, items)
        row.revision += 1
        await self.session.flush()
        return items

    # --- clarification edits ------------------------------------------------------------------

    async def open_import(self, import_id: uuid.UUID) -> DocumentImport:
        row = await self.get(import_id, for_update=True)
        if row.status not in OPEN_STATUSES:
            raise DocumentError(
                "import_closed", f"That import is {row.status.value} and can't be changed."
            )
        return row

    async def set_date_order(self, import_id: uuid.UUID, order: DateOrder) -> DocumentImport:
        """Re-read every still-ambiguous numeric date with ``order``."""
        row = await self.open_import(import_id)
        row.date_order = order
        today = self.today()
        for item in await self._items(row.id):
            if item.status in SETTLED or norm.DATE_ORDER_AMBIGUOUS not in item.flags:
                continue
            resolution = norm.resolve_date(item.date_text, item.weekday, order, today)
            item.date = resolution.date
            item.candidates = list(resolution.candidates)
            if resolution.date is not None:
                item.weekday = resolution.date.weekday()
            _refinalize(item, resolution.flags, today)
        await self.refresh(row)
        return row

    async def update_item(
        self,
        import_id: uuid.UUID,
        position: int,
        changes: dict[str, Any],
        *,
        skip: bool = False,
        confirm: bool = False,
    ) -> tuple[DocumentImport, DocumentImportItem]:
        """Apply the user's clarification to one item. ``changes`` keys: title, course_code,
        date, weekday, start_time, end_time, date_only, location, section."""
        row = await self.open_import(import_id)
        item = await self.session.scalar(
            select(DocumentImportItem).where(
                DocumentImportItem.import_id == row.id,
                DocumentImportItem.user_id == self.user_id,
                DocumentImportItem.position == position,
            )
        )
        if item is None:
            raise NotFoundError(f"Item {position} is not in that import.")
        if item.status in (ImportItemStatus.IMPORTED, ImportItemStatus.FAILED):
            raise DocumentError("item_settled", f"Item {position} was already {item.status}.")
        today = self.today()
        if skip:
            item.status = ImportItemStatus.SKIPPED
            await self.refresh(row)
            return row, item
        if item.status == ImportItemStatus.SKIPPED:
            item.status = ImportItemStatus.NEEDS_CLARIFICATION
        date_flags = {f for f in item.flags if f in norm.DATE_FLAGS}
        if "title" in changes:
            item.title = changes["title"]
        if "course_code" in changes:
            raw = changes["course_code"]
            code = norm.normalize_course_code(raw) if raw else None
            if raw and code is None:
                raise DocumentError("invalid_course_code", "That doesn't look like a course code.")
            item.course_code = code
        if "location" in changes:
            item.location = changes["location"]
        if "section" in changes:
            item.section = changes["section"]
        if changes.get("date") is not None:
            if item.item_type == ImportItemType.CLASS_SLOT:
                raise DocumentError("invalid_change", "A class slot has a weekday, not a date.")
            item.date = changes["date"]
            item.weekday = item.date.weekday() if item.date else None
            item.candidates = []
            date_flags = set()
        if changes.get("weekday") is not None:
            if item.item_type != ImportItemType.CLASS_SLOT:
                raise DocumentError("invalid_change", "Only class slots take a weekday.")
            item.weekday = changes["weekday"]
        if changes.get("date_only"):
            if item.item_type == ImportItemType.CLASS_SLOT:
                raise DocumentError("invalid_change", "A class slot needs its times.")
            item.all_day = True
            item.start_time = item.end_time = None
        if changes.get("start_time") is not None:
            item.start_time = changes["start_time"]
            item.all_day = False
        if changes.get("end_time") is not None:
            item.end_time = changes["end_time"]
        if confirm:
            item.flags = [f for f in item.flags if f != norm.LOW_CONFIDENCE_FLAG]
            date_flags.discard(norm.WEEKDAY_MISMATCH)
        _refinalize(item, date_flags, today)
        await self.refresh(row)
        return row, item

    # --- import -------------------------------------------------------------------------------

    async def check_importable(
        self, import_id: uuid.UUID, revision: int, positions: Sequence[int] | None
    ) -> tuple[DocumentImport, list[DocumentImportItem], list[DocumentImportItem]]:
        """(import, items to import, items refused). Raises unless ``revision`` is current."""
        row = await self.get(import_id)
        if row.status not in OPEN_STATUSES:
            raise DocumentError(
                "import_closed", f"That import is {row.status.value} and can't be imported."
            )
        if row.revision != revision:
            raise DocumentError(
                "revision_mismatch",
                "The import changed since it was shown. Show it again and confirm the "
                "current version.",
            )
        items = list(await self._items(row.id))
        if positions:
            wanted = set(positions)
            unknown = wanted - {item.position for item in items}
            if unknown:
                raise DocumentError(
                    "unknown_positions",
                    "Not in this import: " + ", ".join(str(p) for p in sorted(unknown)),
                )
            chosen = [item for item in items if item.position in wanted]
        else:
            chosen = items
        importable = [item for item in chosen if item.status in IMPORTABLE]
        refused = [item for item in chosen if item.status not in IMPORTABLE]
        return row, importable, refused

    async def import_items(
        self,
        import_id: uuid.UUID,
        *,
        revision: int,
        positions: Sequence[int] | None = None,
        term_start: date | None = None,
        term_end: date | None = None,
    ) -> ImportOutcome:
        """Upsert the ready/changed items (never ``needs_clarification``) by dedupe key into
        schedule items, assignment tasks and a new active class routine (which supersedes the
        previous one). Flushes only."""
        row = await self.get(import_id, for_update=True)
        row, importable, refused = await self.check_importable(import_id, revision, positions)
        outcome = ImportOutcome(import_id=row.id, status=row.status, revision=row.revision)
        for item in refused:
            outcome.skipped.append(
                {"position": item.position, "status": item.status.value, "flags": item.flags}
            )
        routine: ClassRoutine | None = None
        tasks = TaskService(
            self.session, self.settings, self.user_id, now=self.now, timezone=self.timezone
        )
        # Local dates whose daily plans this import changes (marked dirty once at the end).
        affected: set[date] = set()
        for item in importable:
            follow_up: _ReminderFollowUp | None = None
            try:
                async with self.session.begin_nested():
                    if item.item_type == ImportItemType.CLASS_SLOT:
                        if routine is None:
                            routine = await self._routine(row, term_start, term_end)
                        slot, slot_changed = await self._upsert_slot(routine, item)
                        await self.session.flush()
                        item.result_ref = f"class_slot:{slot.id}"
                        outcome.class_slots.append((item, slot))
                        # A weekly slot touches every coming week.
                        affected.add(self.today())
                        if slot_changed:
                            follow_up = _ReminderFollowUp(
                                TargetRef(ReminderTargetType.CLASS_SLOT, slot.id), changed=True
                            )
                    elif item.item_type == ImportItemType.ASSIGNMENT:
                        task = await self._upsert_task(tasks, item)
                        await self.session.flush()
                        item.result_ref = f"task:{task.id}"
                    else:
                        schedule_item, follow_up = await self._upsert_schedule_item(
                            row, item, affected
                        )
                        await self.session.flush()
                        item.result_ref = f"schedule_item:{schedule_item.id}"
                        outcome.schedule_items.append((item, schedule_item))
                    item.status = ImportItemStatus.IMPORTED
                    await self.session.flush()
            except (IntegrityError, ValueError, TaskServiceError) as exc:
                logger.warning("document_item_import_failed", error_type=type(exc).__name__)
                item.status = ImportItemStatus.FAILED
                outcome.failed.append({"position": item.position, "error": "conflict"})
                continue
            if follow_up is not None:
                await self._reminders_after(follow_up)
            outcome.imported.append(
                {"position": item.position, "type": item.item_type.value, "ref": item.result_ref}
            )
        if affected:
            await mark_plans_dirty(
                self.session, self.user_id, from_day=min(affected), now=self.now()
            )
        items = await self._items(row.id)
        self._recount(row, items)
        remaining = row.ready_count + row.ambiguous_count
        if outcome.imported:
            row.imported_at = self.now()
            row.status = (
                DocumentImportStatus.PARTIALLY_IMPORTED
                if remaining
                else DocumentImportStatus.IMPORTED
            )
        row.revision += 1
        await self.session.flush()
        await ActivityLogger(self.session, self.user_id, row.conversation_id).record(
            activity_type=ActivityType.DOCUMENT_IMPORT,
            action="document.import",
            status=AgentActivityStatus.SUCCEEDED,
            summary=(
                f"Imported {len(outcome.imported)} document items "
                f"({len(outcome.skipped)} skipped, {len(outcome.failed)} failed)"
            ),
            output={
                "import_id": str(row.id),
                "imported": len(outcome.imported),
                "skipped": len(outcome.skipped),
                "failed": len(outcome.failed),
            },
            started_at=self.now(),
            completed_at=self.now(),
        )
        outcome.status = row.status
        outcome.revision = row.revision
        outcome.routine_id = routine.id if routine is not None else None
        return outcome

    async def _routine(
        self, row: DocumentImport, term_start: date | None, term_end: date | None
    ) -> ClassRoutine:
        """This import's active routine (created once); older active routines are
        superseded."""
        routine = await self.session.scalar(
            select(ClassRoutine).where(
                ClassRoutine.user_id == self.user_id,
                ClassRoutine.source_import_id == row.id,
                ClassRoutine.status == RoutineStatus.ACTIVE,
            )
        )
        if routine is None:
            for previous in await self.session.scalars(
                select(ClassRoutine).where(
                    ClassRoutine.user_id == self.user_id,
                    ClassRoutine.status == RoutineStatus.ACTIVE,
                )
            ):
                previous.status = RoutineStatus.SUPERSEDED
            routine = ClassRoutine(
                user_id=self.user_id,
                name=(row.file_name or "Imported class routine")[:200],
                timezone=self.timezone,
                status=RoutineStatus.ACTIVE,
                source_import_id=row.id,
            )
            self.session.add(routine)
        if term_start is not None:
            routine.term_start = term_start
        if term_end is not None:
            routine.term_end = term_end
        await self.session.flush()
        return routine

    async def _upsert_slot(
        self, routine: ClassRoutine, item: DocumentImportItem
    ) -> tuple[ClassSlot, bool]:
        """(slot, whether an existing slot's times changed)."""
        if item.weekday is None or item.start_time is None or item.end_time is None:
            raise ValueError("incomplete class slot")
        assert item.dedupe_key is not None
        slot = await self.session.scalar(
            select(ClassSlot).where(
                ClassSlot.routine_id == routine.id, ClassSlot.dedupe_key == item.dedupe_key
            )
        )
        if slot is None:
            slot = ClassSlot(
                routine_id=routine.id,
                user_id=self.user_id,
                dedupe_key=item.dedupe_key,
                weekday=item.weekday,
                start_time=item.start_time,
                end_time=item.end_time,
            )
            self.session.add(slot)
            changed = False
        else:
            changed = (slot.weekday, slot.start_time, slot.end_time) != (
                item.weekday,
                item.start_time,
                item.end_time,
            )
        slot.weekday = item.weekday
        slot.start_time = item.start_time
        slot.end_time = item.end_time
        slot.course_code = item.course_code
        slot.course_name = item.course_name or item.title
        slot.section = item.section
        slot.room = item.location
        slot.slot_type = _slot_type(item.title, item.course_name)
        return slot, changed

    async def _upsert_task(self, tasks: TaskService, item: DocumentImportItem) -> Task:
        """Create or update the assignment task through ``TaskService`` (its dedupe, default
        assignment reminders, reminder re-timing and dirty plans). A task already linked to
        this key (``external_id``) is updated; otherwise ``TaskService.create`` returns the
        same assignment told in chat (same title, kind and due date) instead of a second
        task, and that task is linked to the key so a later import finds it."""
        assert item.dedupe_key is not None
        due = self.plan(item).starts_at
        if due is None:
            raise ValueError("undated assignment")
        title = _title(item)
        task = await self.session.scalar(
            select(Task).where(Task.user_id == self.user_id, Task.external_id == item.dedupe_key)
        )
        if task is not None:
            patch: dict[str, Any] = {"title": title}
            if not _classroom_linked(task):
                patch["due_at"] = due
            return await tasks.update(task.id, **patch)
        result = await tasks.create(
            TaskCreate(
                title=title, kind=TaskKind.ASSIGNMENT, due_at=due, source=DataSource.DOCUMENT
            )
        )
        task = result.task
        if result.created:
            task.external_id = item.dedupe_key
            return task
        # The same assignment already exists (told in chat): link it, never duplicate it.
        if task.external_id is None:
            task.external_id = item.dedupe_key
        if (
            item.start_time is not None
            and not _classroom_linked(task)
            and (task.due_at is None or ensure_aware(task.due_at) != due)
        ):
            # The document prints the exact due time; the date already matches.
            task = await tasks.update(task.id, due_at=due)
        return task

    async def _upsert_schedule_item(
        self, row: DocumentImport, item: DocumentImportItem, affected: set[date]
    ) -> tuple[ScheduleItem, "_ReminderFollowUp | None"]:
        """Create or update the schedule item with the shared dedupe key (the key
        ``ScheduleItemService`` gives the same item saved in chat). The import was approved,
        so a fixed commitment may change here. Returns the reminder follow-up: re-time the
        reminders of a changed item, and default reminders for a confirmed item of a kind
        that has them (``default_reminder_kind``). Adds the old and new local dates to
        ``affected``."""
        assert item.dedupe_key is not None
        plan = self.plan(item)
        if plan.starts_at is None:
            raise ValueError("undated item")
        existing = await self.session.scalar(
            select(ScheduleItem).where(
                ScheduleItem.user_id == self.user_id, ScheduleItem.dedupe_key == item.dedupe_key
            )
        )
        before: tuple[Any, ...] | None = None
        if existing is None:
            existing = ScheduleItem(
                user_id=self.user_id,
                dedupe_key=item.dedupe_key,
                kind=SCHEDULE_KIND[item.item_type],
                title=_title(item),
                starts_at=plan.starts_at,
                timezone=self.timezone,
            )
            self.session.add(existing)
        else:
            before = (
                ensure_aware(existing.starts_at),
                _aware_or_none(existing.ends_at),
                existing.status,
            )
            affected.add(self._local_date(existing.starts_at))
        existing.kind = SCHEDULE_KIND[item.item_type]
        existing.title = _title(item)
        existing.course_code = item.course_code
        existing.course_name = item.course_name
        existing.starts_at = plan.starts_at
        existing.ends_at = plan.ends_at
        existing.all_day = plan.all_day
        existing.time_known = plan.time_known
        existing.timezone = self.timezone
        existing.location = item.location
        existing.status = ScheduleItemStatus.CONFIRMED
        existing.source = DataSource.DOCUMENT
        existing.verification = Verification.USER_CONFIRMED
        existing.confidence = item.confidence
        existing.source_import_id = row.id
        affected.add(self._local_date(plan.starts_at))
        changed = before is not None and before != (
            plan.starts_at,
            plan.ends_at,
            ScheduleItemStatus.CONFIRMED,
        )
        kind = default_reminder_kind(existing)
        if not changed and kind is None:
            return existing, None
        await self.session.flush()
        return existing, _ReminderFollowUp(
            TargetRef(ReminderTargetType.SCHEDULE_ITEM, existing.id), changed=changed, kind=kind
        )

    def _local_date(self, value: datetime) -> date:
        return ensure_aware(value).astimezone(self.zone).date()

    async def _reminders_after(self, follow_up: "_ReminderFollowUp") -> None:
        """Re-time the reminders of a changed target and create its default reminders
        (idempotent: existing defaults are kept). Best effort: a reminder failure is logged
        and never undoes the import (savepoint)."""
        from app.reminders.service import ReminderService

        try:
            async with self.session.begin_nested():
                if follow_up.changed:
                    await reminder_hooks.on_target_changed(
                        self.session,
                        self.settings,
                        self.user_id,
                        follow_up.target,
                        now=self.now(),
                    )
                if follow_up.kind is not None:
                    await ReminderService(
                        self.session, self.settings, self.user_id, now=self.now
                    ).apply_defaults(follow_up.target, follow_up.kind)
        except Exception as exc:  # reminders are best effort; the imported item stands
            logger.warning("document_item_reminders_failed", error_type=type(exc).__name__)


@dataclass(frozen=True, slots=True)
class _ReminderFollowUp:
    """Reminder work after an item was imported (outside the item's savepoint)."""

    target: TargetRef
    changed: bool
    kind: ReminderKind | None = None


# --- helpers ---------------------------------------------------------------------------------


def _merge(results: Sequence[ExtractionResult]) -> ExtractionResult:
    kinds = [r.document_kind for r in results if r.document_kind != "other"]
    items = [item for r in results for item in r.items][:MAX_ITEMS]
    return ExtractionResult(
        document_kind=kinds[0] if kinds else "other",
        unreadable=bool(results) and all(r.unreadable for r in results) and not items,
        items=items,
    )


def _to_row(
    row: DocumentImport, user_id: uuid.UUID, item: norm.NormalizedItem
) -> DocumentImportItem:
    return DocumentImportItem(
        import_id=row.id,
        user_id=user_id,
        position=item.position,
        item_type=item.item_type,
        title=item.title,
        course_code=item.course_code,
        course_name=item.course_name,
        date=item.date,
        weekday=item.weekday,
        start_time=item.start_time,
        end_time=item.end_time,
        all_day=item.all_day,
        location=item.location,
        section=item.section,
        date_text=item.date_text,
        flags=list(item.flags),
        candidates=list(item.candidates),
        confidence=item.confidence,
        status=item.status,
        dedupe_key=item.dedupe_key,
    )


def _refinalize(
    item: DocumentImportItem, date_flags: set[str] | frozenset[str], today: date
) -> None:
    """Recompute flags, status and dedupe key of a stored item after a change."""
    normalized = norm.NormalizedItem(
        position=item.position,
        item_type=item.item_type,
        title=item.title,
        course_code=item.course_code,
        course_name=item.course_name,
        date=item.date,
        weekday=item.weekday,
        start_time=item.start_time,
        end_time=item.end_time,
        all_day=item.all_day,
        location=item.location,
        section=item.section,
        date_text=item.date_text,
        confidence=item.confidence,
        flags=list(item.flags),
        candidates=list(item.candidates),
    )
    norm.finalize(normalized, date_flags, today)
    item.flags = normalized.flags
    item.status = normalized.status
    item.dedupe_key = normalized.dedupe_key


def _title(item: DocumentImportItem) -> str:
    base = item.title or item.course_name or item.course_code or "Imported item"
    if item.course_code and item.course_code.replace(" ", "") not in base.replace(" ", "").upper():
        base = f"{item.course_code} {base}"
    return base[:300]


def _slot_type(*texts: str | None) -> ClassSlotType:
    joined = " ".join(t for t in texts if t).casefold()
    if "lab" in joined.split() or "laboratory" in joined:
        return ClassSlotType.LAB
    if "tutorial" in joined:
        return ClassSlotType.TUTORIAL
    return ClassSlotType.LECTURE


def _classroom_linked(task: Task) -> bool:
    """A Classroom-linked task's due date comes from Classroom (TaskService refuses it)."""
    return task.external_record_id is not None or task.source == DataSource.GOOGLE_CLASSROOM


def _same_text(a: str | None, b: str | None) -> bool:
    return (a or "").strip().casefold() == (b or "").strip().casefold()


def _aware_or_none(value: datetime | None) -> datetime | None:
    return ensure_aware(value) if value is not None else None

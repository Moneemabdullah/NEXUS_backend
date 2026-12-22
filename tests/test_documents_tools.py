"""Phase 6 document import tools and API: get/update/date-order/extract-from-message, the
approval-gated import (preview from the DB, revision check, upserts into schedule items,
assignment tasks and class routines, duplicates/changes), Google gating, the registry
entries and the read-only REST endpoints."""

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.database.session as session_module
from app.agent.tools import documents as doc_tools
from app.agent.tools.base import ToolContext, ToolError, persisted_output
from app.agent.tools.builtin import build_default_registry
from app.ai.types import ContentPart, OutputSchema, StructuredResult
from app.api.v1.google_sync import get_clock
from app.core.config import Settings
from app.documents.service import DocumentImportService, IngestResult
from app.domain.contracts import TaskCreate
from app.integrations.google import calendar_write as calendar_write_module
from app.integrations.google.calendar import CALENDAR_API
from app.integrations.google.calendar_write import PRIMARY_CALENDAR_KEY
from app.integrations.google.credentials import GoogleCredentials, GoogleCredentialStore
from app.integrations.google.scopes import ALL_SERVICES, scopes_for
from app.models import (
    CalendarEvent,
    ClassRoutine,
    ClassSlot,
    DataSource,
    DocumentImport,
    DocumentImportItem,
    DocumentImportStatus,
    ImportItemStatus,
    Reminder,
    ReminderKind,
    RoutineStatus,
    Schedule,
    ScheduleItem,
    ScheduleItemKind,
    ScheduleItemStatus,
    Task,
    TaskKind,
    User,
)
from app.scheduling.service import ScheduleItemService, ScheduleItemSpec
from app.tasks.service import TaskService
from tests.conftest import make_settings
from tests.fakes import ALICE, BOB, api_client, build_api, fixed_now, make_user, sqlite_engine
from tests.fixtures.documents import extraction, item
from tests.google_fakes import (
    ACCESS_TOKEN,
    REFRESH_TOKEN,
    FakeHttp,
    connect_google,
    google_settings,
    use_google,
)

Factory = async_sessionmaker[AsyncSession]
TZ = "Asia/Dhaka"
DOC_TITLE = "Quantum Basket Weaving"
GOOGLE_PRIMARY = "owner@example.com"
GOOGLE_EVENTS = f"{CALENDAR_API}/calendars/{GOOGLE_PRIMARY}/events"


class FakeExtractor:
    """``StructuredExtractor`` returning scripted answers; records the calls."""

    def __init__(self, *answers: dict[str, Any]) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[list[ContentPart], str]] = []
        self.closed = False

    async def extract(
        self,
        parts: Any,
        schema: OutputSchema,
        model: str,
        *,
        system_prompt: str,
        max_tokens: int = 8192,
    ) -> StructuredResult:
        self.calls.append((list(parts), model))
        return StructuredResult(data=self.answers.pop(0), model="fake-model")

    async def aclose(self) -> None:
        self.closed = True


def settings(**overrides: Any) -> Settings:
    return make_settings(**overrides)


def ctx_for(
    session: AsyncSession,
    user: User,
    *,
    user_message: str | None = None,
    cfg: Settings | None = None,
) -> ToolContext:
    return ToolContext(
        session=session,
        user_id=user.id,
        settings=cfg or settings(),
        timezone=TZ,
        now=fixed_now,
        user_message=user_message,
    )


async def seed(
    session: AsyncSession,
    user: User,
    *items: dict[str, Any],
    text: str | None = None,
    kind: str = "exam_routine",
) -> IngestResult:
    fake = FakeExtractor(extraction(*items, kind=kind))
    service = DocumentImportService(
        session,
        settings(),
        user.id,
        timezone=TZ,
        now=fixed_now,
        extractor_factory=lambda _s: fake,
    )
    return await service.ingest_text(text or f"doc {uuid.uuid4()}", commit=True)


async def items_of(session: AsyncSession, import_id: uuid.UUID) -> list[DocumentImportItem]:
    return list(
        (
            await session.scalars(
                select(DocumentImportItem)
                .where(DocumentImportItem.import_id == import_id)
                .order_by(DocumentImportItem.position)
            )
        ).all()
    )


AMBIGUOUS = item(date_text="05/03/2027", weekday=None, course_code="MAT 201", title="Algebra")
NO_TIME = item(start_time=None, end_time=None, course_code="PHY 102", title="Physics")


# --- get_document_import ---------------------------------------------------------------------


async def test_get_document_import_content_and_safe_stub(session_factory: Factory) -> None:
    async with session_factory() as s:
        user = await make_user(s)
        seeded = await seed(s, user, item(title=DOC_TITLE), NO_TIME)
        result = await doc_tools.get_document_import(
            ctx_for(s, user), doc_tools.GetDocumentImportArgs(import_id=seeded.import_id)
        )
    assert result["import_id"] == str(seeded.import_id)
    assert result["status"] == "needs_clarification"
    assert result["counts"] == {"items": 2, "ready": 1, "needs_clarification": 1, "duplicates": 0}
    first, second = result["items"]
    assert first["title"] == DOC_TITLE
    assert first["date"] == "2027-01-12"
    assert first["when"] == "Tue 2027-01-12 10:00-13:00"
    assert first["status"] == "ready"
    assert "time_missing" in second["flags"]
    assert "Untrusted" in result["note"]

    tool = build_default_registry().get("get_document_import")
    assert tool is not None and tool.persist_output is False
    stub = persisted_output(tool, "succeeded", result)
    assert stub is not None
    dumped = json.dumps(stub)
    assert DOC_TITLE not in dumped
    assert "Room 301" not in dumped
    assert stub["import_id"] == str(seeded.import_id)
    assert stub["revision"] == result["revision"]
    assert stub["counts"] == result["counts"]
    assert stub["import_status"] == result["status"]
    assert stub["items"] == [
        {"position": 1, "status": "ready", "flags": []},
        {"position": 2, "status": "needs_clarification", "flags": ["time_missing"]},
    ]


async def test_get_document_import_isolated_per_user(session_factory: Factory) -> None:
    async with session_factory() as s:
        alice = await make_user(s)
        bob = await make_user(s)
        seeded = await seed(s, alice, item())
        with pytest.raises(ToolError, match="not found"):
            await doc_tools.get_document_import(
                ctx_for(s, bob), doc_tools.GetDocumentImportArgs(import_id=seeded.import_id)
            )


# --- update_import_item / set_import_date_order ----------------------------------------------


async def test_update_item_start_time_resolves_time_missing(session_factory: Factory) -> None:
    async with session_factory() as s:
        user = await make_user(s)
        seeded = await seed(s, user, NO_TIME)
        result = await doc_tools.update_import_item(
            ctx_for(s, user),
            doc_tools.UpdateImportItemArgs(
                import_id=seeded.import_id, position=1, start_time=time(9, 30)
            ),
        )
        await s.commit()
    assert result["item"]["status"] == "ready"
    assert result["item"]["flags"] == []
    assert result["item"]["start_time"] == "09:30"
    assert result["revision"] == seeded.revision + 1
    assert result["status"] == "ready"
    stub = import_stub("update_import_item", result)
    assert stub["item"] == {"position": 1, "status": "ready", "flags": []}
    assert "Physics" not in json.dumps(stub)


def import_stub(name: str, result: dict[str, Any]) -> dict[str, Any]:
    tool = build_default_registry().get(name)
    assert tool is not None
    stub = persisted_output(tool, "succeeded", result)
    assert stub is not None
    return stub


async def test_update_item_date_only(session_factory: Factory) -> None:
    async with session_factory() as s:
        user = await make_user(s)
        seeded = await seed(s, user, NO_TIME)
        result = await doc_tools.update_import_item(
            ctx_for(s, user),
            doc_tools.UpdateImportItemArgs(import_id=seeded.import_id, position=1, date_only=True),
        )
    assert result["item"]["status"] == "ready"
    assert result["item"]["all_day"] is True
    assert result["item"]["when"].endswith("all day")


async def test_update_item_date_fixes_ambiguous_order(session_factory: Factory) -> None:
    async with session_factory() as s:
        user = await make_user(s)
        seeded = await seed(s, user, AMBIGUOUS)
        [row] = await items_of(s, seeded.import_id)
        assert "date_order_ambiguous" in row.flags
        assert {c["date"] for c in row.candidates} == {"2027-03-05", "2027-05-03"}
        result = await doc_tools.update_import_item(
            ctx_for(s, user),
            doc_tools.UpdateImportItemArgs(
                import_id=seeded.import_id, position=1, date=date(2027, 3, 5)
            ),
        )
    assert result["item"]["date"] == "2027-03-05"
    assert result["item"]["flags"] == []
    assert result["item"]["candidates"] == []
    assert result["item"]["status"] == "ready"


async def test_update_item_skip_and_confirm(session_factory: Factory) -> None:
    async with session_factory() as s:
        user = await make_user(s)
        seeded = await seed(s, user, item(confidence=0.3), NO_TIME)
        ctx = ctx_for(s, user)
        confirmed = await doc_tools.update_import_item(
            ctx,
            doc_tools.UpdateImportItemArgs(import_id=seeded.import_id, position=1, confirm=True),
        )
        assert confirmed["item"]["flags"] == []
        assert confirmed["item"]["status"] == "ready"
        skipped = await doc_tools.update_import_item(
            ctx, doc_tools.UpdateImportItemArgs(import_id=seeded.import_id, position=2, skip=True)
        )
    assert skipped["item"]["status"] == "skipped"
    assert skipped["revision"] == seeded.revision + 2
    assert skipped["status"] == "ready"
    assert skipped["counts"]["needs_clarification"] == 0


async def test_low_confidence_blocks_until_confirmed(session_factory: Factory) -> None:
    async with session_factory() as s:
        user = await make_user(s)
        seeded = await seed(s, user, item(confidence=0.3))
        [row] = await items_of(s, seeded.import_id)
    assert row.flags == ["low_confidence"]
    assert row.status == ImportItemStatus.NEEDS_CLARIFICATION


async def test_update_item_other_user_and_bad_args(session_factory: Factory) -> None:
    async with session_factory() as s:
        alice = await make_user(s)
        bob = await make_user(s)
        seeded = await seed(s, alice, NO_TIME)
        with pytest.raises(ToolError):
            await doc_tools.update_import_item(
                ctx_for(s, bob),
                doc_tools.UpdateImportItemArgs(
                    import_id=seeded.import_id, position=1, start_time=time(9)
                ),
            )
        with pytest.raises(ToolError):
            await doc_tools.update_import_item(
                ctx_for(s, alice),
                doc_tools.UpdateImportItemArgs(import_id=seeded.import_id, position=9, skip=True),
            )
    with pytest.raises(ValidationError):
        doc_tools.UpdateImportItemArgs(
            import_id=uuid.uuid4(), position=1, date_only=True, start_time=time(9)
        )
    with pytest.raises(ValidationError):
        doc_tools.UpdateImportItemArgs.model_validate(
            {"import_id": str(uuid.uuid4()), "position": 1, "status": "ready"}
        )


async def test_set_import_date_order(session_factory: Factory) -> None:
    async with session_factory() as s:
        user = await make_user(s)
        seeded = await seed(s, user, AMBIGUOUS, item(date_text="06/04/2027", weekday=None))
        assert seeded.status == DocumentImportStatus.NEEDS_CLARIFICATION
        result = await doc_tools.set_import_date_order(
            ctx_for(s, user),
            doc_tools.SetImportDateOrderArgs(import_id=seeded.import_id, order="mdy"),
        )
    assert result["date_order"] == "mdy"
    assert [i["date"] for i in result["items"]] == ["2027-05-03", "2027-06-04"]
    assert all(i["status"] == "ready" for i in result["items"])
    assert result["status"] == "ready"
    assert result["revision"] == seeded.revision + 1
    with pytest.raises(ValidationError):
        doc_tools.SetImportDateOrderArgs.model_validate(
            {"import_id": str(seeded.import_id), "order": "ymd"}
        )


# --- extract_schedule_from_message ------------------------------------------------------------


async def test_extract_reads_user_message_only(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeExtractor(extraction(item()))
    monkeypatch.setattr("app.ai.groq_provider.GroqProvider", lambda _settings: fake)
    message = "My exam: CSE 101 on 12/01/2027 10:00-13:00 in Room 301"
    async with session_factory() as s:
        user = await make_user(s)
        result = await doc_tools.extract_schedule_from_message(
            ctx_for(s, user, user_message=message), doc_tools.ExtractFromMessageArgs()
        )
        await s.commit()
        row = await s.get(DocumentImport, uuid.UUID(result["import_id"]))
    assert result["status"] == "ready"
    assert result["counts"]["ready"] == 1
    assert result["reused"] is False
    assert row is not None and row.mime_type == "text/plain"
    [(parts, _model)] = fake.calls
    assert message in json.dumps([getattr(p, "text", "") for p in parts])
    assert fake.closed


async def test_extract_without_message_fails() -> None:
    ctx = ToolContext(
        session=None,  # type: ignore[arg-type]
        user_id=uuid.uuid4(),
        settings=settings(),
        timezone=TZ,
        now=fixed_now,
        user_message="   ",
    )
    with pytest.raises(ToolError, match="no user message"):
        await doc_tools.extract_schedule_from_message(ctx, doc_tools.ExtractFromMessageArgs())
    with pytest.raises(ValidationError):
        doc_tools.ExtractFromMessageArgs.model_validate({"text": "CSE 101 exam tomorrow"})


# --- import_document_items --------------------------------------------------------------------


async def test_preview_rendered_from_db(session_factory: Factory) -> None:
    async with session_factory() as s:
        user = await make_user(s)
        seeded = await seed(s, user, item(), NO_TIME)
        preview = await doc_tools.preview_import(
            ctx_for(s, user),
            doc_tools.ImportDocumentItemsArgs(import_id=seeded.import_id, revision=seeded.revision),
        )
    assert preview["action"] == "import_document_items"
    assert preview["count"] == 1
    assert preview["revision"] == seeded.revision
    assert preview["timezone"] == TZ
    [line] = preview["items"]
    assert line["position"] == 1
    assert line["when"] == "Tue 2027-01-12 10:00-13:00"
    assert line["change"] == "new"
    assert preview["not_imported"] == [
        {"position": 2, "status": "needs_clarification", "flags": ["time_missing"]}
    ]
    assert preview["add_to_google"] is False


async def test_revision_mismatch_refused(session_factory: Factory) -> None:
    async with session_factory() as s:
        user = await make_user(s)
        seeded = await seed(s, user, item())
        args = doc_tools.ImportDocumentItemsArgs(
            import_id=seeded.import_id, revision=seeded.revision + 5
        )
        with pytest.raises(ToolError, match="revision_mismatch"):
            await doc_tools.preview_import(ctx_for(s, user), args)
        with pytest.raises(ToolError, match="revision_mismatch"):
            await doc_tools.import_document_items(ctx_for(s, user), args)
        assert await s.scalar(select(ScheduleItem)) is None


async def test_preview_refuses_nothing_importable(session_factory: Factory) -> None:
    async with session_factory() as s:
        user = await make_user(s)
        seeded = await seed(s, user, NO_TIME)
        with pytest.raises(ToolError, match="Nothing"):
            await doc_tools.preview_import(
                ctx_for(s, user),
                doc_tools.ImportDocumentItemsArgs(
                    import_id=seeded.import_id, revision=seeded.revision
                ),
            )


async def test_import_exam_assignment_and_class_slot(session_factory: Factory) -> None:
    async with session_factory() as s:
        user = await make_user(s)
        old = ClassRoutine(
            user_id=user.id, name="Old routine", timezone=TZ, status=RoutineStatus.ACTIVE
        )
        s.add(old)
        await s.commit()
        seeded = await seed(
            s,
            user,
            item(),
            item(
                item_type="assignment",
                title="Lab report",
                course_code="CSE 102",
                date_text="20/01/2027",
                weekday=None,
                start_time=None,
                end_time=None,
                location=None,
            ),
            item(
                item_type="class_slot",
                title="Data Structures",
                course_code="CSE 220",
                date_text=None,
                weekday="Monday",
                start_time="09:00",
                end_time="10:30",
                location="Room 5",
            ),
            NO_TIME,
        )
        ctx = ctx_for(s, user)
        result = await doc_tools.import_document_items(
            ctx,
            doc_tools.ImportDocumentItemsArgs(
                import_id=seeded.import_id, revision=seeded.revision, term_end=date(2027, 5, 31)
            ),
        )
        await s.commit()

        exam = await s.scalar(select(ScheduleItem).where(ScheduleItem.user_id == user.id))
        task = await s.scalar(select(Task).where(Task.user_id == user.id))
        routines = {
            r.name: r
            for r in await s.scalars(select(ClassRoutine).where(ClassRoutine.user_id == user.id))
        }
        slot = await s.scalar(select(ClassSlot).where(ClassSlot.user_id == user.id))
        rows = await items_of(s, seeded.import_id)
        imp = await s.get(DocumentImport, seeded.import_id)

    assert [e["position"] for e in result["imported"]] == [1, 2, 3]
    assert result["skipped"] == [
        {"position": 4, "status": "needs_clarification", "flags": ["time_missing"]}
    ]
    assert result["status"] == "partially_imported"
    assert result["revision"] == seeded.revision + 1

    assert exam is not None
    assert exam.kind == ScheduleItemKind.EXAM
    assert exam.status == ScheduleItemStatus.CONFIRMED
    assert exam.source == DataSource.DOCUMENT
    assert exam.source_import_id == seeded.import_id
    starts = exam.starts_at if exam.starts_at.tzinfo else exam.starts_at.replace(tzinfo=UTC)
    assert starts == datetime(2027, 1, 12, 4, 0, tzinfo=UTC)  # 10:00 in Asia/Dhaka
    assert exam.location == "Room 301"

    assert task is not None
    assert task.kind == TaskKind.ASSIGNMENT
    assert task.source == DataSource.DOCUMENT
    assert task.external_id == rows[1].dedupe_key
    due = task.due_at if task.due_at and task.due_at.tzinfo else task.due_at.replace(tzinfo=UTC)  # type: ignore[union-attr]
    assert due == datetime(2027, 1, 20, 17, 59, tzinfo=UTC)  # 23:59 local

    assert routines["Old routine"].status == RoutineStatus.SUPERSEDED
    new = next(r for r in routines.values() if r.name != "Old routine")
    assert new.status == RoutineStatus.ACTIVE
    assert new.source_import_id == seeded.import_id
    assert new.term_end == date(2027, 5, 31)
    assert result["routine_id"] == str(new.id)
    assert slot is not None
    assert slot.routine_id == new.id
    assert (slot.weekday, slot.start_time, slot.end_time) == (0, time(9), time(10, 30))
    assert slot.room == "Room 5"

    assert [r.status for r in rows] == [
        ImportItemStatus.IMPORTED,
        ImportItemStatus.IMPORTED,
        ImportItemStatus.IMPORTED,
        ImportItemStatus.NEEDS_CLARIFICATION,
    ]
    assert rows[0].result_ref is not None and rows[0].result_ref.startswith("schedule_item:")
    assert imp is not None and imp.imported_at is not None

    stub = import_stub("import_document_items", result)
    assert "Lab report" not in json.dumps(stub)
    assert stub["revision"] == result["revision"]


async def test_import_selected_positions_and_status_imported(session_factory: Factory) -> None:
    async with session_factory() as s:
        user = await make_user(s)
        seeded = await seed(s, user, item(), item(course_code="MAT 201", title="Algebra"))
        result = await doc_tools.import_document_items(
            ctx_for(s, user),
            doc_tools.ImportDocumentItemsArgs(
                import_id=seeded.import_id, revision=seeded.revision, positions=[2]
            ),
        )
        assert [e["position"] for e in result["imported"]] == [2]
        assert result["status"] == "partially_imported"
        rest = await doc_tools.import_document_items(
            ctx_for(s, user),
            doc_tools.ImportDocumentItemsArgs(
                import_id=seeded.import_id, revision=result["revision"]
            ),
        )
    assert [e["position"] for e in rest["imported"]] == [1]
    assert rest["status"] == "imported"


async def test_needs_clarification_position_never_imported(session_factory: Factory) -> None:
    async with session_factory() as s:
        user = await make_user(s)
        seeded = await seed(s, user, item(), NO_TIME)
        result = await doc_tools.import_document_items(
            ctx_for(s, user),
            doc_tools.ImportDocumentItemsArgs(
                import_id=seeded.import_id, revision=seeded.revision, positions=[1, 2]
            ),
        )
        count = len(list(await s.scalars(select(ScheduleItem))))
    assert [e["position"] for e in result["imported"]] == [1]
    assert result["skipped"][0]["position"] == 2
    assert count == 1


async def test_reimport_duplicate_and_changed(session_factory: Factory) -> None:
    async with session_factory() as s:
        user = await make_user(s)
        first = await seed(s, user, item(), text="first")
        await doc_tools.import_document_items(
            ctx_for(s, user),
            doc_tools.ImportDocumentItemsArgs(import_id=first.import_id, revision=first.revision),
        )
        await s.commit()

        same = await seed(s, user, item(), text="second copy, same content")
        assert same.duplicate_count == 1 and same.ready_count == 0
        [dup] = await items_of(s, same.import_id)
        assert dup.status == ImportItemStatus.DUPLICATE
        assert dup.match_ref is not None and dup.match_ref.startswith("schedule_item:")
        with pytest.raises(ToolError, match="Nothing"):
            await doc_tools.preview_import(
                ctx_for(s, user),
                doc_tools.ImportDocumentItemsArgs(import_id=same.import_id, revision=same.revision),
            )

        moved = await seed(s, user, item(start_time="11:00", end_time="14:00"), text="moved")
        [changed] = await items_of(s, moved.import_id)
        assert changed.status == ImportItemStatus.CHANGED
        preview = await doc_tools.preview_import(
            ctx_for(s, user),
            doc_tools.ImportDocumentItemsArgs(import_id=moved.import_id, revision=moved.revision),
        )
        assert preview["items"][0]["change"] == "update existing"
        await doc_tools.import_document_items(
            ctx_for(s, user),
            doc_tools.ImportDocumentItemsArgs(import_id=moved.import_id, revision=moved.revision),
        )
        await s.commit()
        exams = list(await s.scalars(select(ScheduleItem).where(ScheduleItem.user_id == user.id)))
    assert len(exams) == 1
    starts = exams[0].starts_at
    starts = starts if starts.tzinfo else starts.replace(tzinfo=UTC)
    assert starts == datetime(2027, 1, 12, 5, 0, tzinfo=UTC)


async def test_same_content_reuses_import(session_factory: Factory) -> None:
    async with session_factory() as s:
        user = await make_user(s)
        first = await seed(s, user, item(), text="identical")
        again = await seed(s, user, item(), text="identical")
    assert again.reused is True
    assert again.import_id == first.import_id


# --- add_to_google gating ---------------------------------------------------------------------


async def test_add_to_google_requires_connection(session_factory: Factory) -> None:
    async with session_factory() as s:
        user = await make_user(s)
        seeded = await seed(s, user, item())
        with pytest.raises(ToolError, match="Google"):
            await doc_tools.preview_import(
                ctx_for(s, user, cfg=google_settings()),
                doc_tools.ImportDocumentItemsArgs(
                    import_id=seeded.import_id, revision=seeded.revision, add_to_google=True
                ),
            )


async def test_add_to_google_requires_write_capability(session_factory: Factory) -> None:
    cfg = google_settings()
    async with session_factory() as s:
        user = await make_user(s)
        await connect_google(s, user, cfg)
        seeded = await seed(s, user, item())
        with pytest.raises(ToolError, match="insufficient_scope"):
            await doc_tools.preview_import(
                ctx_for(s, user, cfg=cfg),
                doc_tools.ImportDocumentItemsArgs(
                    import_id=seeded.import_id, revision=seeded.revision, add_to_google=True
                ),
            )


async def test_add_to_google_class_slots_need_term_end(session_factory: Factory) -> None:
    slot = item(
        item_type="class_slot",
        date_text=None,
        weekday="Monday",
        start_time="09:00",
        end_time="10:30",
    )
    async with session_factory() as s:
        user = await make_user(s)
        seeded = await seed(s, user, slot, kind="class_routine")
        with pytest.raises(ToolError, match="term_end"):
            await doc_tools.preview_import(
                ctx_for(s, user),
                doc_tools.ImportDocumentItemsArgs(
                    import_id=seeded.import_id, revision=seeded.revision, add_to_google=True
                ),
            )


def test_import_args_validation() -> None:
    with pytest.raises(ValidationError):
        doc_tools.ImportDocumentItemsArgs.model_validate(
            {"import_id": str(uuid.uuid4()), "revision": 0, "positions": [0]}
        )
    with pytest.raises(ValidationError):
        doc_tools.ImportDocumentItemsArgs(
            import_id=uuid.uuid4(),
            revision=0,
            term_start=date(2027, 5, 1),
            term_end=date(2027, 1, 1),
        )
    with pytest.raises(ValidationError):
        doc_tools.ImportDocumentItemsArgs.model_validate(
            {"import_id": str(uuid.uuid4()), "revision": 0, "approved": True}
        )
    args = doc_tools.ImportDocumentItemsArgs(
        import_id=uuid.uuid4(), revision=1, positions=[3, 1, 3]
    )
    assert args.positions == [1, 3]


# --- registry ---------------------------------------------------------------------------------


def test_registry_entries() -> None:
    registry = build_default_registry()
    names = {
        "get_document_import",
        "update_import_item",
        "set_import_date_order",
        "extract_schedule_from_message",
        "import_document_items",
    }
    assert names <= {tool.name for tool in registry.list_tools()}
    importer = registry.get("import_document_items")
    assert importer is not None
    assert importer.requires_approval is True
    assert importer.approval_preview is not None
    getter = registry.get("get_document_import")
    assert getter is not None and getter.persist_output is False
    extractor = registry.get("extract_schedule_from_message")
    assert extractor is not None
    assert extractor.args_model.model_json_schema().get("properties", {}) == {}


# --- REST API ---------------------------------------------------------------------------------


@pytest.fixture
async def api_factory(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Factory]:
    engine = await sqlite_engine()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(session_module, "get_session_factory", lambda settings=None: factory)
    yield factory
    await engine.dispose()


@pytest.fixture
async def api(api_factory: Factory) -> AsyncIterator[httpx.AsyncClient]:
    application = build_api()
    application.dependency_overrides[get_clock] = lambda: fixed_now
    async with api_client(application) as client:
        yield client


async def test_api_lists_and_reads_imports(api_factory: Factory, api: httpx.AsyncClient) -> None:
    async with api_factory() as s:
        alice = await make_user(s, email="alice@example.com")
        await make_user(s, email="bob@example.com")
        seeded = await seed(s, alice, item(title=DOC_TITLE), NO_TIME)

    listing = await api.get("/api/v1/documents/imports", headers=ALICE)
    assert listing.status_code == 200
    assert listing.headers["cache-control"] == "no-store"
    body = listing.json()
    assert body["total"] == 1
    assert body["items"][0]["id"] == str(seeded.import_id)
    assert body["items"][0]["ambiguous_count"] == 1

    detail = await api.get(f"/api/v1/documents/imports/{seeded.import_id}", headers=ALICE)
    assert detail.status_code == 200
    assert detail.headers["cache-control"] == "no-store"
    data = detail.json()
    assert data["status"] == "needs_clarification"
    assert [i["position"] for i in data["items"]] == [1, 2]
    assert data["items"][0]["title"] == DOC_TITLE
    assert data["items"][1]["flags"] == ["time_missing"]

    other = await api.get(f"/api/v1/documents/imports/{seeded.import_id}", headers=BOB)
    assert other.status_code == 404
    bob_list = await api.get("/api/v1/documents/imports", headers=BOB)
    assert bob_list.json()["total"] == 0

    missing = await api.get(f"/api/v1/documents/imports/{uuid.uuid4()}", headers=ALICE)
    assert missing.status_code == 404
    unauth = await api.get("/api/v1/documents/imports")
    assert unauth.status_code == 401


async def test_import_result_refs_carry_new_ids(session_factory: Factory) -> None:
    async with session_factory() as s:
        user = await make_user(s)
        seeded = await seed(s, user, item())
        result = await doc_tools.import_document_items(
            ctx_for(s, user),
            doc_tools.ImportDocumentItemsArgs(import_id=seeded.import_id, revision=seeded.revision),
        )
        await s.commit()
        exam = await s.scalar(select(ScheduleItem).where(ScheduleItem.user_id == user.id))
    assert exam is not None
    assert result["imported"][0]["ref"] == f"schedule_item:{exam.id}"


# --- import through the shared write path (reminders, dirty plans, dedupe) -------------------


async def _import_all(s: AsyncSession, user: User, seeded: IngestResult) -> dict[str, Any]:
    result = await doc_tools.import_document_items(
        ctx_for(s, user),
        doc_tools.ImportDocumentItemsArgs(import_id=seeded.import_id, revision=seeded.revision),
    )
    await s.commit()
    return result


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def _reminders_of(s: AsyncSession, item_id: uuid.UUID) -> list[Reminder]:
    return list(
        (
            await s.scalars(
                select(Reminder)
                .where(Reminder.schedule_item_id == item_id)
                .execution_options(populate_existing=True)
            )
        ).all()
    )


async def test_import_creates_default_reminders_and_reimport_retimes_them(
    session_factory: Factory,
) -> None:
    async with session_factory() as s:
        user = await make_user(s)
        await _import_all(s, user, await seed(s, user, item(), text="first"))
        exam = await s.scalar(select(ScheduleItem).where(ScheduleItem.user_id == user.id))
        assert exam is not None
        before = await _reminders_of(s, exam.id)
        assert before, "an imported confirmed exam gets its default reminders"
        times_before = sorted(_utc(r.remind_at) for r in before)
        assert all(r.kind == ReminderKind.EXAM for r in before)

        moved = await seed(s, user, item(start_time="11:00", end_time="14:00"), text="moved")
        [changed] = await items_of(s, moved.import_id)
        assert changed.status == ImportItemStatus.CHANGED
        await _import_all(s, user, moved)
        after = await _reminders_of(s, exam.id)
        exams = list(await s.scalars(select(ScheduleItem).where(ScheduleItem.user_id == user.id)))
    assert len(exams) == 1
    assert len(after) == len(before)
    # Offset reminders move with the exam (day-before ones keep their morning time).
    times_after = sorted(_utc(r.remind_at) for r in after)
    assert times_after[-1] == times_before[-1] + timedelta(hours=1)
    assert {r.offset_minutes for r in after} == {r.offset_minutes for r in before}


async def test_import_marks_plans_dirty(session_factory: Factory) -> None:
    async with session_factory() as s:
        user = await make_user(s)
        early = Schedule(user_id=user.id, plan_date=date(2027, 1, 5))
        exam_day = Schedule(user_id=user.id, plan_date=date(2027, 1, 12))
        s.add_all([early, exam_day])
        await s.commit()
        await _import_all(s, user, await seed(s, user, item()))
        plans = {
            p.plan_date: p.needs_regeneration
            for p in await s.scalars(
                select(Schedule)
                .where(Schedule.user_id == user.id)
                .execution_options(populate_existing=True)
            )
        }
    assert plans == {date(2027, 1, 5): False, date(2027, 1, 12): True}


async def test_exam_saved_in_chat_then_imported_is_one_item(session_factory: Factory) -> None:
    async with session_factory() as s:
        user = await make_user(s)
        saved = await ScheduleItemService(s, settings(), user.id, now=fixed_now).save(
            ScheduleItemSpec(
                kind=ScheduleItemKind.EXAM,
                date=date(2027, 1, 12),
                course_code="cse101",
                start_time=time(10),
                timezone=TZ,
            ),
            commit=True,
        )
        seeded = await seed(s, user, item(section="A"))
        [row] = await items_of(s, seeded.import_id)
        # Same course and date: the document item is matched to the chat item (its end
        # time and room are new, so it is an update, not a second exam).
        assert row.status == ImportItemStatus.CHANGED
        assert row.match_ref == f"schedule_item:{saved.item.id}"
        await _import_all(s, user, seeded)
        exams = list(await s.scalars(select(ScheduleItem).where(ScheduleItem.user_id == user.id)))
    assert [e.id for e in exams] == [saved.item.id]
    assert exams[0].location == "Room 301"
    assert exams[0].source == DataSource.DOCUMENT


async def test_assignment_created_in_chat_then_imported_is_one_task(
    session_factory: Factory,
) -> None:
    async with session_factory() as s:
        user = await make_user(s)
        created = await TaskService(s, settings(), user.id, now=fixed_now, timezone=TZ).create(
            TaskCreate(
                title="CSE 102 Lab report",
                kind=TaskKind.ASSIGNMENT,
                due_at=datetime(2027, 1, 20, 17, 59, tzinfo=UTC),
                source=DataSource.AGENT,
            ),
            commit=True,
        )
        assignment = item(
            item_type="assignment",
            title="Lab report",
            course_code="CSE 102",
            date_text="20/01/2027",
            weekday=None,
            start_time=None,
            end_time=None,
            location=None,
        )
        seeded = await seed(s, user, assignment, text="first")
        result = await _import_all(s, user, seeded)
        tasks = list(await s.scalars(select(Task).where(Task.user_id == user.id)))
        rows = await items_of(s, seeded.import_id)

        again = await seed(s, user, assignment, text="second copy")
        [dup] = await items_of(s, again.import_id)
    assert result["imported"][0]["ref"] == f"task:{created.task.id}"
    assert [t.id for t in tasks] == [created.task.id]
    assert tasks[0].external_id == rows[0].dedupe_key
    assert tasks[0].source == DataSource.AGENT
    # A later import of the same file finds the linked task.
    assert dup.status == ImportItemStatus.DUPLICATE


async def test_imported_assignment_gets_default_reminders(session_factory: Factory) -> None:
    async with session_factory() as s:
        user = await make_user(s)
        seeded = await seed(
            s,
            user,
            item(
                item_type="assignment",
                title="Essay",
                course_code="ENG 101",
                date_text="20/01/2027",
                weekday=None,
                start_time=None,
                end_time=None,
                location=None,
            ),
        )
        await _import_all(s, user, seeded)
        task = await s.scalar(select(Task).where(Task.user_id == user.id))
        assert task is not None
        reminders = list(await s.scalars(select(Reminder).where(Reminder.task_id == task.id)))
    assert reminders and all(r.kind == ReminderKind.ASSIGNMENT for r in reminders)


# --- approved import with add_to_google ------------------------------------------------------


def _event_echo(request: httpx.Request) -> httpx.Response:
    """Google's answer to an insert: the posted body plus id/etag/organizer."""
    body = json.loads(request.content)
    return httpx.Response(
        200,
        json={
            "etag": '"1000000000000000"',
            "status": "confirmed",
            "organizer": {"email": GOOGLE_PRIMARY, "self": True},
            "updated": "2026-12-22T06:30:00.000Z",
            **body,
        },
    )


def _google_http(*failures: int) -> FakeHttp:
    """Inserts succeed, except that the n-th insert (1-based) in ``failures`` gets a 403."""
    http = FakeHttp()
    count = max(failures, default=0) + 1
    for n in range(1, count + 1):
        if n in failures:
            http.add(
                "POST",
                GOOGLE_EVENTS,
                status=403,
                json={"error": {"code": 403, "errors": [{"reason": "forbidden"}]}},
            )
        else:
            http.add("POST", GOOGLE_EVENTS, handler=_event_echo)
    return http


async def _connect_writer(s: AsyncSession, user: User, cfg: Settings) -> None:
    store = GoogleCredentialStore(s, cfg)
    integration = await store.save(
        user.id,
        GoogleCredentials(
            access_token=ACCESS_TOKEN,
            refresh_token=REFRESH_TOKEN,
            expires_at=fixed_now() + timedelta(hours=1),
            scopes=scopes_for(list(ALL_SERVICES), ["calendar_write"]),
        ),
        account_label=GOOGLE_PRIMARY,
        external_account_id="google-sub-123",
    )
    integration.settings = {**(integration.settings or {}), PRIMARY_CALENDAR_KEY: GOOGLE_PRIMARY}
    await s.commit()


def _exam(day: int, code: str, **overrides: Any) -> dict[str, Any]:
    weekday = ("Tuesday", "Wednesday", "Thursday", "Friday")[day - 12]
    return item(
        date_text=f"{day:02d}/01/2027", weekday=weekday, course_code=code, title=code, **overrides
    )


SLOT = item(
    item_type="class_slot",
    title="Data Structures",
    course_code="CSE 220",
    date_text=None,
    weekday="Monday",
    start_time="09:00",
    end_time="10:30",
    location="Room 5",
)


async def _import_to_google(
    s: AsyncSession, user: User, seeded: IngestResult, cfg: Settings, http: FakeHttp, **args: Any
) -> dict[str, Any]:
    with use_google(http):
        result = await doc_tools.import_document_items(
            ctx_for(s, user, cfg=cfg),
            doc_tools.ImportDocumentItemsArgs(
                import_id=seeded.import_id, revision=seeded.revision, add_to_google=True, **args
            ),
        )
    await s.commit()
    return result


async def test_add_to_google_creates_events_and_weekly_classes(session_factory: Factory) -> None:
    cfg = google_settings()
    async with session_factory() as s:
        user = await make_user(s)
        await _connect_writer(s, user, cfg)
        seeded = await seed(s, user, _exam(12, "CSE 101"), SLOT, kind="class_routine")
        http = _google_http()
        result = await _import_to_google(s, user, seeded, cfg, http, term_end=date(2027, 5, 31))
        exam = await s.scalar(select(ScheduleItem).where(ScheduleItem.user_id == user.id))
        slot = await s.scalar(select(ClassSlot).where(ClassSlot.user_id == user.id))
        events = list(
            await s.scalars(select(CalendarEvent).where(CalendarEvent.user_id == user.id))
        )

    assert [e["position"] for e in result["imported"]] == [1, 2]
    google = result["google"]
    assert google["added"] == 2
    assert google["added_positions"] == [1, 2]
    assert google["skipped"] == [] and google["skipped_count"] == 0
    assert google["not_attempted"] == []
    assert google["error_code"] is None
    assert google["calendar"] == "primary"

    single, weekly = (FakeHttp.json_body(r) for r in http.calls("POST", "/events"))
    assert single["summary"] == "CSE 101"
    assert single["start"] == {"dateTime": "2027-01-12T10:00:00+06:00", "timeZone": TZ}
    assert "recurrence" not in single
    assert weekly["summary"] == "CSE 220 Introduction to Computing"
    assert weekly["location"] == "Room 5"
    # First Monday on/after today (Tue 22 Dec 2026), weekly until the term end (local).
    assert weekly["start"]["dateTime"] == "2026-12-28T09:00:00+06:00"
    assert weekly["recurrence"] == ["RRULE:FREQ=WEEKLY;BYDAY=MO;UNTIL=20270531T175959Z"]

    # The single event is stored locally and linked; the recurring master is not stored
    # (the next sync brings its instances) but its id is kept on the slot.
    assert [e.title for e in events] == ["CSE 101"]
    assert exam is not None and exam.calendar_event_id == events[0].id
    assert slot is not None and slot.google_event_id == weekly["id"]

    stub = import_stub("import_document_items", result)
    assert stub["google"] == {"added": 2, "error_code": None, "skipped_count": 0}
    assert "Introduction to Computing" not in json.dumps(stub)


async def test_add_to_google_respects_the_event_budget(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(doc_tools, "MAX_GOOGLE_EVENTS", 2)
    cfg = google_settings()
    async with session_factory() as s:
        user = await make_user(s)
        await _connect_writer(s, user, cfg)
        seeded = await seed(
            s, user, _exam(12, "CSE 101"), _exam(13, "CSE 102"), _exam(14, "CSE 103"), SLOT
        )
        http = _google_http()
        result = await _import_to_google(s, user, seeded, cfg, http, term_end=date(2027, 5, 31))
        items = list(await s.scalars(select(ScheduleItem).where(ScheduleItem.user_id == user.id)))
    assert len(http.calls("POST", "/events")) == 2
    google = result["google"]
    assert google["added_positions"] == [1, 2]
    assert google["skipped"] == [
        {"position": 3, "reason": "limit"},
        {"position": 4, "reason": "limit"},
    ]
    assert google["not_attempted"] == []
    # Every item is still imported locally.
    assert len(items) == 3
    assert [e["position"] for e in result["imported"]] == [1, 2, 3, 4]


async def test_add_to_google_skips_timed_items_without_end_and_slots_without_term_end(
    session_factory: Factory,
) -> None:
    cfg = google_settings()
    async with session_factory() as s:
        user = await make_user(s)
        await _connect_writer(s, user, cfg)
        seeded = await seed(
            s,
            user,
            _exam(12, "CSE 101", end_time=None),
            _exam(13, "CSE 102"),
            SLOT,
            kind="class_routine",
        )
        statuses = [i.status for i in await items_of(s, seeded.import_id)]
        assert statuses == [ImportItemStatus.READY] * 3
        http = _google_http()
        # The handler runs only after approval; this checks its own guard (the preview
        # refuses slots without a term end up front).
        result = await _import_to_google(s, user, seeded, cfg, http)
    google = result["google"]
    assert google["added_positions"] == [2]
    assert google["skipped"] == [
        {"position": 1, "reason": "no_end_time"},
        {"position": 3, "reason": "term_end_required"},
    ]
    assert google["skipped_count"] == 2
    assert google["not_attempted"] == []
    assert len(http.calls("POST", "/events")) == 1
    assert [e["position"] for e in result["imported"]] == [1, 2, 3]


async def test_add_to_google_partial_failure_keeps_the_local_import(
    session_factory: Factory,
) -> None:
    cfg = google_settings()
    async with session_factory() as s:
        user = await make_user(s)
        await _connect_writer(s, user, cfg)
        seeded = await seed(
            s, user, _exam(12, "CSE 101"), _exam(13, "CSE 102"), _exam(14, "CSE 103"), SLOT
        )
        http = _google_http(2)
        result = await _import_to_google(s, user, seeded, cfg, http, term_end=date(2027, 5, 31))
        items = {
            i.title: i
            for i in await s.scalars(select(ScheduleItem).where(ScheduleItem.user_id == user.id))
        }
        events = list(
            await s.scalars(select(CalendarEvent).where(CalendarEvent.user_id == user.id))
        )
        slot = await s.scalar(select(ClassSlot).where(ClassSlot.user_id == user.id))
        imp = await s.get(DocumentImport, seeded.import_id)
    google = result["google"]
    assert google["added"] == 1 and google["added_positions"] == [1]
    assert google["error_code"] == "google_access_denied"
    assert google["skipped"] == []
    # Item 2 failed, so it is neither added nor skipped: it and everything after it are
    # reported as not attempted.
    assert google["not_attempted"] == [2, 3, 4]
    assert len(http.calls("POST", "/events")) == 2

    assert result["status"] == "imported"
    assert [e["position"] for e in result["imported"]] == [1, 2, 3, 4]
    assert set(items) == {"CSE 101", "CSE 102", "CSE 103"}
    assert [e.title for e in events] == ["CSE 101"]
    assert items["CSE 101"].calendar_event_id == events[0].id
    assert items["CSE 102"].calendar_event_id is None
    assert slot is not None and slot.google_event_id is None
    assert imp is not None and imp.status == DocumentImportStatus.IMPORTED
    assert import_stub("import_document_items", result)["google"]["error_code"] == (
        "google_access_denied"
    )


async def test_add_to_google_marks_event_dates_dirty_through_write_hooks(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = google_settings()
    hooked: list[tuple[str, bool]] = []
    real_hooks = calendar_write_module.apply_write_hooks

    async def spy(
        session: AsyncSession, settings: Settings, user_id: uuid.UUID, result: Any, *, now: datetime
    ) -> bool:
        if not hooked:
            # Undo what the local import already marked, so only the hooks can set it again.
            for plan in await session.scalars(select(Schedule).where(Schedule.user_id == user_id)):
                plan.needs_regeneration = False
            await session.flush()
        ran = await real_hooks(session, settings, user_id, result, now=now)
        hooked.append((result.event_id, ran))
        return ran

    monkeypatch.setattr(doc_tools, "apply_write_hooks", spy)
    async with session_factory() as s:
        user = await make_user(s)
        await _connect_writer(s, user, cfg)
        s.add_all(
            [
                Schedule(user_id=user.id, plan_date=date(2027, 1, 5)),
                Schedule(user_id=user.id, plan_date=date(2027, 1, 12)),
                Schedule(user_id=user.id, plan_date=date(2027, 1, 13)),
            ]
        )
        await s.commit()
        seeded = await seed(s, user, _exam(12, "CSE 101"), _exam(13, "CSE 102"))
        http = _google_http()
        result = await _import_to_google(s, user, seeded, cfg, http)
        plans = {
            p.plan_date: p.needs_regeneration
            for p in await s.scalars(
                select(Schedule)
                .where(Schedule.user_id == user.id)
                .execution_options(populate_existing=True)
            )
        }
    sent_ids = [FakeHttp.json_body(r)["id"] for r in http.calls("POST", "/events")]
    assert result["google"]["added"] == 2
    assert hooked == [(event_id, True) for event_id in sent_ids]
    assert plans == {date(2027, 1, 5): False, date(2027, 1, 12): True, date(2027, 1, 13): True}


async def test_add_to_google_hooks_run_for_events_written_before_a_failure(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = google_settings()
    hooked: list[str] = []

    async def spy(
        session: AsyncSession, settings: Settings, user_id: uuid.UUID, result: Any, *, now: datetime
    ) -> bool:
        hooked.append(result.event_id)
        return True

    monkeypatch.setattr(doc_tools, "apply_write_hooks", spy)
    async with session_factory() as s:
        user = await make_user(s)
        await _connect_writer(s, user, cfg)
        seeded = await seed(s, user, _exam(12, "CSE 101"), _exam(13, "CSE 102"))
        http = _google_http(2)
        result = await _import_to_google(s, user, seeded, cfg, http)
    (first, _failed) = http.calls("POST", "/events")
    assert result["google"]["error_code"] is not None
    assert hooked == [FakeHttp.json_body(first)["id"]]

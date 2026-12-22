"""Phase 6 models: schedule items, class routines, document imports, task planning columns and
dependencies, planning preferences, plan blocks, reminders, automation, monitoring and daily
reports. Every CHECK, unique key and ON DELETE rule runs on SQLite and, when
$TEST_DATABASE_URL is set, on migrated PostgreSQL."""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, time, timedelta
from typing import Any

import pytest
from sqlalchemy import Uuid, bindparam, delete, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import configure_mappers

from app.database.base import Base
from app.models import (
    IMPORTANCE_ORDER,
    ActivityType,
    AgentActivity,
    AgentActivityStatus,
    ApprovalRequest,
    AutomationJob,
    AutomationJobType,
    AutomationRun,
    AutomationRunStatus,
    AutomationTick,
    AutomationTrigger,
    CalendarEvent,
    ChangeImportance,
    ChangeKind,
    ChangeNotifyStatus,
    ChangeSource,
    ClassRoutine,
    ClassSlot,
    ClassSlotType,
    Conversation,
    DailyPlan,
    DailyReport,
    DailyReportStatus,
    DataSource,
    DateOrder,
    DocumentImport,
    DocumentImportItem,
    DocumentImportStatus,
    DocumentKindHint,
    ExternalChange,
    ExternalRecord,
    ExternalRecordType,
    ImportItemStatus,
    ImportItemType,
    Notification,
    NotificationChannel,
    NotificationType,
    PlanBlock,
    PlanBlockKind,
    PlanBlockSource,
    PlanBlockStatus,
    PlanningPreferences,
    Reminder,
    ReminderDelivery,
    ReminderKind,
    ReminderOrigin,
    ReminderPreference,
    ReminderStatus,
    ReminderTargetType,
    RoutineStatus,
    Schedule,
    ScheduleItem,
    ScheduleItemKind,
    ScheduleItemStatus,
    Task,
    TaskCategory,
    TaskDependency,
    TaskKind,
    User,
    Verification,
)
from app.planning.dirty import mark_plans_dirty
from tests.fakes import FIXED_NOW, make_user

TODAY = FIXED_NOW.date()

# --- enums and metadata (no database) --------------------------------------------------------


@pytest.mark.parametrize(
    ("enum_cls", "values"),
    [
        (ScheduleItemKind, ["exam", "meeting", "class", "busy", "event", "work_shift", "other"]),
        (ScheduleItemStatus, ["tentative", "confirmed", "done", "cancelled"]),
        (Verification, ["user_stated", "extracted", "user_confirmed"]),
        (RoutineStatus, ["draft", "active", "superseded", "archived"]),
        (ClassSlotType, ["lecture", "lab", "tutorial", "other"]),
        (
            DocumentImportStatus,
            [
                "extracting",
                "ready",
                "needs_clarification",
                "importing",
                "imported",
                "partially_imported",
                "failed",
                "discarded",
                "expired",
            ],
        ),
        (
            DocumentKindHint,
            ["exam_routine", "class_routine", "assignments", "work_schedule", "other"],
        ),
        (DateOrder, ["dmy", "mdy", "unknown"]),
        (
            ImportItemType,
            ["exam", "class_slot", "assignment", "event", "work_shift", "other"],
        ),
        (
            ImportItemStatus,
            [
                "needs_clarification",
                "ready",
                "duplicate",
                "changed",
                "skipped",
                "imported",
                "failed",
            ],
        ),
        (TaskKind, ["task", "assignment", "exam_prep", "preparation", "personal", "work"]),
        (
            TaskCategory,
            ["study", "work", "personal", "health", "errand", "outdoor", "other"],
        ),
        (PlanBlockKind, ["task", "break"]),
        (
            PlanBlockStatus,
            [
                "proposed",
                "confirmed",
                "in_progress",
                "done",
                "partial",
                "skipped",
                "moved",
                "cancelled",
            ],
        ),
        (PlanBlockSource, ["engine", "user", "agent"]),
        (
            ReminderTargetType,
            ["task", "schedule_item", "class_slot", "calendar_event", "custom"],
        ),
        (
            ReminderKind,
            [
                "exam",
                "assignment",
                "class",
                "meeting",
                "task",
                "preparation",
                "event",
                "work_shift",
                "recurring",
                "custom",
            ],
        ),
        (ReminderOrigin, ["default", "user", "agent"]),
        (ReminderDelivery, ["telegram", "google_popup"]),
        (
            ReminderStatus,
            [
                "scheduled",
                "queued",
                "sent",
                "failed",
                "unknown",
                "cancelled",
                "expired",
                "skipped",
            ],
        ),
        (
            AutomationJobType,
            [
                "reminder_dispatch",
                "morning_briefing",
                "evening_checkin",
                "daily_report",
                "google_sync",
                "weather_refresh",
                "monitor",
                "plan_generation",
                "task_maintenance",
                "housekeeping",
            ],
        ),
        (
            AutomationRunStatus,
            ["running", "succeeded", "partial", "skipped", "failed", "timed_out", "abandoned"],
        ),
        (
            AutomationTrigger,
            ["vercel_schedule", "vercel_cron", "pinger", "manual", "opportunistic"],
        ),
        (
            ChangeSource,
            [
                "google_calendar",
                "google_classroom",
                "gmail",
                "tasks",
                "schedule",
                "weather",
                "plan",
            ],
        ),
        (
            ChangeKind,
            [
                "new",
                "updated",
                "cancelled",
                "due_changed",
                "removed",
                "overdue",
                "due_soon",
                "conflict",
                "weather_change",
            ],
        ),
        (ChangeImportance, ["low", "normal", "high", "critical"]),
        (ChangeNotifyStatus, ["pending", "notified", "digested", "suppressed", "ignored"]),
        (DailyReportStatus, ["draft", "final"]),
    ],
)
def test_phase6_enum_values(enum_cls: Any, values: list[str]) -> None:
    assert [m.value for m in enum_cls] == values
    assert all(len(v) <= 32 for v in values)  # enum_type columns are VARCHAR(32)


def test_values_added_to_existing_enums() -> None:
    assert DataSource.DOCUMENT.value == "document"
    assert {"check_in", "daily_report", "conflict", "overdue", "weather", "digest"} <= {
        m.value for m in NotificationType
    }
    assert {"document_import", "reminder_delivery", "automation_run", "plan_generation"} <= {
        m.value for m in ActivityType
    }


def test_importance_order_is_total() -> None:
    assert sorted(ChangeImportance, key=IMPORTANCE_ORDER.__getitem__) == [
        ChangeImportance.LOW,
        ChangeImportance.NORMAL,
        ChangeImportance.HIGH,
        ChangeImportance.CRITICAL,
    ]


@pytest.mark.parametrize(
    ("table_name", "column"),
    [
        ("tasks", "source"),
        ("projects", "source"),
        ("calendar_events", "source"),
        ("external_records", "source"),
        ("extracted_deadlines", "source"),
        ("schedule_items", "source"),
    ],
)
def test_document_source_accepted_everywhere(table_name: str, column: str) -> None:
    enums = set(getattr(Base.metadata.tables[table_name].c[column].type, "enums", []))
    assert "document" in enums


def test_mappers_configure_and_daily_plan_alias() -> None:
    configure_mappers()  # the second self-FK on tasks must not make relationships ambiguous
    assert DailyPlan is Schedule
    assert Base.metadata.tables["tasks"].c["schedule_item_id"].foreign_keys


def test_metadata_sorts_without_cycle_warning() -> None:
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        names = [t.name for t in Base.metadata.sorted_tables]
    assert names.index("schedule_items") > names.index("calendar_events")
    assert names.index("reminders") > names.index("class_slots")


def test_is_fixed_commitment() -> None:
    item = ScheduleItem(kind=ScheduleItemKind.EXAM, status=ScheduleItemStatus.CONFIRMED)
    assert item.is_fixed_commitment
    item.status = ScheduleItemStatus.TENTATIVE
    assert not item.is_fixed_commitment
    for kind in ScheduleItemKind:
        item = ScheduleItem(kind=kind, status=ScheduleItemStatus.CONFIRMED)
        fixed = kind in {"exam", "meeting", "class", "work_shift"}
        assert item.is_fixed_commitment is fixed, kind


# --- object factories ----------------------------------------------------------------------


@dataclass
class Graph:
    """One user owning one row of every Phase 6 table, linked through every foreign key."""

    user: User
    conversation: Conversation
    record: ExternalRecord
    event: CalendarEvent
    notification: Notification
    document: DocumentImport
    doc_item: DocumentImportItem
    routine: ClassRoutine
    slot: ClassSlot
    item: ScheduleItem
    task: Task
    template: Task
    instance: Task
    dependent: Task
    dependency: TaskDependency
    prefs: PlanningPreferences
    reminder_pref: ReminderPreference
    plan: Schedule
    block: PlanBlock
    break_block: PlanBlock
    task_reminder: Reminder
    item_reminder: Reminder
    slot_reminder: Reminder
    event_reminder: Reminder
    custom_reminder: Reminder
    tick: AutomationTick
    job: AutomationJob
    run: AutomationRun
    change: ExternalChange
    report: DailyReport


def document_import(user: User, **values: Any) -> DocumentImport:
    fields: dict[str, Any] = {
        "user_id": user.id,
        "content_sha256": uuid.uuid4().hex * 2,
        "mime_type": "application/pdf",
        "size_bytes": 1234,
        "expires_at": FIXED_NOW + timedelta(days=7),
    }
    fields.update(values)
    return DocumentImport(**fields)


def schedule_item(user: User, **values: Any) -> ScheduleItem:
    fields: dict[str, Any] = {
        "user_id": user.id,
        "kind": ScheduleItemKind.EXAM,
        "title": "Data Mining final",
        "starts_at": FIXED_NOW + timedelta(days=3),
        "ends_at": FIXED_NOW + timedelta(days=3, hours=2),
        "timezone": "Asia/Dhaka",
        "dedupe_key": uuid.uuid4().hex,
    }
    fields.update(values)
    return ScheduleItem(**fields)


def task(user: User, **values: Any) -> Task:
    fields: dict[str, Any] = {"user_id": user.id, "title": "Study"}
    fields.update(values)
    return Task(**fields)


def reminder(user: User, target: ReminderTargetType, **values: Any) -> Reminder:
    fields: dict[str, Any] = {
        "user_id": user.id,
        "target_type": target,
        "kind": ReminderKind.TASK,
        "remind_at": FIXED_NOW + timedelta(hours=1),
        "dedupe_key": f"rem:{uuid.uuid4().hex}",
    }
    fields.update(values)
    return Reminder(**fields)


def plan_block(user: User, plan: Schedule, **values: Any) -> PlanBlock:
    fields: dict[str, Any] = {
        "user_id": user.id,
        "plan_id": plan.id,
        "kind": PlanBlockKind.TASK,
        "starts_at": FIXED_NOW + timedelta(hours=2),
        "ends_at": FIXED_NOW + timedelta(hours=3),
        "planned_minutes": 60,
        "position": 1,
    }
    fields.update(values)
    return PlanBlock(**fields)


async def build_graph(session: AsyncSession, user: User | None = None) -> Graph:
    user = user or await make_user(session)
    conversation = Conversation(user_id=user.id)
    record = ExternalRecord(
        user_id=user.id,
        source=DataSource.GOOGLE_CLASSROOM,
        record_type=ExternalRecordType.COURSEWORK,
        external_id=uuid.uuid4().hex,
        title="Assignment 3",
        first_seen_at=FIXED_NOW,
        last_seen_at=FIXED_NOW,
    )
    event = CalendarEvent(
        user_id=user.id,
        title="Meeting",
        starts_at=FIXED_NOW,
        ends_at=FIXED_NOW + timedelta(hours=1),
    )
    notification = Notification(
        user_id=user.id,
        channel=NotificationChannel.TELEGRAM,
        notification_type=NotificationType.REMINDER,
        title="t",
        message="m",
    )
    session.add_all([conversation, record, event, notification])
    await session.flush()

    document = document_import(user, conversation_id=conversation.id)
    session.add(document)
    await session.flush()
    doc_item = DocumentImportItem(
        import_id=document.id,
        user_id=user.id,
        position=1,
        item_type=ImportItemType.EXAM,
        confidence=0.9,
    )
    routine = ClassRoutine(
        user_id=user.id, name="Spring", timezone="Asia/Dhaka", source_import_id=document.id
    )
    item = schedule_item(user, source_import_id=document.id, calendar_event_id=event.id)
    session.add_all([doc_item, routine, item])
    await session.flush()
    slot = ClassSlot(
        routine_id=routine.id,
        user_id=user.id,
        weekday=0,
        start_time=time(9, 0),
        end_time=time(10, 30),
        dedupe_key=uuid.uuid4().hex,
    )
    main = task(user, schedule_item_id=item.id, external_record_id=record.id)
    template = task(user, title="Gym", is_template=True, recurrence_rule="FREQ=WEEKLY")
    dependent = task(user, title="Write report")
    session.add_all([slot, main, template, dependent])
    await session.flush()
    instance = task(user, title="Gym", recurrence_parent_id=template.id, occurrence_date=TODAY)
    dependency = TaskDependency(user_id=user.id, task_id=dependent.id, depends_on_task_id=main.id)
    prefs = PlanningPreferences(user_id=user.id)
    reminder_pref = ReminderPreference(
        user_id=user.id, kind=ReminderKind.EXAM, offsets_minutes=[4320, 1440]
    )
    plan = Schedule(user_id=user.id, plan_date=TODAY)
    session.add_all([instance, dependency, prefs, reminder_pref, plan])
    await session.flush()
    block = plan_block(user, plan, task_id=main.id, schedule_item_id=item.id)
    break_block = plan_block(
        user,
        plan,
        kind=PlanBlockKind.BREAK,
        starts_at=FIXED_NOW + timedelta(hours=3),
        ends_at=FIXED_NOW + timedelta(hours=3, minutes=15),
        planned_minutes=15,
        position=2,
    )
    task_reminder = reminder(
        user, ReminderTargetType.TASK, task_id=main.id, notification_id=notification.id
    )
    item_reminder = reminder(
        user, ReminderTargetType.SCHEDULE_ITEM, schedule_item_id=item.id, kind=ReminderKind.EXAM
    )
    slot_reminder = reminder(
        user,
        ReminderTargetType.CLASS_SLOT,
        class_slot_id=slot.id,
        class_occurrence_date=TODAY,
        kind=ReminderKind.CLASS,
    )
    event_reminder = reminder(user, ReminderTargetType.CALENDAR_EVENT, calendar_event_id=event.id)
    custom_reminder = reminder(
        user, ReminderTargetType.CUSTOM, title="Call mom", kind=ReminderKind.CUSTOM
    )
    tick = AutomationTick(
        trigger=AutomationTrigger.PINGER,
        external_execution_id=uuid.uuid4().hex,
        started_at=FIXED_NOW,
    )
    job = AutomationJob(
        user_id=user.id,
        job_type=AutomationJobType.REMINDER_DISPATCH,
        next_run_at=FIXED_NOW,
        priority=10,
    )
    session.add_all(
        [
            block,
            break_block,
            task_reminder,
            item_reminder,
            slot_reminder,
            event_reminder,
            custom_reminder,
            tick,
            job,
        ]
    )
    await session.flush()
    run = AutomationRun(
        job_id=job.id,
        user_id=user.id,
        job_type=job.job_type,
        tick_id=tick.id,
        trigger=AutomationTrigger.PINGER,
        started_at=FIXED_NOW,
    )
    change = ExternalChange(
        user_id=user.id,
        source=ChangeSource.GOOGLE_CALENDAR,
        entity_type="calendar_event",
        entity_key=str(event.id),
        entity_id=event.id,
        change_kind=ChangeKind.UPDATED,
        fingerprint="f" * 64,
        observed_at=FIXED_NOW,
        notification_id=notification.id,
    )
    report = DailyReport(
        user_id=user.id,
        report_date=TODAY,
        plan_id=plan.id,
        timezone="Asia/Dhaka",
        generated_at=FIXED_NOW,
        content={"planned": []},
        notification_id=notification.id,
    )
    session.add_all([run, change, report])
    await session.commit()
    return Graph(
        user=user,
        conversation=conversation,
        record=record,
        event=event,
        notification=notification,
        document=document,
        doc_item=doc_item,
        routine=routine,
        slot=slot,
        item=item,
        task=main,
        template=template,
        instance=instance,
        dependent=dependent,
        dependency=dependency,
        prefs=prefs,
        reminder_pref=reminder_pref,
        plan=plan,
        block=block,
        break_block=break_block,
        task_reminder=task_reminder,
        item_reminder=item_reminder,
        slot_reminder=slot_reminder,
        event_reminder=event_reminder,
        custom_reminder=custom_reminder,
        tick=tick,
        job=job,
        run=run,
        change=change,
        report=report,
    )


async def exists(session: AsyncSession, model: Any, row_id: uuid.UUID) -> bool:
    return (await session.scalar(select(model.id).where(model.id == row_id))) is not None


async def column(session: AsyncSession, model: Any, row_id: uuid.UUID, name: str) -> Any:
    return await session.scalar(select(getattr(model, name)).where(model.id == row_id))


async def expect_integrity_error(
    session: AsyncSession, objs: list[Any], match: str | None = None
) -> None:
    session.add_all(objs)
    with pytest.raises(IntegrityError, match=match):
        await session.commit()
    await session.rollback()


async def raw_update_fails(
    session: AsyncSession, table: str, row_id: uuid.UUID, assignment: str, constraint: str
) -> None:
    statement = text(f"UPDATE {table} SET {assignment} WHERE id = :id").bindparams(  # noqa: S608
        bindparam("id", type_=Uuid())
    )
    with pytest.raises(IntegrityError, match=constraint):
        await session.execute(statement, {"id": row_id})
        await session.commit()
    await session.rollback()


# --- defaults --------------------------------------------------------------------------------


async def test_graph_defaults(db_session: AsyncSession) -> None:
    g = await build_graph(db_session)
    rows: list[Any] = [
        g.document,
        g.doc_item,
        g.routine,
        g.slot,
        g.item,
        g.task,
        g.prefs,
        g.plan,
        g.block,
        g.task_reminder,
        g.tick,
        g.job,
        g.run,
        g.change,
        g.report,
        g.reminder_pref,
        g.event,
    ]
    for obj in rows:
        await db_session.refresh(obj)

    assert g.document.status is DocumentImportStatus.EXTRACTING
    assert g.document.kind_hint is DocumentKindHint.OTHER
    assert g.document.date_order is DateOrder.UNKNOWN
    assert (g.document.revision, g.document.item_count, g.document.ready_count) == (0, 0, 0)
    assert (g.document.ambiguous_count, g.document.duplicate_count) == (0, 0)
    assert g.doc_item.status is ImportItemStatus.NEEDS_CLARIFICATION
    assert g.doc_item.flags == [] and g.doc_item.candidates == [] and g.doc_item.all_day is False
    assert g.routine.status is RoutineStatus.DRAFT
    assert g.slot.slot_type is ClassSlotType.LECTURE
    assert g.item.status is ScheduleItemStatus.TENTATIVE
    assert g.item.source is DataSource.MANUAL
    assert g.item.verification is Verification.USER_STATED
    assert g.item.confidence == 1.0 and g.item.time_known is True and g.item.all_day is False
    assert g.task.kind is TaskKind.TASK and g.task.category is None
    assert (g.task.progress_percent, g.task.spent_minutes, g.task.reschedule_count) == (0, 0, 0)
    assert g.task.is_template is False and g.task.dedupe_key is None
    assert g.prefs.focus_start == time(9, 0) and g.prefs.focus_end == time(21, 0)
    assert g.prefs.breaks == [
        {"start": "13:00", "end": "14:00", "label": "Lunch", "weekdays": [0, 1, 2, 3, 4, 5, 6]}
    ]
    assert g.prefs.weekday_overrides == {} and g.prefs.personal_time == []
    assert g.prefs.monitoring_min_importance is ChangeImportance.NORMAL
    assert g.prefs.morning_briefing_time == time(7, 30)
    assert g.prefs.revision == 0 and g.prefs.max_proactive_per_day == 12
    assert g.reminder_pref.enabled is True and g.reminder_pref.day_offset_time == time(9, 0)
    assert g.plan.revision == 0 and g.plan.needs_regeneration is False
    assert g.plan.overload_minutes == 0 and g.plan.meta == {} and g.plan.timezone is None
    assert g.block.status is PlanBlockStatus.PROPOSED and g.block.source is PlanBlockSource.ENGINE
    assert g.block.pinned is False and g.block.move_count == 0 and g.block.reason_codes == []
    assert g.task_reminder.status is ReminderStatus.SCHEDULED
    assert g.task_reminder.delivery is ReminderDelivery.TELEGRAM
    assert g.task_reminder.origin is ReminderOrigin.USER and g.task_reminder.anchor == "start"
    assert g.tick.status == "running" and g.tick.jobs_claimed == 0
    assert g.tick.budget_exhausted is False
    assert g.job.enabled is True and g.job.consecutive_failures == 0
    assert g.job.prefs_revision == 0 and g.job.last_status is None
    assert g.run.status is AutomationRunStatus.RUNNING and g.run.attempt == 1
    assert g.run.items == 0 and g.run.details == {}
    assert g.change.importance is ChangeImportance.NORMAL
    assert g.change.notify_status is ChangeNotifyStatus.PENDING and g.change.summary == {}
    assert g.report.status is DailyReportStatus.DRAFT and g.report.revision == 0
    assert (g.report.planned_minutes, g.report.incomplete_count) == (0, 0)
    assert (g.event.etag, g.event.organizer_self, g.event.nexus_key) == (None, None, None)


async def test_server_defaults_without_orm(db_session: AsyncSession) -> None:
    """Rows written by plain SQL (or existing rows at upgrade time) get the same defaults."""
    user = await make_user(db_session)
    ids = {name: uuid.uuid4() for name in ("task", "plan", "prefs", "approval")}

    def sql(statement: str) -> Any:
        return text(statement).bindparams(
            *(bindparam(n, type_=Uuid()) for n in ("id", "u") if f":{n}" in statement)
        )

    await db_session.execute(
        sql("INSERT INTO tasks (id, user_id, title) VALUES (:id, :u, 't')"),
        {"id": ids["task"], "u": user.id},
    )
    await db_session.execute(
        sql("INSERT INTO schedules (id, user_id, plan_date) VALUES (:id, :u, '2026-12-22')"),
        {"id": ids["plan"], "u": user.id},
    )
    await db_session.execute(
        sql("INSERT INTO planning_preferences (id, user_id) VALUES (:id, :u)"),
        {"id": ids["prefs"], "u": user.id},
    )
    await db_session.commit()

    loaded_task = await db_session.get(Task, ids["task"])
    assert loaded_task is not None
    assert loaded_task.kind is TaskKind.TASK
    assert (loaded_task.progress_percent, loaded_task.spent_minutes) == (0, 0)
    assert (loaded_task.reschedule_count, loaded_task.is_template) == (0, False)
    loaded_plan = await db_session.get(Schedule, ids["plan"])
    assert loaded_plan is not None
    assert (loaded_plan.revision, loaded_plan.needs_regeneration) == (0, False)
    assert (loaded_plan.overload_minutes, loaded_plan.meta) == (0, {})
    loaded_prefs = await db_session.get(PlanningPreferences, ids["prefs"])
    assert loaded_prefs is not None
    assert loaded_prefs.breaks[0]["label"] == "Lunch"
    assert loaded_prefs.breaks[0]["weekdays"] == [0, 1, 2, 3, 4, 5, 6]
    assert loaded_prefs.quiet_hours_start == time(23, 0)
    assert loaded_prefs.quiet_hours_end == time(7, 0)
    assert loaded_prefs.exam_prep_exclude_exam_day is True
    assert loaded_prefs.daily_report_telegram is False
    assert loaded_prefs.monitoring_min_importance is ChangeImportance.NORMAL


async def test_json_and_new_columns_round_trip(db_session: AsyncSession) -> None:
    g = await build_graph(db_session)
    g.event.etag = '"3384"'
    g.event.organizer_self = True
    g.event.nexus_key = "k" * 64
    approval = ApprovalRequest(
        user_id=g.user.id,
        action="Create event",
        tool_name="create_calendar_event",
        arguments={},
        expires_at=FIXED_NOW + timedelta(hours=1),
        preview={"lines": ["Mon 22 Dec 10:00-11:00 (Asia/Dhaka)"], "etag": None},
    )
    g.doc_item.flags = ["date_order_ambiguous"]
    g.doc_item.candidates = [{"date": "2026-03-04"}, {"date": "2026-04-03"}]
    g.plan.meta = {"warnings": [{"code": "overloaded"}], "hints": []}
    db_session.add(approval)
    await db_session.commit()
    db_session.expunge_all()

    event = await db_session.get(CalendarEvent, g.event.id)
    assert event is not None
    assert (event.etag, event.organizer_self, event.nexus_key) == ('"3384"', True, "k" * 64)
    loaded = await db_session.get(ApprovalRequest, approval.id)
    assert loaded is not None and loaded.preview is not None
    assert loaded.preview["lines"][0].startswith("Mon 22 Dec")
    item = await db_session.get(DocumentImportItem, g.doc_item.id)
    assert item is not None and item.candidates[1] == {"date": "2026-04-03"}
    plan = await db_session.get(Schedule, g.plan.id)
    assert plan is not None and plan.meta["warnings"] == [{"code": "overloaded"}]


async def test_new_enum_values_persist(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    for kind in ("check_in", "daily_report", "conflict", "overdue", "weather", "digest"):
        db_session.add(
            Notification(
                user_id=user.id,
                channel=NotificationChannel.TELEGRAM,
                notification_type=NotificationType(kind),
                title="t",
                message="m",
            )
        )
    for activity in ("document_import", "reminder_delivery", "automation_run", "plan_generation"):
        db_session.add(
            AgentActivity(
                user_id=user.id,
                activity_type=ActivityType(activity),
                agent="system",
                action="x",
                status=AgentActivityStatus.SUCCEEDED,
                summary="s",
            )
        )
    db_session.add(task(user, source=DataSource.DOCUMENT, external_id="dedupe"))
    db_session.add(
        CalendarEvent(
            user_id=user.id,
            title="e",
            starts_at=FIXED_NOW,
            ends_at=FIXED_NOW,
            source=DataSource.DOCUMENT,
        )
    )
    await db_session.commit()
    count = await db_session.scalar(
        select(func.count()).select_from(Notification).where(Notification.user_id == user.id)
    )
    assert count == 6


# --- CHECK constraints -------------------------------------------------------------------------


async def _bad_objects(session: AsyncSession, case: str) -> tuple[list[Any], str]:
    """Build objects violating one CHECK constraint; returns (objects, constraint name)."""
    g = await build_graph(session)
    u = g.user
    later = FIXED_NOW + timedelta(hours=1)
    cases: dict[str, tuple[Callable[[], list[Any]], str]] = {
        "doc_extractor": (
            lambda: [document_import(u, extractor="ocr")],
            "ck_document_imports_extractor_values",
        ),
        "doc_revision": (
            lambda: [document_import(u, revision=-1)],
            "ck_document_imports_revision_non_negative",
        ),
        "item_position": (
            lambda: [
                DocumentImportItem(
                    import_id=g.document.id,
                    user_id=u.id,
                    position=0,
                    item_type=ImportItemType.EXAM,
                    confidence=0.5,
                )
            ],
            "ck_document_import_items_position_positive",
        ),
        "item_weekday": (
            lambda: [
                DocumentImportItem(
                    import_id=g.document.id,
                    user_id=u.id,
                    position=5,
                    item_type=ImportItemType.CLASS_SLOT,
                    confidence=0.5,
                    weekday=7,
                )
            ],
            "ck_document_import_items_weekday_range",
        ),
        "item_confidence": (
            lambda: [
                DocumentImportItem(
                    import_id=g.document.id,
                    user_id=u.id,
                    position=6,
                    item_type=ImportItemType.EXAM,
                    confidence=1.5,
                )
            ],
            "ck_document_import_items_confidence_range",
        ),
        "routine_term": (
            lambda: [
                ClassRoutine(
                    user_id=u.id,
                    name="r",
                    timezone="UTC",
                    term_start=date(2026, 3, 1),
                    term_end=date(2026, 2, 1),
                )
            ],
            "ck_class_routines_term_order",
        ),
        "slot_time": (
            lambda: [
                ClassSlot(
                    routine_id=g.routine.id,
                    user_id=u.id,
                    weekday=1,
                    start_time=time(10, 0),
                    end_time=time(10, 0),
                    dedupe_key="x",
                )
            ],
            "ck_class_slots_time_order",
        ),
        "slot_weekday": (
            lambda: [
                ClassSlot(
                    routine_id=g.routine.id,
                    user_id=u.id,
                    weekday=-1,
                    start_time=time(10, 0),
                    end_time=time(11, 0),
                    dedupe_key="y",
                )
            ],
            "ck_class_slots_weekday_range",
        ),
        "item_time_order": (
            lambda: [schedule_item(u, ends_at=FIXED_NOW, starts_at=later)],
            "ck_schedule_items_time_order",
        ),
        "item_unknown_time": (
            lambda: [schedule_item(u, time_known=False)],
            "ck_schedule_items_unknown_time_has_no_end",
        ),
        "schedule_item_confidence": (
            lambda: [schedule_item(u, confidence=-0.1)],
            "ck_schedule_items_confidence_range",
        ),
        "task_progress": (
            lambda: [task(u, progress_percent=101)],
            "ck_tasks_progress_percent_range",
        ),
        "task_spent": (lambda: [task(u, spent_minutes=-1)], "ck_tasks_spent_minutes_non_negative"),
        "task_reschedule": (
            lambda: [task(u, reschedule_count=-1)],
            "ck_tasks_reschedule_count_non_negative",
        ),
        "task_template": (lambda: [task(u, is_template=True)], "ck_tasks_template_has_rule"),
        "dependency_self": (
            lambda: [TaskDependency(user_id=u.id, task_id=g.task.id, depends_on_task_id=g.task.id)],
            "ck_task_dependencies_not_self",
        ),
        "plan_revision": (
            lambda: [Schedule(user_id=u.id, plan_date=TODAY + timedelta(days=1), revision=-1)],
            "ck_schedules_revision_non_negative",
        ),
        "plan_capacity": (
            lambda: [
                Schedule(
                    user_id=u.id,
                    plan_date=TODAY + timedelta(days=2),
                    capacity_override_minutes=1441,
                )
            ],
            "ck_schedules_capacity_override_range",
        ),
        "block_time": (
            lambda: [
                plan_block(u, g.plan, task_id=g.task.id, ends_at=FIXED_NOW + timedelta(hours=2))
            ],
            "ck_plan_blocks_time_order",
        ),
        "block_task_required": (
            lambda: [plan_block(u, g.plan, kind=PlanBlockKind.TASK, task_id=None)],
            "ck_plan_blocks_task_required",
        ),
        "block_minutes": (
            lambda: [plan_block(u, g.plan, task_id=g.task.id, planned_minutes=-5)],
            "ck_plan_blocks_planned_minutes_non_negative",
        ),
        "block_moves": (
            lambda: [plan_block(u, g.plan, task_id=g.task.id, move_count=-1)],
            "ck_plan_blocks_move_count_non_negative",
        ),
        "block_actual": (
            lambda: [plan_block(u, g.plan, task_id=g.task.id, actual_minutes=-1)],
            "ck_plan_blocks_actual_minutes_non_negative",
        ),
        "reminder_offset": (
            lambda: [reminder(u, ReminderTargetType.TASK, task_id=g.task.id, offset_minutes=40321)],
            "ck_reminders_offset_minutes_range",
        ),
        "reminder_anchor": (
            lambda: [reminder(u, ReminderTargetType.TASK, task_id=g.task.id, anchor="end")],
            "ck_reminders_anchor_values",
        ),
        "reminder_missing_target": (
            lambda: [reminder(u, ReminderTargetType.TASK)],
            "ck_reminders_target_matches_type",
        ),
        "reminder_wrong_target": (
            lambda: [reminder(u, ReminderTargetType.SCHEDULE_ITEM, task_id=g.task.id)],
            "ck_reminders_target_matches_type",
        ),
        "reminder_two_targets": (
            lambda: [
                reminder(u, ReminderTargetType.TASK, task_id=g.task.id, schedule_item_id=g.item.id)
            ],
            "ck_reminders_target_matches_type",
        ),
        "reminder_custom_without_title": (
            lambda: [reminder(u, ReminderTargetType.CUSTOM)],
            "ck_reminders_target_matches_type",
        ),
        "reminder_custom_with_target": (
            lambda: [reminder(u, ReminderTargetType.CUSTOM, title="x", task_id=g.task.id)],
            "ck_reminders_target_matches_type",
        ),
        "tick_status": (
            lambda: [
                AutomationTick(
                    trigger=AutomationTrigger.MANUAL, started_at=FIXED_NOW, status="exploded"
                )
            ],
            "ck_automation_ticks_status_values",
        ),
        "job_failures": (
            lambda: [
                AutomationJob(
                    user_id=u.id,
                    job_type=AutomationJobType.MONITOR,
                    next_run_at=FIXED_NOW,
                    priority=50,
                    consecutive_failures=-1,
                )
            ],
            "ck_automation_jobs_consecutive_failures_non_negative",
        ),
        "run_attempt": (
            lambda: [
                AutomationRun(
                    job_id=g.job.id,
                    user_id=u.id,
                    job_type=g.job.job_type,
                    trigger=AutomationTrigger.MANUAL,
                    started_at=FIXED_NOW,
                    attempt=0,
                )
            ],
            "ck_automation_runs_attempt_positive",
        ),
        "run_items": (
            lambda: [
                AutomationRun(
                    job_id=g.job.id,
                    user_id=u.id,
                    job_type=g.job.job_type,
                    trigger=AutomationTrigger.MANUAL,
                    started_at=FIXED_NOW,
                    items=-1,
                )
            ],
            "ck_automation_runs_items_non_negative",
        ),
        "report_counts": (
            lambda: [
                DailyReport(
                    user_id=u.id,
                    report_date=TODAY + timedelta(days=1),
                    timezone="UTC",
                    generated_at=FIXED_NOW,
                    content={},
                    completed_count=-1,
                )
            ],
            "ck_daily_reports_counts_non_negative",
        ),
    }
    build, name = cases[case]
    return build(), name


CHECK_CASES = [
    "doc_extractor",
    "doc_revision",
    "item_position",
    "item_weekday",
    "item_confidence",
    "routine_term",
    "slot_time",
    "slot_weekday",
    "item_time_order",
    "item_unknown_time",
    "schedule_item_confidence",
    "task_progress",
    "task_spent",
    "task_reschedule",
    "task_template",
    "dependency_self",
    "plan_revision",
    "plan_capacity",
    "block_time",
    "block_task_required",
    "block_minutes",
    "block_moves",
    "block_actual",
    "reminder_offset",
    "reminder_anchor",
    "reminder_missing_target",
    "reminder_wrong_target",
    "reminder_two_targets",
    "reminder_custom_without_title",
    "reminder_custom_with_target",
    "tick_status",
    "job_failures",
    "run_attempt",
    "run_items",
    "report_counts",
]


@pytest.mark.parametrize("case", CHECK_CASES)
async def test_check_constraint_rejects(db_session: AsyncSession, case: str) -> None:
    objs, constraint = await _bad_objects(db_session, case)
    await expect_integrity_error(db_session, objs, match=constraint)


# (field, range) of planning_preferences numeric CHECKs: (bad low, bad high, constraint).
PREFERENCE_RANGES = [
    ("buffer_minutes", -1, 61, "buffer_minutes_range"),
    ("break_minutes", 4, 61, "break_minutes_range"),
    ("max_continuous_focus_minutes", 29, 241, "max_continuous_focus_range"),
    ("min_block_minutes", 14, 121, "min_block_minutes_range"),
    ("max_focus_minutes_per_day", 59, 721, "max_focus_per_day_range"),
    ("max_task_minutes_per_day", 14, 721, "max_task_per_day_range"),
    ("max_utilization_percent", 29, 101, "max_utilization_range"),
    ("planning_horizon_days", 0, 15, "horizon_range"),
    ("default_task_minutes", 4, 721, "default_task_minutes_range"),
    ("exam_prep_default_minutes", 14, 6001, "exam_prep_minutes_range"),
    ("exam_prep_lead_days", 0, 22, "exam_prep_lead_days_range"),
    ("max_proactive_per_day", -1, 51, "max_proactive_range"),
    ("revision", -1, None, "revision_non_negative"),
]


@pytest.mark.parametrize(("field", "low", "high", "constraint"), PREFERENCE_RANGES)
async def test_planning_preference_ranges(
    db_session: AsyncSession, field: str, low: int, high: int | None, constraint: str
) -> None:
    for bad in (low, high):
        if bad is None:
            continue
        user = await make_user(db_session)
        await expect_integrity_error(
            db_session,
            # max_block 240 keeps max_block >= min_block for the min_block cases.
            [PlanningPreferences(user_id=user.id, **{"max_block_minutes": 240, field: bad})],
            match=f"ck_planning_preferences_{constraint}",
        )


async def test_planning_preference_window_and_block_order(db_session: AsyncSession) -> None:
    user_id = (await make_user(db_session)).id
    await expect_integrity_error(
        db_session,
        [PlanningPreferences(user_id=user_id, focus_start=time(18), focus_end=time(9))],
        match="ck_planning_preferences_focus_window_order",
    )
    await expect_integrity_error(
        db_session,
        [PlanningPreferences(user_id=user_id, min_block_minutes=60, max_block_minutes=45)],
        match="ck_planning_preferences_max_block_minutes_range",
    )
    # Quiet hours may cross midnight.
    db_session.add(
        PlanningPreferences(
            user_id=user_id, quiet_hours_start=time(22), quiet_hours_end=time(6, 30)
        )
    )
    await db_session.commit()


async def test_valid_edge_values_accepted(db_session: AsyncSession) -> None:
    g = await build_graph(db_session)
    u = g.user
    db_session.add_all(
        [
            # Touching times and an unknown-time item without end are fine.
            schedule_item(u, ends_at=FIXED_NOW + timedelta(days=3)),
            schedule_item(u, time_known=False, ends_at=None),
            task(u, progress_percent=100, is_template=True, recurrence_rule="FREQ=DAILY"),
            reminder(u, ReminderTargetType.TASK, task_id=g.task.id, offset_minutes=40320),
            reminder(u, ReminderTargetType.TASK, task_id=g.task.id, offset_minutes=0),
            Schedule(
                user_id=u.id, plan_date=TODAY + timedelta(days=1), capacity_override_minutes=0
            ),
            document_import(u, extractor="text+vision"),
            AutomationTick(trigger=AutomationTrigger.MANUAL, started_at=FIXED_NOW),
        ]
    )
    await db_session.commit()


# Enum columns: an unknown value is rejected by the VARCHAR + CHECK constraint.
ENUM_CHECKS = [
    ("document_imports", "document", "status", "ck_document_imports_document_import_status"),
    ("document_imports", "document", "kind_hint", "ck_document_imports_document_kind_hint"),
    ("document_imports", "document", "date_order", "ck_document_imports_date_order"),
    ("document_import_items", "doc_item", "item_type", "ck_document_import_items_import_item_type"),
    ("document_import_items", "doc_item", "status", "ck_document_import_items_import_item_status"),
    ("class_routines", "routine", "status", "ck_class_routines_routine_status"),
    ("class_slots", "slot", "slot_type", "ck_class_slots_class_slot_type"),
    ("schedule_items", "item", "kind", "ck_schedule_items_schedule_item_kind"),
    ("schedule_items", "item", "status", "ck_schedule_items_schedule_item_status"),
    ("schedule_items", "item", "source", "ck_schedule_items_schedule_item_source"),
    ("schedule_items", "item", "verification", "ck_schedule_items_item_verification"),
    ("tasks", "task", "kind", "ck_tasks_task_kind"),
    ("tasks", "task", "category", "ck_tasks_task_category"),
    (
        "planning_preferences",
        "prefs",
        "monitoring_min_importance",
        "ck_planning_preferences_monitoring_min_importance",
    ),
    ("reminder_preferences", "reminder_pref", "kind", "ck_reminder_preferences_reminder_kind"),
    ("plan_blocks", "block", "kind", "ck_plan_blocks_plan_block_kind"),
    ("plan_blocks", "block", "status", "ck_plan_blocks_plan_block_status"),
    ("plan_blocks", "block", "source", "ck_plan_blocks_plan_block_source"),
    ("reminders", "task_reminder", "kind", "ck_reminders_reminder_kind"),
    ("reminders", "task_reminder", "origin", "ck_reminders_reminder_origin"),
    ("reminders", "task_reminder", "delivery", "ck_reminders_reminder_delivery"),
    ("reminders", "task_reminder", "status", "ck_reminders_reminder_status"),
    # Also breaks the target CHECK; PostgreSQL reports whichever it evaluates first.
    (
        "reminders",
        "task_reminder",
        "target_type",
        "ck_reminders_(reminder_target_type|target_matches_type)",
    ),
    ("automation_ticks", "tick", "trigger", "ck_automation_ticks_automation_trigger"),
    ("automation_jobs", "job", "job_type", "ck_automation_jobs_automation_job_type"),
    ("automation_jobs", "job", "last_status", "ck_automation_jobs_automation_last_status"),
    ("automation_runs", "run", "job_type", "ck_automation_runs_automation_job_type"),
    ("automation_runs", "run", "status", "ck_automation_runs_automation_run_status"),
    ("automation_runs", "run", "trigger", "ck_automation_runs_automation_trigger"),
    ("external_changes", "change", "source", "ck_external_changes_change_source"),
    ("external_changes", "change", "change_kind", "ck_external_changes_change_kind"),
    ("external_changes", "change", "importance", "ck_external_changes_change_importance"),
    ("external_changes", "change", "notify_status", "ck_external_changes_change_notify_status"),
    ("daily_reports", "report", "status", "ck_daily_reports_daily_report_status"),
    ("notifications", "notification", "notification_type", "ck_notifications_notification_type"),
    ("tasks", "task", "source", "ck_tasks_task_source"),
    ("calendar_events", "event", "source", "ck_calendar_events_calendar_event_source"),
]


@pytest.mark.parametrize(("table", "attr", "column_name", "constraint"), ENUM_CHECKS)
async def test_enum_check_rejects_unknown_value(
    db_session: AsyncSession, table: str, attr: str, column_name: str, constraint: str
) -> None:
    g = await build_graph(db_session)
    row_id = getattr(g, attr).id
    await raw_update_fails(db_session, table, row_id, f"{column_name} = 'bogus'", constraint)


# --- unique keys -------------------------------------------------------------------------------


async def _duplicates(session: AsyncSession, case: str) -> list[Any]:
    g = await build_graph(session)
    u = g.user
    builders: dict[str, Callable[[], list[Any]]] = {
        "task_dedupe": lambda: [task(u, dedupe_key="d"), task(u, dedupe_key="d")],
        "task_occurrence": lambda: [
            task(u, recurrence_parent_id=g.template.id, occurrence_date=TODAY)
        ],
        "document_hash": lambda: [document_import(u, content_sha256=g.document.content_sha256)],
        "document_item_position": lambda: [
            DocumentImportItem(
                import_id=g.document.id,
                user_id=u.id,
                position=1,
                item_type=ImportItemType.OTHER,
                confidence=1,
            )
        ],
        "slot_dedupe": lambda: [
            ClassSlot(
                routine_id=g.routine.id,
                user_id=u.id,
                weekday=2,
                start_time=time(8),
                end_time=time(9),
                dedupe_key=g.slot.dedupe_key,
            )
        ],
        "item_dedupe": lambda: [schedule_item(u, dedupe_key=g.item.dedupe_key)],
        "dependency": lambda: [
            TaskDependency(user_id=u.id, task_id=g.dependent.id, depends_on_task_id=g.task.id)
        ],
        "planning_preferences": lambda: [PlanningPreferences(user_id=u.id)],
        "reminder_preference": lambda: [ReminderPreference(user_id=u.id, kind=ReminderKind.EXAM)],
        "plan_block": lambda: [plan_block(u, g.plan, task_id=g.task.id, position=9)],
        "plan_date": lambda: [Schedule(user_id=u.id, plan_date=TODAY)],
        "reminder_dedupe": lambda: [
            reminder(
                u, ReminderTargetType.TASK, task_id=g.task.id, dedupe_key=g.task_reminder.dedupe_key
            )
        ],
        "tick_execution": lambda: [
            AutomationTick(
                trigger=AutomationTrigger.PINGER,
                external_execution_id=g.tick.external_execution_id,
                started_at=FIXED_NOW,
            )
        ],
        "job_type": lambda: [
            AutomationJob(
                user_id=u.id,
                job_type=AutomationJobType.REMINDER_DISPATCH,
                next_run_at=FIXED_NOW,
                priority=10,
            )
        ],
        "change": lambda: [
            ExternalChange(
                user_id=u.id,
                source=ChangeSource.GOOGLE_CALENDAR,
                entity_type="calendar_event",
                entity_key=g.change.entity_key,
                change_kind=ChangeKind.UPDATED,
                fingerprint=g.change.fingerprint,
                observed_at=FIXED_NOW,
            )
        ],
        "report_date": lambda: [
            DailyReport(
                user_id=u.id,
                report_date=TODAY,
                timezone="UTC",
                generated_at=FIXED_NOW,
                content={},
            )
        ],
    }
    return builders[case]()


UNIQUE_CASES = [
    "task_dedupe",
    "task_occurrence",
    "document_hash",
    "document_item_position",
    "slot_dedupe",
    "item_dedupe",
    "dependency",
    "planning_preferences",
    "reminder_preference",
    "plan_block",
    "plan_date",
    "reminder_dedupe",
    "tick_execution",
    "job_type",
    "change",
    "report_date",
]


@pytest.mark.parametrize("case", UNIQUE_CASES)
async def test_unique_key_rejects_duplicate(db_session: AsyncSession, case: str) -> None:
    objs = await _duplicates(db_session, case)
    await expect_integrity_error(db_session, objs)


async def test_unique_keys_are_scoped_and_allow_nulls(db_session: AsyncSession) -> None:
    g = await build_graph(db_session)
    other = await build_graph(db_session)
    u = g.user
    db_session.add_all(
        [
            # NULL dedupe keys / occurrence data never collide.
            task(u),
            task(u),
            task(u, recurrence_parent_id=g.template.id, occurrence_date=None),
            task(u, recurrence_parent_id=g.template.id, occurrence_date=None),
            # Same keys for another user, routine or plan are fine.
            schedule_item(other.user, dedupe_key=g.item.dedupe_key),
            document_import(other.user, content_sha256=g.document.content_sha256),
            reminder(
                other.user,
                ReminderTargetType.TASK,
                task_id=other.task.id,
                dedupe_key=g.task_reminder.dedupe_key,
            ),
            ExternalChange(
                user_id=other.user.id,
                source=ChangeSource.GOOGLE_CALENDAR,
                entity_type="calendar_event",
                entity_key=g.change.entity_key,
                change_kind=ChangeKind.UPDATED,
                fingerprint=g.change.fingerprint,
                observed_at=FIXED_NOW,
            ),
            # A different fingerprint or kind of the same entity is a new change.
            ExternalChange(
                user_id=u.id,
                source=ChangeSource.GOOGLE_CALENDAR,
                entity_type="calendar_event",
                entity_key=g.change.entity_key,
                change_kind=ChangeKind.CANCELLED,
                fingerprint=g.change.fingerprint,
                observed_at=FIXED_NOW,
            ),
            # Ticks without an execution id (pinger, cron) never collide.
            AutomationTick(trigger=AutomationTrigger.PINGER, started_at=FIXED_NOW),
            AutomationTick(trigger=AutomationTrigger.PINGER, started_at=FIXED_NOW),
            # The same execution id under another trigger is a different delivery.
            AutomationTick(
                trigger=AutomationTrigger.VERCEL_SCHEDULE,
                external_execution_id=g.tick.external_execution_id,
                started_at=FIXED_NOW,
            ),
            # Two break blocks (task_id NULL) never collide.
            plan_block(
                u,
                g.plan,
                kind=PlanBlockKind.BREAK,
                starts_at=g.break_block.starts_at,
                ends_at=g.break_block.ends_at,
                planned_minutes=15,
                position=3,
            ),
        ]
    )
    await db_session.commit()


# --- ON DELETE rules ---------------------------------------------------------------------------


async def _delete(session: AsyncSession, model: Any, row_id: uuid.UUID) -> None:
    """Database-level delete (no ORM cascade), so the FK rules themselves are tested."""
    await session.execute(delete(model).where(model.id == row_id))
    await session.commit()


async def test_delete_schedule_item(db_session: AsyncSession) -> None:
    g = await build_graph(db_session)
    await _delete(db_session, ScheduleItem, g.item.id)
    assert await column(db_session, Task, g.task.id, "schedule_item_id") is None
    assert await column(db_session, PlanBlock, g.block.id, "schedule_item_id") is None
    assert not await exists(db_session, Reminder, g.item_reminder.id)
    assert await exists(db_session, Reminder, g.task_reminder.id)


async def test_delete_calendar_event(db_session: AsyncSession) -> None:
    g = await build_graph(db_session)
    await _delete(db_session, CalendarEvent, g.event.id)
    assert await exists(db_session, ScheduleItem, g.item.id)
    assert await column(db_session, ScheduleItem, g.item.id, "calendar_event_id") is None
    assert not await exists(db_session, Reminder, g.event_reminder.id)
    # entity_id is polymorphic (no FK): the observed change stays.
    assert await exists(db_session, ExternalChange, g.change.id)


async def test_delete_document_import(db_session: AsyncSession) -> None:
    g = await build_graph(db_session)
    await _delete(db_session, DocumentImport, g.document.id)
    assert not await exists(db_session, DocumentImportItem, g.doc_item.id)
    assert await column(db_session, ClassRoutine, g.routine.id, "source_import_id") is None
    assert await column(db_session, ScheduleItem, g.item.id, "source_import_id") is None


async def test_delete_conversation_keeps_document_import(db_session: AsyncSession) -> None:
    g = await build_graph(db_session)
    await _delete(db_session, Conversation, g.conversation.id)
    assert await column(db_session, DocumentImport, g.document.id, "conversation_id") is None


async def test_delete_routine_cascades_slots_and_their_reminders(db_session: AsyncSession) -> None:
    g = await build_graph(db_session)
    await _delete(db_session, ClassRoutine, g.routine.id)
    assert not await exists(db_session, ClassSlot, g.slot.id)
    assert not await exists(db_session, Reminder, g.slot_reminder.id)


async def test_delete_task(db_session: AsyncSession) -> None:
    g = await build_graph(db_session)
    await _delete(db_session, Task, g.task.id)
    assert not await exists(db_session, TaskDependency, g.dependency.id)
    assert await exists(db_session, Task, g.dependent.id)
    assert not await exists(db_session, PlanBlock, g.block.id)
    assert await exists(db_session, PlanBlock, g.break_block.id)
    assert not await exists(db_session, Reminder, g.task_reminder.id)


async def test_delete_dependent_task_removes_dependency(db_session: AsyncSession) -> None:
    g = await build_graph(db_session)
    await _delete(db_session, Task, g.dependent.id)
    assert not await exists(db_session, TaskDependency, g.dependency.id)
    assert await exists(db_session, Task, g.task.id)


async def test_delete_recurrence_template_keeps_instances(db_session: AsyncSession) -> None:
    g = await build_graph(db_session)
    await _delete(db_session, Task, g.template.id)
    assert await exists(db_session, Task, g.instance.id)
    assert await column(db_session, Task, g.instance.id, "recurrence_parent_id") is None


async def test_delete_external_record(db_session: AsyncSession) -> None:
    g = await build_graph(db_session)
    await _delete(db_session, ExternalRecord, g.record.id)
    assert await exists(db_session, Task, g.task.id)
    assert await column(db_session, Task, g.task.id, "external_record_id") is None


async def test_delete_notification(db_session: AsyncSession) -> None:
    g = await build_graph(db_session)
    await _delete(db_session, Notification, g.notification.id)
    assert await column(db_session, Reminder, g.task_reminder.id, "notification_id") is None
    assert await column(db_session, ExternalChange, g.change.id, "notification_id") is None
    assert await column(db_session, DailyReport, g.report.id, "notification_id") is None


async def test_delete_plan(db_session: AsyncSession) -> None:
    g = await build_graph(db_session)
    await _delete(db_session, Schedule, g.plan.id)
    assert not await exists(db_session, PlanBlock, g.block.id)
    assert not await exists(db_session, PlanBlock, g.break_block.id)
    assert await exists(db_session, DailyReport, g.report.id)
    assert await column(db_session, DailyReport, g.report.id, "plan_id") is None


async def test_delete_class_slot_cascades_reminder(db_session: AsyncSession) -> None:
    g = await build_graph(db_session)
    await _delete(db_session, ClassSlot, g.slot.id)
    assert not await exists(db_session, Reminder, g.slot_reminder.id)
    assert await exists(db_session, ClassRoutine, g.routine.id)


async def test_delete_tick_and_job(db_session: AsyncSession) -> None:
    g = await build_graph(db_session)
    await _delete(db_session, AutomationTick, g.tick.id)
    assert await exists(db_session, AutomationRun, g.run.id)
    assert await column(db_session, AutomationRun, g.run.id, "tick_id") is None
    await _delete(db_session, AutomationJob, g.job.id)
    assert not await exists(db_session, AutomationRun, g.run.id)


USER_OWNED: list[Any] = [
    DocumentImport,
    DocumentImportItem,
    ClassRoutine,
    ClassSlot,
    ScheduleItem,
    Task,
    TaskDependency,
    PlanningPreferences,
    ReminderPreference,
    Schedule,
    PlanBlock,
    Reminder,
    AutomationJob,
    AutomationRun,
    ExternalChange,
    DailyReport,
]


async def test_delete_user_removes_every_owned_row(db_session: AsyncSession) -> None:
    g = await build_graph(db_session)
    other = await build_graph(db_session)
    await _delete(db_session, User, g.user.id)
    for model in USER_OWNED:
        mine = await db_session.scalar(
            select(func.count()).select_from(model).where(model.user_id == g.user.id)
        )
        theirs = await db_session.scalar(
            select(func.count()).select_from(model).where(model.user_id == other.user.id)
        )
        assert mine == 0, model.__tablename__
        assert theirs, model.__tablename__
    # Ticks are a system ledger, not user data.
    assert await exists(db_session, AutomationTick, g.tick.id)


# --- mark_plans_dirty ---------------------------------------------------------------------------


async def test_mark_plans_dirty(db_session: AsyncSession) -> None:
    g = await build_graph(db_session)
    other = await build_graph(db_session)
    yesterday = Schedule(user_id=g.user.id, plan_date=TODAY - timedelta(days=1))
    old = Schedule(user_id=g.user.id, plan_date=TODAY - timedelta(days=5))
    tomorrow = Schedule(user_id=g.user.id, plan_date=TODAY + timedelta(days=1))
    db_session.add_all([yesterday, old, tomorrow])
    await db_session.commit()

    await mark_plans_dirty(db_session, g.user.id, from_day=TODAY, now=FIXED_NOW)
    await db_session.commit()
    assert await column(db_session, Schedule, g.plan.id, "needs_regeneration") is True
    assert await column(db_session, Schedule, tomorrow.id, "needs_regeneration") is True
    assert await column(db_session, Schedule, yesterday.id, "needs_regeneration") is False
    assert await column(db_session, Schedule, other.plan.id, "needs_regeneration") is False
    first = await column(db_session, Schedule, g.plan.id, "dirty_since")
    assert first is not None

    # dirty_since keeps the first time; from_day=None covers "today" in every timezone.
    later = FIXED_NOW + timedelta(minutes=7)
    await mark_plans_dirty(db_session, g.user.id, from_day=None, now=later)
    await db_session.commit()
    assert await column(db_session, Schedule, g.plan.id, "dirty_since") == first
    assert await column(db_session, Schedule, yesterday.id, "needs_regeneration") is True
    assert await column(db_session, Schedule, old.id, "needs_regeneration") is False

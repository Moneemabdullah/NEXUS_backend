"""phase6 planning automation

Phase 6: schedule items, class routines, document imports, task planning columns and
dependencies, planning preferences, plan blocks, reminders, durable automation (jobs, runs,
ticks), observed external changes and daily reports. Adds the new enum values to the
existing CHECK constraints.

Revision ID: 3c87e5412575
Revises: 771c97982c18
Create Date: 2026-12-23 00:43:35.372220

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "3c87e5412575"
down_revision: str | Sequence[str] | None = "771c97982c18"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# CHECK constraints of non-native enums that gain values. Interpolated values are module
# constants, never user input.
_NOTIFICATION_TYPES_OLD = (
    "test",
    "system",
    "reminder",
    "task",
    "schedule",
    "briefing",
    "agent_result",
    "approval_request",
    "approval_result",
    "assignment",
    "email",
    "deadline",
    "calendar_change",
)
_NOTIFICATION_TYPES_ADDED = (
    "check_in",
    "daily_report",
    "conflict",
    "overdue",
    "weather",
    "digest",
)
_ACTIVITY_TYPES_OLD = (
    "chat_turn",
    "tool_execution",
    "approval_request",
    "approval_resolution",
)
_ACTIVITY_TYPES_ADDED = (
    "document_import",
    "reminder_delivery",
    "automation_run",
    "plan_generation",
)
_SOURCES_OLD = (
    "manual",
    "agent",
    "gmail",
    "google_classroom",
    "google_calendar",
    "github",
    "telegram",
    "notion",
)
_SOURCES_ADDED = ("document",)
# (table, CHECK name, column) of every column that stores a DataSource.
_SOURCE_CHECKS = (
    ("tasks", "task_source", "source"),
    ("projects", "project_source", "source"),
    ("calendar_events", "calendar_event_source", "source"),
    ("external_records", "external_record_source", "source"),
    ("extracted_deadlines", "deadline_source", "source"),
)


def _in_list(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _replace_check(table: str, name: str, column: str, values: tuple[str, ...]) -> None:
    op.drop_constraint(op.f(f"ck_{table}_{name}"), table, type_="check")
    op.create_check_constraint(op.f(f"ck_{table}_{name}"), table, _in_list(column, values))


def _swap_checks(*, upgrade: bool) -> None:
    notification_types = _NOTIFICATION_TYPES_OLD + (_NOTIFICATION_TYPES_ADDED if upgrade else ())
    activity_types = _ACTIVITY_TYPES_OLD + (_ACTIVITY_TYPES_ADDED if upgrade else ())
    sources = _SOURCES_OLD + (_SOURCES_ADDED if upgrade else ())
    _replace_check("notifications", "notification_type", "notification_type", notification_types)
    _replace_check("agent_activities", "activity_type", "activity_type", activity_types)
    for table, name, column in _SOURCE_CHECKS:
        _replace_check(table, name, column, sources)


def upgrade() -> None:
    """Upgrade schema."""
    # --- document_imports ---
    op.create_table(
        "document_imports",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=True),
        sa.Column("telegram_file_unique_id", sa.String(length=128), nullable=True),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("mime_type", sa.String(length=100), nullable=False),
        sa.Column("file_name", sa.String(length=200), nullable=True),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("page_count", sa.Integer(), nullable=True),
        sa.Column(
            "kind_hint",
            sa.Enum(
                "exam_routine",
                "class_routine",
                "assignments",
                "work_schedule",
                "other",
                name="document_kind_hint",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="other",
            nullable=False,
        ),
        sa.Column(
            "date_order",
            sa.Enum(
                "dmy",
                "mdy",
                "unknown",
                name="date_order",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="unknown",
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Enum(
                "extracting",
                "ready",
                "needs_clarification",
                "importing",
                "imported",
                "partially_imported",
                "failed",
                "discarded",
                "expired",
                name="document_import_status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="extracting",
            nullable=False,
        ),
        sa.Column("revision", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("extractor", sa.String(length=16), nullable=True),
        sa.Column("model", sa.String(length=100), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("item_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("ready_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("ambiguous_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("duplicate_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("imported_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "extractor IS NULL OR extractor IN ('text', 'vision', 'text+vision')",
            name=op.f("ck_document_imports_extractor_values"),
        ),
        sa.CheckConstraint("revision >= 0", name=op.f("ck_document_imports_revision_non_negative")),
        sa.ForeignKeyConstraint(
            ["conversation_id"],
            ["conversations.id"],
            name=op.f("fk_document_imports_conversation_id_conversations"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_document_imports_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_document_imports")),
        sa.UniqueConstraint(
            "user_id", "content_sha256", name=op.f("uq_document_imports_user_id_content_sha256")
        ),
    )
    op.create_index(
        op.f("ix_document_imports_conversation_id"),
        "document_imports",
        ["conversation_id"],
        unique=False,
    )
    op.create_index(
        "ix_document_imports_user_id_created_at",
        "document_imports",
        ["user_id", "created_at"],
        unique=False,
    )
    # --- document_import_items ---
    op.create_table(
        "document_import_items",
        sa.Column("import_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column(
            "item_type",
            sa.Enum(
                "exam",
                "class_slot",
                "assignment",
                "event",
                "work_shift",
                "other",
                name="import_item_type",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("title", sa.String(length=200), nullable=True),
        sa.Column("course_code", sa.String(length=32), nullable=True),
        sa.Column("course_name", sa.String(length=200), nullable=True),
        sa.Column("date", sa.Date(), nullable=True),
        sa.Column("weekday", sa.SmallInteger(), nullable=True),
        sa.Column("start_time", sa.Time(), nullable=True),
        sa.Column("end_time", sa.Time(), nullable=True),
        sa.Column("all_day", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("location", sa.String(length=120), nullable=True),
        sa.Column("section", sa.String(length=32), nullable=True),
        sa.Column("date_text", sa.String(length=40), nullable=True),
        sa.Column(
            "flags",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            server_default=sa.text("'[]'"),
            nullable=False,
        ),
        sa.Column(
            "candidates",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            server_default=sa.text("'[]'"),
            nullable=False,
        ),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "needs_clarification",
                "ready",
                "duplicate",
                "changed",
                "skipped",
                "imported",
                "failed",
                name="import_item_status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="needs_clarification",
            nullable=False,
        ),
        sa.Column("dedupe_key", sa.String(length=64), nullable=True),
        sa.Column("match_ref", sa.String(length=80), nullable=True),
        sa.Column("result_ref", sa.String(length=80), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "confidence >= 0 AND confidence <= 1",
            name=op.f("ck_document_import_items_confidence_range"),
        ),
        sa.CheckConstraint(
            "position >= 1", name=op.f("ck_document_import_items_position_positive")
        ),
        sa.CheckConstraint(
            "weekday IS NULL OR weekday BETWEEN 0 AND 6",
            name=op.f("ck_document_import_items_weekday_range"),
        ),
        sa.ForeignKeyConstraint(
            ["import_id"],
            ["document_imports.id"],
            name=op.f("fk_document_import_items_import_id_document_imports"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_document_import_items_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_document_import_items")),
        sa.UniqueConstraint(
            "import_id", "position", name=op.f("uq_document_import_items_import_id_position")
        ),
    )
    op.create_index(
        op.f("ix_document_import_items_user_id"), "document_import_items", ["user_id"], unique=False
    )
    # --- class_routines ---
    op.create_table(
        "class_routines",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("term_start", sa.Date(), nullable=True),
        sa.Column("term_end", sa.Date(), nullable=True),
        sa.Column("timezone", sa.String(length=64), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "draft",
                "active",
                "superseded",
                "archived",
                name="routine_status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="draft",
            nullable=False,
        ),
        sa.Column("source_import_id", sa.Uuid(), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "term_start IS NULL OR term_end IS NULL OR term_end >= term_start",
            name=op.f("ck_class_routines_term_order"),
        ),
        sa.ForeignKeyConstraint(
            ["source_import_id"],
            ["document_imports.id"],
            name=op.f("fk_class_routines_source_import_id_document_imports"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_class_routines_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_class_routines")),
    )
    op.create_index(
        op.f("ix_class_routines_source_import_id"),
        "class_routines",
        ["source_import_id"],
        unique=False,
    )
    op.create_index(
        "ix_class_routines_user_id_status", "class_routines", ["user_id", "status"], unique=False
    )
    # --- class_slots ---
    op.create_table(
        "class_slots",
        sa.Column("routine_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("weekday", sa.SmallInteger(), nullable=False),
        sa.Column("start_time", sa.Time(), nullable=False),
        sa.Column("end_time", sa.Time(), nullable=False),
        sa.Column("course_code", sa.String(length=32), nullable=True),
        sa.Column("course_name", sa.String(length=200), nullable=True),
        sa.Column("section", sa.String(length=32), nullable=True),
        sa.Column("room", sa.String(length=120), nullable=True),
        sa.Column(
            "slot_type",
            sa.Enum(
                "lecture",
                "lab",
                "tutorial",
                "other",
                name="class_slot_type",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="lecture",
            nullable=False,
        ),
        sa.Column("dedupe_key", sa.String(length=64), nullable=False),
        sa.Column("google_event_id", sa.String(length=255), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("end_time > start_time", name=op.f("ck_class_slots_time_order")),
        sa.CheckConstraint("weekday BETWEEN 0 AND 6", name=op.f("ck_class_slots_weekday_range")),
        sa.ForeignKeyConstraint(
            ["routine_id"],
            ["class_routines.id"],
            name=op.f("fk_class_slots_routine_id_class_routines"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_class_slots_user_id_users"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_class_slots")),
        sa.UniqueConstraint(
            "routine_id", "dedupe_key", name=op.f("uq_class_slots_routine_id_dedupe_key")
        ),
    )
    op.create_index(
        "ix_class_slots_user_id_weekday", "class_slots", ["user_id", "weekday"], unique=False
    )
    # --- schedule_items ---
    op.create_table(
        "schedule_items",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "kind",
            sa.Enum(
                "exam",
                "meeting",
                "class",
                "busy",
                "event",
                "work_shift",
                "other",
                name="schedule_item_kind",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("title", sa.String(length=300), nullable=False),
        sa.Column("course_code", sa.String(length=32), nullable=True),
        sa.Column("course_name", sa.String(length=200), nullable=True),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("all_day", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("time_known", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("timezone", sa.String(length=64), nullable=False),
        sa.Column("location", sa.String(length=300), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column(
            "status",
            sa.Enum(
                "tentative",
                "confirmed",
                "done",
                "cancelled",
                name="schedule_item_status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="tentative",
            nullable=False,
        ),
        sa.Column(
            "source",
            sa.Enum(
                "manual",
                "agent",
                "gmail",
                "google_classroom",
                "google_calendar",
                "github",
                "telegram",
                "notion",
                "document",
                name="schedule_item_source",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="manual",
            nullable=False,
        ),
        sa.Column(
            "verification",
            sa.Enum(
                "user_stated",
                "extracted",
                "user_confirmed",
                name="item_verification",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="user_stated",
            nullable=False,
        ),
        sa.Column("confidence", sa.Float(), server_default=sa.text("1.0"), nullable=False),
        sa.Column("source_import_id", sa.Uuid(), nullable=True),
        sa.Column("dedupe_key", sa.String(length=64), nullable=False),
        sa.Column("calendar_event_id", sa.Uuid(), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "confidence >= 0 AND confidence <= 1", name=op.f("ck_schedule_items_confidence_range")
        ),
        sa.CheckConstraint(
            "ends_at IS NULL OR ends_at >= starts_at", name=op.f("ck_schedule_items_time_order")
        ),
        sa.CheckConstraint(
            "time_known OR ends_at IS NULL", name=op.f("ck_schedule_items_unknown_time_has_no_end")
        ),
        sa.ForeignKeyConstraint(
            ["calendar_event_id"],
            ["calendar_events.id"],
            name=op.f("fk_schedule_items_calendar_event_id_calendar_events"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["source_import_id"],
            ["document_imports.id"],
            name=op.f("fk_schedule_items_source_import_id_document_imports"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_schedule_items_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_schedule_items")),
        sa.UniqueConstraint(
            "user_id", "dedupe_key", name=op.f("uq_schedule_items_user_id_dedupe_key")
        ),
    )
    op.create_index(
        op.f("ix_schedule_items_calendar_event_id"),
        "schedule_items",
        ["calendar_event_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_schedule_items_source_import_id"),
        "schedule_items",
        ["source_import_id"],
        unique=False,
    )
    op.create_index(
        "ix_schedule_items_user_id_kind_status",
        "schedule_items",
        ["user_id", "kind", "status"],
        unique=False,
    )
    op.create_index(
        "ix_schedule_items_user_id_starts_at",
        "schedule_items",
        ["user_id", "starts_at"],
        unique=False,
    )
    # --- calendar_events ---
    op.add_column("calendar_events", sa.Column("etag", sa.String(length=64), nullable=True))
    op.add_column("calendar_events", sa.Column("organizer_self", sa.Boolean(), nullable=True))
    op.add_column("calendar_events", sa.Column("nexus_key", sa.String(length=64), nullable=True))
    op.create_index(
        "ix_calendar_events_user_id_nexus_key",
        "calendar_events",
        ["user_id", "nexus_key"],
        unique=False,
    )
    # --- approval_requests ---
    op.add_column(
        "approval_requests",
        sa.Column(
            "preview",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=True,
        ),
    )
    # --- notifications ---
    op.create_index(
        "ix_notifications_user_id_provider_message_id",
        "notifications",
        ["user_id", "provider_message_id"],
        unique=False,
    )
    # --- tasks ---
    op.add_column(
        "tasks",
        sa.Column(
            "kind",
            sa.Enum(
                "task",
                "assignment",
                "exam_prep",
                "preparation",
                "personal",
                "work",
                name="task_kind",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="task",
            nullable=False,
        ),
    )
    op.add_column(
        "tasks",
        sa.Column(
            "category",
            sa.Enum(
                "study",
                "work",
                "personal",
                "health",
                "errand",
                "outdoor",
                "other",
                name="task_category",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=True,
        ),
    )
    op.add_column(
        "tasks",
        sa.Column(
            "progress_percent", sa.SmallInteger(), server_default=sa.text("0"), nullable=False
        ),
    )
    op.add_column(
        "tasks",
        sa.Column("spent_minutes", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column("tasks", sa.Column("not_before", sa.DateTime(timezone=True), nullable=True))
    op.add_column("tasks", sa.Column("original_due_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "tasks",
        sa.Column("reschedule_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column("tasks", sa.Column("last_planned_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("tasks", sa.Column("schedule_item_id", sa.Uuid(), nullable=True))
    op.add_column("tasks", sa.Column("external_record_id", sa.Uuid(), nullable=True))
    op.add_column("tasks", sa.Column("dedupe_key", sa.String(length=64), nullable=True))
    op.add_column(
        "tasks",
        sa.Column("is_template", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.add_column("tasks", sa.Column("recurrence_rule", sa.String(length=200), nullable=True))
    op.add_column("tasks", sa.Column("recurrence_parent_id", sa.Uuid(), nullable=True))
    op.add_column("tasks", sa.Column("occurrence_date", sa.Date(), nullable=True))
    op.create_index(
        op.f("ix_tasks_external_record_id"), "tasks", ["external_record_id"], unique=False
    )
    op.create_index(op.f("ix_tasks_schedule_item_id"), "tasks", ["schedule_item_id"], unique=False)
    op.create_index("ix_tasks_user_id_kind", "tasks", ["user_id", "kind"], unique=False)
    op.create_unique_constraint(
        op.f("uq_tasks_recurrence_parent_id_occurrence_date"),
        "tasks",
        ["recurrence_parent_id", "occurrence_date"],
    )
    op.create_unique_constraint(
        op.f("uq_tasks_user_id_dedupe_key"), "tasks", ["user_id", "dedupe_key"]
    )
    op.create_foreign_key(
        op.f("fk_tasks_recurrence_parent_id_tasks"),
        "tasks",
        "tasks",
        ["recurrence_parent_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        op.f("fk_tasks_schedule_item_id_schedule_items"),
        "tasks",
        "schedule_items",
        ["schedule_item_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        op.f("fk_tasks_external_record_id_external_records"),
        "tasks",
        "external_records",
        ["external_record_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_check_constraint(
        op.f("ck_tasks_progress_percent_range"), "tasks", "progress_percent BETWEEN 0 AND 100"
    )
    op.create_check_constraint(
        op.f("ck_tasks_spent_minutes_non_negative"), "tasks", "spent_minutes >= 0"
    )
    op.create_check_constraint(
        op.f("ck_tasks_reschedule_count_non_negative"), "tasks", "reschedule_count >= 0"
    )
    op.create_check_constraint(
        op.f("ck_tasks_template_has_rule"),
        "tasks",
        "is_template = false OR recurrence_rule IS NOT NULL",
    )
    # --- task_dependencies ---
    op.create_table(
        "task_dependencies",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("depends_on_task_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.CheckConstraint(
            "task_id <> depends_on_task_id", name=op.f("ck_task_dependencies_not_self")
        ),
        sa.ForeignKeyConstraint(
            ["depends_on_task_id"],
            ["tasks.id"],
            name=op.f("fk_task_dependencies_depends_on_task_id_tasks"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["tasks.id"],
            name=op.f("fk_task_dependencies_task_id_tasks"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_task_dependencies_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_task_dependencies")),
        sa.UniqueConstraint(
            "task_id",
            "depends_on_task_id",
            name=op.f("uq_task_dependencies_task_id_depends_on_task_id"),
        ),
    )
    op.create_index(
        op.f("ix_task_dependencies_depends_on_task_id"),
        "task_dependencies",
        ["depends_on_task_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_task_dependencies_user_id"), "task_dependencies", ["user_id"], unique=False
    )
    # --- planning_preferences ---
    op.create_table(
        "planning_preferences",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("focus_start", sa.Time(), server_default="09:00:00", nullable=False),
        sa.Column("focus_end", sa.Time(), server_default="21:00:00", nullable=False),
        sa.Column(
            "weekday_overrides",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("wake_time", sa.Time(), server_default="07:00:00", nullable=False),
        sa.Column("sleep_time", sa.Time(), server_default="23:30:00", nullable=False),
        sa.Column(
            "breaks",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            server_default=sa.text(
                '\'[{"start": "13:00", "end": "14:00", "label": "Lunch", "weekdays": [0, 1, 2, 3, 4, 5, 6]}]\''
            ),
            nullable=False,
        ),
        sa.Column(
            "personal_time",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            server_default=sa.text("'[]'"),
            nullable=False,
        ),
        sa.Column("buffer_minutes", sa.Integer(), server_default=sa.text("10"), nullable=False),
        sa.Column("break_minutes", sa.Integer(), server_default=sa.text("15"), nullable=False),
        sa.Column(
            "max_continuous_focus_minutes",
            sa.Integer(),
            server_default=sa.text("90"),
            nullable=False,
        ),
        sa.Column("min_block_minutes", sa.Integer(), server_default=sa.text("30"), nullable=False),
        sa.Column("max_block_minutes", sa.Integer(), server_default=sa.text("90"), nullable=False),
        sa.Column(
            "max_focus_minutes_per_day", sa.Integer(), server_default=sa.text("360"), nullable=False
        ),
        sa.Column(
            "max_task_minutes_per_day", sa.Integer(), server_default=sa.text("180"), nullable=False
        ),
        sa.Column(
            "max_utilization_percent", sa.Integer(), server_default=sa.text("75"), nullable=False
        ),
        sa.Column(
            "planning_horizon_days", sa.Integer(), server_default=sa.text("7"), nullable=False
        ),
        sa.Column(
            "default_task_minutes", sa.Integer(), server_default=sa.text("60"), nullable=False
        ),
        sa.Column(
            "exam_prep_default_minutes", sa.Integer(), server_default=sa.text("360"), nullable=False
        ),
        sa.Column("exam_prep_lead_days", sa.Integer(), server_default=sa.text("5"), nullable=False),
        sa.Column(
            "exam_prep_exclude_exam_day",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column(
            "morning_briefing_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
        sa.Column("morning_briefing_time", sa.Time(), server_default="07:30:00", nullable=False),
        sa.Column(
            "evening_checkin_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
        sa.Column("evening_checkin_time", sa.Time(), server_default="21:00:00", nullable=False),
        sa.Column(
            "checkin_only_when_items", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
        sa.Column("daily_report_time", sa.Time(), server_default="23:30:00", nullable=False),
        sa.Column(
            "daily_report_telegram", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column(
            "monitoring_enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
        sa.Column(
            "monitoring_min_importance",
            sa.Enum(
                "low",
                "normal",
                "high",
                "critical",
                name="monitoring_min_importance",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="normal",
            nullable=False,
        ),
        sa.Column("quiet_hours_start", sa.Time(), server_default="23:00:00", nullable=False),
        sa.Column("quiet_hours_end", sa.Time(), server_default="07:00:00", nullable=False),
        sa.Column(
            "max_proactive_per_day", sa.Integer(), server_default=sa.text("12"), nullable=False
        ),
        sa.Column(
            "auto_track_classroom_assignments",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column("revision", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "break_minutes BETWEEN 5 AND 60",
            name=op.f("ck_planning_preferences_break_minutes_range"),
        ),
        sa.CheckConstraint(
            "buffer_minutes BETWEEN 0 AND 60",
            name=op.f("ck_planning_preferences_buffer_minutes_range"),
        ),
        sa.CheckConstraint(
            "default_task_minutes BETWEEN 5 AND 720",
            name=op.f("ck_planning_preferences_default_task_minutes_range"),
        ),
        sa.CheckConstraint(
            "exam_prep_default_minutes BETWEEN 15 AND 6000",
            name=op.f("ck_planning_preferences_exam_prep_minutes_range"),
        ),
        sa.CheckConstraint(
            "exam_prep_lead_days BETWEEN 1 AND 21",
            name=op.f("ck_planning_preferences_exam_prep_lead_days_range"),
        ),
        sa.CheckConstraint(
            "focus_end > focus_start", name=op.f("ck_planning_preferences_focus_window_order")
        ),
        sa.CheckConstraint(
            "max_block_minutes >= min_block_minutes AND max_block_minutes <= 240",
            name=op.f("ck_planning_preferences_max_block_minutes_range"),
        ),
        sa.CheckConstraint(
            "max_continuous_focus_minutes BETWEEN 30 AND 240",
            name=op.f("ck_planning_preferences_max_continuous_focus_range"),
        ),
        sa.CheckConstraint(
            "max_focus_minutes_per_day BETWEEN 60 AND 720",
            name=op.f("ck_planning_preferences_max_focus_per_day_range"),
        ),
        sa.CheckConstraint(
            "max_proactive_per_day BETWEEN 0 AND 50",
            name=op.f("ck_planning_preferences_max_proactive_range"),
        ),
        sa.CheckConstraint(
            "max_task_minutes_per_day BETWEEN 15 AND 720",
            name=op.f("ck_planning_preferences_max_task_per_day_range"),
        ),
        sa.CheckConstraint(
            "max_utilization_percent BETWEEN 30 AND 100",
            name=op.f("ck_planning_preferences_max_utilization_range"),
        ),
        sa.CheckConstraint(
            "min_block_minutes BETWEEN 15 AND 120",
            name=op.f("ck_planning_preferences_min_block_minutes_range"),
        ),
        sa.CheckConstraint(
            "planning_horizon_days BETWEEN 1 AND 14",
            name=op.f("ck_planning_preferences_horizon_range"),
        ),
        sa.CheckConstraint(
            "revision >= 0", name=op.f("ck_planning_preferences_revision_non_negative")
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_planning_preferences_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_planning_preferences")),
        sa.UniqueConstraint("user_id", name=op.f("uq_planning_preferences_user_id")),
    )
    # --- reminder_preferences ---
    op.create_table(
        "reminder_preferences",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "kind",
            sa.Enum(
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
                name="reminder_kind",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column(
            "offsets_minutes",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            server_default=sa.text("'[]'"),
            nullable=False,
        ),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("day_offset_time", sa.Time(), server_default="09:00:00", nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_reminder_preferences_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_reminder_preferences")),
        sa.UniqueConstraint("user_id", "kind", name=op.f("uq_reminder_preferences_user_id_kind")),
    )
    # --- schedules ---
    op.add_column("schedules", sa.Column("timezone", sa.String(length=64), nullable=True))
    op.add_column(
        "schedules",
        sa.Column("revision", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column("schedules", sa.Column("generated_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("schedules", sa.Column("inputs_hash", sa.String(length=64), nullable=True))
    op.add_column(
        "schedules",
        sa.Column(
            "needs_regeneration", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
    )
    op.add_column("schedules", sa.Column("dirty_since", sa.DateTime(timezone=True), nullable=True))
    op.add_column("schedules", sa.Column("capacity_minutes", sa.Integer(), nullable=True))
    op.add_column("schedules", sa.Column("planned_minutes", sa.Integer(), nullable=True))
    op.add_column(
        "schedules",
        sa.Column("overload_minutes", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column("schedules", sa.Column("capacity_override_minutes", sa.Integer(), nullable=True))
    op.add_column(
        "schedules",
        sa.Column(
            "meta",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
    )
    op.create_index(
        "ix_schedules_user_id_needs_regeneration",
        "schedules",
        ["user_id", "needs_regeneration"],
        unique=False,
    )
    op.create_check_constraint(
        op.f("ck_schedules_revision_non_negative"), "schedules", "revision >= 0"
    )
    op.create_check_constraint(
        op.f("ck_schedules_capacity_override_range"),
        "schedules",
        "capacity_override_minutes IS NULL "
        "OR (capacity_override_minutes >= 0 AND capacity_override_minutes <= 1440)",
    )
    # --- plan_blocks ---
    op.create_table(
        "plan_blocks",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("plan_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=True),
        sa.Column("schedule_item_id", sa.Uuid(), nullable=True),
        sa.Column(
            "kind",
            sa.Enum(
                "task",
                "break",
                name="plan_block_kind",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Enum(
                "proposed",
                "confirmed",
                "in_progress",
                "done",
                "partial",
                "skipped",
                "moved",
                "cancelled",
                name="plan_block_status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="proposed",
            nullable=False,
        ),
        sa.Column(
            "source",
            sa.Enum(
                "engine",
                "user",
                "agent",
                name="plan_block_source",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="engine",
            nullable=False,
        ),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("planned_minutes", sa.Integer(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("pinned", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "reason_codes",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            server_default=sa.text("'[]'"),
            nullable=False,
        ),
        sa.Column("explanation", sa.String(length=500), nullable=True),
        sa.Column("moved_from_starts_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("move_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("actual_minutes", sa.Integer(), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind = 'break' OR task_id IS NOT NULL", name=op.f("ck_plan_blocks_task_required")
        ),
        sa.CheckConstraint(
            "actual_minutes IS NULL OR actual_minutes >= 0",
            name=op.f("ck_plan_blocks_actual_minutes_non_negative"),
        ),
        sa.CheckConstraint("ends_at > starts_at", name=op.f("ck_plan_blocks_time_order")),
        sa.CheckConstraint("move_count >= 0", name=op.f("ck_plan_blocks_move_count_non_negative")),
        sa.CheckConstraint(
            "planned_minutes >= 0", name=op.f("ck_plan_blocks_planned_minutes_non_negative")
        ),
        sa.ForeignKeyConstraint(
            ["plan_id"],
            ["schedules.id"],
            name=op.f("fk_plan_blocks_plan_id_schedules"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["schedule_item_id"],
            ["schedule_items.id"],
            name=op.f("fk_plan_blocks_schedule_item_id_schedule_items"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["task_id"], ["tasks.id"], name=op.f("fk_plan_blocks_task_id_tasks"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_plan_blocks_user_id_users"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_plan_blocks")),
        sa.UniqueConstraint(
            "plan_id",
            "kind",
            "task_id",
            "starts_at",
            name=op.f("uq_plan_blocks_plan_id_kind_task_id_starts_at"),
        ),
    )
    op.create_index(
        "ix_plan_blocks_plan_id_position", "plan_blocks", ["plan_id", "position"], unique=False
    )
    op.create_index(
        op.f("ix_plan_blocks_schedule_item_id"), "plan_blocks", ["schedule_item_id"], unique=False
    )
    op.create_index("ix_plan_blocks_task_id", "plan_blocks", ["task_id"], unique=False)
    op.create_index(
        "ix_plan_blocks_user_id_starts_at", "plan_blocks", ["user_id", "starts_at"], unique=False
    )
    # --- reminders ---
    op.create_table(
        "reminders",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "target_type",
            sa.Enum(
                "task",
                "schedule_item",
                "class_slot",
                "calendar_event",
                "custom",
                name="reminder_target_type",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("task_id", sa.Uuid(), nullable=True),
        sa.Column("schedule_item_id", sa.Uuid(), nullable=True),
        sa.Column("class_slot_id", sa.Uuid(), nullable=True),
        sa.Column("calendar_event_id", sa.Uuid(), nullable=True),
        sa.Column("class_occurrence_date", sa.Date(), nullable=True),
        sa.Column(
            "kind",
            sa.Enum(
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
                name="reminder_kind",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("title", sa.String(length=200), nullable=True),
        sa.Column("offset_minutes", sa.Integer(), nullable=True),
        sa.Column("anchor", sa.String(length=8), server_default="start", nullable=False),
        sa.Column("remind_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("target_at_snapshot", sa.DateTime(timezone=True), nullable=True),
        sa.Column("recurrence_rule", sa.String(length=200), nullable=True),
        sa.Column(
            "origin",
            sa.Enum(
                "default",
                "user",
                "agent",
                name="reminder_origin",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="user",
            nullable=False,
        ),
        sa.Column(
            "delivery",
            sa.Enum(
                "telegram",
                "google_popup",
                name="reminder_delivery",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="telegram",
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.Enum(
                "scheduled",
                "queued",
                "sent",
                "failed",
                "unknown",
                "cancelled",
                "expired",
                "skipped",
                name="reminder_status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="scheduled",
            nullable=False,
        ),
        sa.Column("notification_id", sa.Uuid(), nullable=True),
        sa.Column("dedupe_key", sa.String(length=128), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(length=200), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(target_type = 'task' AND task_id IS NOT NULL AND schedule_item_id IS NULL AND class_slot_id IS NULL AND calendar_event_id IS NULL) OR (target_type = 'schedule_item' AND schedule_item_id IS NOT NULL AND task_id IS NULL AND class_slot_id IS NULL AND calendar_event_id IS NULL) OR (target_type = 'class_slot' AND class_slot_id IS NOT NULL AND task_id IS NULL AND schedule_item_id IS NULL AND calendar_event_id IS NULL) OR (target_type = 'calendar_event' AND calendar_event_id IS NOT NULL AND task_id IS NULL AND schedule_item_id IS NULL AND class_slot_id IS NULL) OR (target_type = 'custom' AND task_id IS NULL AND schedule_item_id IS NULL AND class_slot_id IS NULL AND calendar_event_id IS NULL AND title IS NOT NULL)",
            name=op.f("ck_reminders_target_matches_type"),
        ),
        sa.CheckConstraint("anchor IN ('start', 'due')", name=op.f("ck_reminders_anchor_values")),
        sa.CheckConstraint(
            "offset_minutes IS NULL OR (offset_minutes >= 0 AND offset_minutes <= 40320)",
            name=op.f("ck_reminders_offset_minutes_range"),
        ),
        sa.ForeignKeyConstraint(
            ["calendar_event_id"],
            ["calendar_events.id"],
            name=op.f("fk_reminders_calendar_event_id_calendar_events"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["class_slot_id"],
            ["class_slots.id"],
            name=op.f("fk_reminders_class_slot_id_class_slots"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["notification_id"],
            ["notifications.id"],
            name=op.f("fk_reminders_notification_id_notifications"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["schedule_item_id"],
            ["schedule_items.id"],
            name=op.f("fk_reminders_schedule_item_id_schedule_items"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["task_id"], ["tasks.id"], name=op.f("fk_reminders_task_id_tasks"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_reminders_user_id_users"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_reminders")),
        sa.UniqueConstraint("user_id", "dedupe_key", name=op.f("uq_reminders_user_id_dedupe_key")),
    )
    op.create_index(
        "ix_reminders_calendar_event_id", "reminders", ["calendar_event_id"], unique=False
    )
    op.create_index("ix_reminders_class_slot_id", "reminders", ["class_slot_id"], unique=False)
    op.create_index(
        op.f("ix_reminders_notification_id"), "reminders", ["notification_id"], unique=False
    )
    op.create_index(
        "ix_reminders_schedule_item_id", "reminders", ["schedule_item_id"], unique=False
    )
    op.create_index(
        "ix_reminders_status_remind_at", "reminders", ["status", "remind_at"], unique=False
    )
    op.create_index("ix_reminders_task_id", "reminders", ["task_id"], unique=False)
    op.create_index(
        "ix_reminders_user_id_remind_at", "reminders", ["user_id", "remind_at"], unique=False
    )
    # --- automation_ticks ---
    op.create_table(
        "automation_ticks",
        sa.Column(
            "trigger",
            sa.Enum(
                "vercel_schedule",
                "vercel_cron",
                "pinger",
                "manual",
                "opportunistic",
                name="automation_trigger",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("external_execution_id", sa.String(length=128), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=16), server_default="running", nullable=False),
        sa.Column("jobs_claimed", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("jobs_succeeded", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("jobs_failed", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "budget_exhausted", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('running', 'finished', 'throttled', 'duplicate')",
            name=op.f("ck_automation_ticks_status_values"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_automation_ticks")),
        sa.UniqueConstraint(
            "trigger",
            "external_execution_id",
            name=op.f("uq_automation_ticks_trigger_external_execution_id"),
        ),
    )
    op.create_index(
        "ix_automation_ticks_started_at", "automation_ticks", ["started_at"], unique=False
    )
    # --- automation_jobs ---
    op.create_table(
        "automation_jobs",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "job_type",
            sa.Enum(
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
                name="automation_job_type",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("scheduled_for", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_owner", sa.Uuid(), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "last_status",
            sa.Enum(
                "running",
                "succeeded",
                "partial",
                "skipped",
                "failed",
                "timed_out",
                "abandoned",
                name="automation_last_status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=True,
        ),
        sa.Column("last_error", sa.String(length=300), nullable=True),
        sa.Column(
            "consecutive_failures", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("last_completed_key", sa.String(length=32), nullable=True),
        sa.Column("prefs_revision", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("priority", sa.SmallInteger(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "consecutive_failures >= 0",
            name=op.f("ck_automation_jobs_consecutive_failures_non_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_automation_jobs_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_automation_jobs")),
        sa.UniqueConstraint(
            "user_id", "job_type", name=op.f("uq_automation_jobs_user_id_job_type")
        ),
    )
    op.create_index(
        "ix_automation_jobs_enabled_next_run_at",
        "automation_jobs",
        ["enabled", "next_run_at"],
        unique=False,
    )
    # --- automation_runs ---
    op.create_table(
        "automation_runs",
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "job_type",
            sa.Enum(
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
                name="automation_job_type",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("tick_id", sa.Uuid(), nullable=True),
        sa.Column(
            "trigger",
            sa.Enum(
                "vercel_schedule",
                "vercel_cron",
                "pinger",
                "manual",
                "opportunistic",
                name="automation_trigger",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("scheduled_for", sa.DateTime(timezone=True), nullable=True),
        sa.Column("run_key", sa.String(length=32), nullable=True),
        sa.Column("attempt", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "status",
            sa.Enum(
                "running",
                "succeeded",
                "partial",
                "skipped",
                "failed",
                "timed_out",
                "abandoned",
                name="automation_run_status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="running",
            nullable=False,
        ),
        sa.Column("items", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_summary", sa.String(length=300), nullable=True),
        sa.Column(
            "details",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("attempt >= 1", name=op.f("ck_automation_runs_attempt_positive")),
        sa.CheckConstraint("items >= 0", name=op.f("ck_automation_runs_items_non_negative")),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["automation_jobs.id"],
            name=op.f("fk_automation_runs_job_id_automation_jobs"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tick_id"],
            ["automation_ticks.id"],
            name=op.f("fk_automation_runs_tick_id_automation_ticks"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_automation_runs_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_automation_runs")),
    )
    op.create_index(
        "ix_automation_runs_job_id_started_at",
        "automation_runs",
        ["job_id", sa.literal_column("started_at DESC")],
        unique=False,
    )
    op.create_index(
        "ix_automation_runs_status_started_at",
        "automation_runs",
        ["status", "started_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_automation_runs_tick_id"), "automation_runs", ["tick_id"], unique=False
    )
    op.create_index(
        "ix_automation_runs_user_id_started_at",
        "automation_runs",
        ["user_id", sa.literal_column("started_at DESC")],
        unique=False,
    )
    # --- external_changes ---
    op.create_table(
        "external_changes",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "source",
            sa.Enum(
                "google_calendar",
                "google_classroom",
                "gmail",
                "tasks",
                "schedule",
                "weather",
                "plan",
                name="change_source",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("entity_type", sa.String(length=32), nullable=False),
        sa.Column("entity_key", sa.String(length=255), nullable=False),
        sa.Column("entity_id", sa.Uuid(), nullable=True),
        sa.Column(
            "change_kind",
            sa.Enum(
                "new",
                "updated",
                "cancelled",
                "due_changed",
                "removed",
                "overdue",
                "due_soon",
                "conflict",
                "weather_change",
                name="change_kind",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column(
            "importance",
            sa.Enum(
                "low",
                "normal",
                "high",
                "critical",
                name="change_importance",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="normal",
            nullable=False,
        ),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "notify_status",
            sa.Enum(
                "pending",
                "notified",
                "digested",
                "suppressed",
                "ignored",
                name="change_notify_status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="pending",
            nullable=False,
        ),
        sa.Column("notification_id", sa.Uuid(), nullable=True),
        sa.Column("digest_key", sa.String(length=64), nullable=True),
        sa.Column(
            "summary",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["notification_id"],
            ["notifications.id"],
            name=op.f("fk_external_changes_notification_id_notifications"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_external_changes_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_external_changes")),
        sa.UniqueConstraint(
            "user_id",
            "entity_key",
            "change_kind",
            "fingerprint",
            name=op.f("uq_external_changes_user_id_entity_key_change_kind_fingerprint"),
        ),
    )
    op.create_index(
        op.f("ix_external_changes_notification_id"),
        "external_changes",
        ["notification_id"],
        unique=False,
    )
    op.create_index(
        "ix_external_changes_user_id_notify_status",
        "external_changes",
        ["user_id", "notify_status"],
        unique=False,
    )
    op.create_index(
        "ix_external_changes_user_id_observed_at",
        "external_changes",
        ["user_id", sa.literal_column("observed_at DESC")],
        unique=False,
    )
    # --- daily_reports ---
    op.create_table(
        "daily_reports",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("report_date", sa.Date(), nullable=False),
        sa.Column("plan_id", sa.Uuid(), nullable=True),
        sa.Column(
            "status",
            sa.Enum(
                "draft",
                "final",
                name="daily_report_status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="draft",
            nullable=False,
        ),
        sa.Column("timezone", sa.String(length=64), nullable=False),
        sa.Column("generated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revision", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("planned_minutes", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("completed_minutes", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("planned_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("completed_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("partial_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("incomplete_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "content",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("notification_id", sa.Uuid(), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "planned_minutes >= 0 AND completed_minutes >= 0 AND planned_count >= 0 AND completed_count >= 0 AND partial_count >= 0 AND incomplete_count >= 0",
            name=op.f("ck_daily_reports_counts_non_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["notification_id"],
            ["notifications.id"],
            name=op.f("fk_daily_reports_notification_id_notifications"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["plan_id"],
            ["schedules.id"],
            name=op.f("fk_daily_reports_plan_id_schedules"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_daily_reports_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_daily_reports")),
        sa.UniqueConstraint(
            "user_id", "report_date", name=op.f("uq_daily_reports_user_id_report_date")
        ),
    )
    op.create_index(
        op.f("ix_daily_reports_notification_id"), "daily_reports", ["notification_id"], unique=False
    )
    op.create_index(op.f("ix_daily_reports_plan_id"), "daily_reports", ["plan_id"], unique=False)
    op.create_index(
        "ix_daily_reports_user_id_report_date",
        "daily_reports",
        ["user_id", sa.literal_column("report_date DESC")],
        unique=False,
    )
    # --- new enum values ---
    _swap_checks(upgrade=True)


def downgrade() -> None:
    """Downgrade schema.

    Rows using values that do not exist before this revision are rewritten first:
    notifications of the new types become "system", new activity types become
    "tool_execution", and source "document" becomes "manual" (external records and
    deadlines cannot have it and are deleted if they do). Then the previous CHECKs are
    restored and the new columns and tables are dropped in reverse order.
    """
    op.execute(
        f"UPDATE notifications SET notification_type = 'system' "  # noqa: S608
        f"WHERE {_in_list('notification_type', _NOTIFICATION_TYPES_ADDED)}"
    )
    op.execute(
        f"UPDATE agent_activities SET activity_type = 'tool_execution' "  # noqa: S608
        f"WHERE {_in_list('activity_type', _ACTIVITY_TYPES_ADDED)}"
    )
    for table in ("tasks", "projects", "calendar_events"):
        op.execute(f"UPDATE {table} SET source = 'manual' WHERE source = 'document'")  # noqa: S608
    for table in ("extracted_deadlines", "external_records"):
        op.execute(f"DELETE FROM {table} WHERE source = 'document'")  # noqa: S608
    _swap_checks(upgrade=False)

    for table in ("daily_reports", "external_changes", "automation_runs", "automation_jobs"):
        op.drop_table(table)
    op.drop_table("automation_ticks")
    op.drop_table("reminders")
    op.drop_table("plan_blocks")

    op.drop_index("ix_schedules_user_id_needs_regeneration", table_name="schedules")
    op.drop_constraint(op.f("ck_schedules_capacity_override_range"), "schedules", type_="check")
    op.drop_constraint(op.f("ck_schedules_revision_non_negative"), "schedules", type_="check")
    for column in (
        "meta",
        "capacity_override_minutes",
        "overload_minutes",
        "planned_minutes",
        "capacity_minutes",
        "dirty_since",
        "needs_regeneration",
        "inputs_hash",
        "generated_at",
        "revision",
        "timezone",
    ):
        op.drop_column("schedules", column)

    op.drop_table("reminder_preferences")
    op.drop_table("planning_preferences")
    op.drop_table("task_dependencies")

    op.drop_constraint(
        op.f("fk_tasks_external_record_id_external_records"), "tasks", type_="foreignkey"
    )
    op.drop_constraint(
        op.f("fk_tasks_schedule_item_id_schedule_items"), "tasks", type_="foreignkey"
    )
    op.drop_constraint(op.f("fk_tasks_recurrence_parent_id_tasks"), "tasks", type_="foreignkey")
    op.drop_constraint(op.f("uq_tasks_user_id_dedupe_key"), "tasks", type_="unique")
    op.drop_constraint(
        op.f("uq_tasks_recurrence_parent_id_occurrence_date"), "tasks", type_="unique"
    )
    for name in (
        "template_has_rule",
        "reschedule_count_non_negative",
        "spent_minutes_non_negative",
        "progress_percent_range",
    ):
        op.drop_constraint(op.f(f"ck_tasks_{name}"), "tasks", type_="check")
    op.drop_index("ix_tasks_user_id_kind", table_name="tasks")
    op.drop_index(op.f("ix_tasks_schedule_item_id"), table_name="tasks")
    op.drop_index(op.f("ix_tasks_external_record_id"), table_name="tasks")
    for column in (
        "occurrence_date",
        "recurrence_parent_id",
        "recurrence_rule",
        "is_template",
        "dedupe_key",
        "external_record_id",
        "schedule_item_id",
        "last_planned_at",
        "reschedule_count",
        "original_due_at",
        "not_before",
        "spent_minutes",
        "progress_percent",
        "category",
        "kind",
    ):
        op.drop_column("tasks", column)

    op.drop_index("ix_notifications_user_id_provider_message_id", table_name="notifications")
    op.drop_column("approval_requests", "preview")
    op.drop_index("ix_calendar_events_user_id_nexus_key", table_name="calendar_events")
    for column in ("nexus_key", "organizer_self", "etag"):
        op.drop_column("calendar_events", column)

    for table in ("schedule_items", "class_slots", "class_routines"):
        op.drop_table(table)
    op.drop_table("document_import_items")
    op.drop_table("document_imports")

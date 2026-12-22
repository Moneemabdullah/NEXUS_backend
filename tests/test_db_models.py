"""Model registration and schema metadata (no database needed)."""

import pytest
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    UniqueConstraint,
    Uuid,
)

import app.models  # noqa: F401  (registers every table)
from app.database.base import Base

# Phase 6 (revision 3c87e5412575)
PHASE6_TABLES = {
    "document_imports",
    "document_import_items",
    "class_routines",
    "class_slots",
    "schedule_items",
    "task_dependencies",
    "planning_preferences",
    "reminder_preferences",
    "plan_blocks",
    "reminders",
    "automation_ticks",
    "automation_jobs",
    "automation_runs",
    "external_changes",
    "daily_reports",
}

EXPECTED_TABLES = {
    "users",
    "user_profiles",
    "projects",
    "tasks",
    "schedules",
    "calendar_events",
    "integrations",
    "agent_activities",
    # Phase 3
    "conversations",
    "messages",
    "approval_requests",
    # Phase 4
    "telegram_accounts",
    "telegram_link_codes",
    "telegram_updates",
    "notifications",
    # Phase 5
    "oauth_states",
    "integration_sync_states",
    "external_records",
    "extracted_deadlines",
    "weather_cache",
} | PHASE6_TABLES

# Tables without an updated_at column (append-only rows).
APPEND_ONLY_TABLES = {"messages", "telegram_link_codes", "oauth_states", "task_dependencies"}

EXPECTED_INDEXES = {
    "users": {"uq_users_email_lower"},
    "integrations": {"ix_integrations_user_id_status"},
    "projects": {"ix_projects_user_id_status"},
    "tasks": {
        "ix_tasks_parent_task_id",
        "ix_tasks_project_id",
        "ix_tasks_user_id_due_at",
        "ix_tasks_user_id_scheduled_start_at",
        "ix_tasks_user_id_status",
        "ix_tasks_user_id_kind",
        "ix_tasks_schedule_item_id",
        "ix_tasks_external_record_id",
    },
    "schedules": {"ix_schedules_user_id_needs_regeneration"},
    "agent_activities": {
        "ix_agent_activities_conversation_id",
        "ix_agent_activities_task_id",
        "ix_agent_activities_user_id_created_at",
        "ix_agent_activities_user_id_status",
    },
    "calendar_events": {
        "ix_calendar_events_integration_id",
        "ix_calendar_events_task_id",
        "ix_calendar_events_user_id_starts_at",
        "ix_calendar_events_user_id_nexus_key",
    },
    "conversations": {"ix_conversations_user_id_last_message_at"},
    "messages": set(),
    "approval_requests": {
        "ix_approval_requests_conversation_id",
        "ix_approval_requests_user_id_status",
    },
    "telegram_accounts": set(),
    "telegram_link_codes": {"ix_telegram_link_codes_user_id_created_at"},
    "telegram_updates": {"ix_telegram_updates_telegram_user_id_created_at"},
    "notifications": {
        "ix_notifications_status_next_attempt_at",
        "ix_notifications_user_id_created_at",
        "ix_notifications_user_id_provider_message_id",
    },
    "oauth_states": {"ix_oauth_states_user_id_created_at"},
    "integration_sync_states": {"ix_integration_sync_states_user_id"},
    "external_records": {
        "ix_external_records_integration_id",
        "ix_external_records_user_type_due",
        "ix_external_records_user_type_occurs",
    },
    "extracted_deadlines": {
        "ix_extracted_deadlines_calendar_event_id",
        "ix_extracted_deadlines_external_record_id",
        "ix_extracted_deadlines_user_id_due_at",
    },
    "weather_cache": set(),
    # Phase 6
    "document_imports": {
        "ix_document_imports_conversation_id",
        "ix_document_imports_user_id_created_at",
    },
    "document_import_items": {"ix_document_import_items_user_id"},
    "class_routines": {"ix_class_routines_source_import_id", "ix_class_routines_user_id_status"},
    "class_slots": {"ix_class_slots_user_id_weekday"},
    "schedule_items": {
        "ix_schedule_items_calendar_event_id",
        "ix_schedule_items_source_import_id",
        "ix_schedule_items_user_id_kind_status",
        "ix_schedule_items_user_id_starts_at",
    },
    "task_dependencies": {
        "ix_task_dependencies_depends_on_task_id",
        "ix_task_dependencies_user_id",
    },
    "planning_preferences": set(),
    "reminder_preferences": set(),
    "plan_blocks": {
        "ix_plan_blocks_plan_id_position",
        "ix_plan_blocks_schedule_item_id",
        "ix_plan_blocks_task_id",
        "ix_plan_blocks_user_id_starts_at",
    },
    "reminders": {
        "ix_reminders_calendar_event_id",
        "ix_reminders_class_slot_id",
        "ix_reminders_notification_id",
        "ix_reminders_schedule_item_id",
        "ix_reminders_status_remind_at",
        "ix_reminders_task_id",
        "ix_reminders_user_id_remind_at",
    },
    "automation_ticks": {"ix_automation_ticks_started_at"},
    "automation_jobs": {"ix_automation_jobs_enabled_next_run_at"},
    "automation_runs": {
        "ix_automation_runs_job_id_started_at",
        "ix_automation_runs_status_started_at",
        "ix_automation_runs_tick_id",
        "ix_automation_runs_user_id_started_at",
    },
    "external_changes": {
        "ix_external_changes_notification_id",
        "ix_external_changes_user_id_notify_status",
        "ix_external_changes_user_id_observed_at",
    },
    "daily_reports": {
        "ix_daily_reports_notification_id",
        "ix_daily_reports_plan_id",
        "ix_daily_reports_user_id_report_date",
    },
}

EXPECTED_UNIQUES = {
    "integrations": {"uq_integrations_user_id_provider"},
    "projects": {"uq_projects_user_id_source_external_id"},
    "schedules": {"uq_schedules_user_id_plan_date"},
    "user_profiles": {"uq_user_profiles_user_id"},
    "tasks": {
        "uq_tasks_user_id_source_external_id",
        "uq_tasks_user_id_dedupe_key",
        "uq_tasks_recurrence_parent_id_occurrence_date",
    },
    "calendar_events": {"uq_calendar_events_user_id_source_external_id"},
    "messages": {"uq_messages_conversation_id_sequence"},
    "conversations": set(),
    "approval_requests": set(),
    "telegram_accounts": {
        "uq_telegram_accounts_telegram_user_id",
        "uq_telegram_accounts_user_id",
    },
    "telegram_link_codes": {"uq_telegram_link_codes_code_hash"},
    "telegram_updates": {"uq_telegram_updates_telegram_update_id"},
    "notifications": {"uq_notifications_user_id_dedupe_key"},
    "oauth_states": {"uq_oauth_states_state_hash"},
    "integration_sync_states": {"uq_integration_sync_states_integration_id_resource"},
    "external_records": {"uq_external_records_user_id_source_record_type_external_id"},
    "extracted_deadlines": {"uq_extracted_deadlines_user_id_source_source_external_id_extractor"},
    "weather_cache": {"uq_weather_cache_cache_key"},
    # Phase 6
    "document_imports": {"uq_document_imports_user_id_content_sha256"},
    "document_import_items": {"uq_document_import_items_import_id_position"},
    "class_routines": set(),
    "class_slots": {"uq_class_slots_routine_id_dedupe_key"},
    "schedule_items": {"uq_schedule_items_user_id_dedupe_key"},
    "task_dependencies": {"uq_task_dependencies_task_id_depends_on_task_id"},
    "planning_preferences": {"uq_planning_preferences_user_id"},
    "reminder_preferences": {"uq_reminder_preferences_user_id_kind"},
    "plan_blocks": {"uq_plan_blocks_plan_id_kind_task_id_starts_at"},
    "reminders": {"uq_reminders_user_id_dedupe_key"},
    "automation_ticks": {"uq_automation_ticks_trigger_external_execution_id"},
    "automation_jobs": {"uq_automation_jobs_user_id_job_type"},
    "automation_runs": set(),
    "external_changes": {"uq_external_changes_user_id_entity_key_change_kind_fingerprint"},
    "daily_reports": {"uq_daily_reports_user_id_report_date"},
}

EXPECTED_CHECKS = {
    "integrations": {"ck_integrations_integration_provider", "ck_integrations_integration_status"},
    "projects": {"ck_projects_project_source", "ck_projects_project_status"},
    "schedules": {
        "ck_schedules_schedule_status",
        "ck_schedules_revision_non_negative",
        "ck_schedules_capacity_override_range",
    },
    "user_profiles": {"ck_user_profiles_autonomy_level", "ck_user_profiles_workday_order"},
    "tasks": {
        "ck_tasks_estimated_minutes_positive",
        "ck_tasks_scheduled_window_order",
        "ck_tasks_task_priority",
        "ck_tasks_task_source",
        "ck_tasks_task_status",
        "ck_tasks_task_kind",
        "ck_tasks_task_category",
        "ck_tasks_progress_percent_range",
        "ck_tasks_spent_minutes_non_negative",
        "ck_tasks_reschedule_count_non_negative",
        "ck_tasks_template_has_rule",
    },
    "agent_activities": {
        "ck_agent_activities_activity_type",
        "ck_agent_activities_agent_activity_status",
    },
    "calendar_events": {
        "ck_calendar_events_calendar_event_source",
        "ck_calendar_events_event_category",
        "ck_calendar_events_time_order",
    },
    "conversations": {
        "ck_conversations_conversation_channel",
        "ck_conversations_conversation_status",
    },
    "messages": {"ck_messages_message_role"},
    "approval_requests": {"ck_approval_requests_approval_status"},
    "telegram_accounts": set(),
    "telegram_link_codes": set(),
    "telegram_updates": {"ck_telegram_updates_telegram_update_status"},
    "notifications": {
        "ck_notifications_notification_channel",
        "ck_notifications_notification_status",
        "ck_notifications_notification_type",
    },
    "oauth_states": {"ck_oauth_states_oauth_state_provider"},
    "integration_sync_states": set(),
    "external_records": {
        "ck_external_records_external_record_source",
        "ck_external_records_external_record_type",
    },
    "extracted_deadlines": {
        "ck_extracted_deadlines_confidence_range",
        "ck_extracted_deadlines_deadline_source",
        "ck_extracted_deadlines_deadline_status",
        "ck_extracted_deadlines_deadline_verification",
    },
    "weather_cache": set(),
    # Phase 6
    "document_imports": {
        "ck_document_imports_date_order",
        "ck_document_imports_document_import_status",
        "ck_document_imports_document_kind_hint",
        "ck_document_imports_extractor_values",
        "ck_document_imports_revision_non_negative",
    },
    "document_import_items": {
        "ck_document_import_items_confidence_range",
        "ck_document_import_items_import_item_status",
        "ck_document_import_items_import_item_type",
        "ck_document_import_items_position_positive",
        "ck_document_import_items_weekday_range",
    },
    "class_routines": {"ck_class_routines_routine_status", "ck_class_routines_term_order"},
    "class_slots": {
        "ck_class_slots_class_slot_type",
        "ck_class_slots_time_order",
        "ck_class_slots_weekday_range",
    },
    "schedule_items": {
        "ck_schedule_items_confidence_range",
        "ck_schedule_items_item_verification",
        "ck_schedule_items_schedule_item_kind",
        "ck_schedule_items_schedule_item_source",
        "ck_schedule_items_schedule_item_status",
        "ck_schedule_items_time_order",
        "ck_schedule_items_unknown_time_has_no_end",
    },
    "task_dependencies": {"ck_task_dependencies_not_self"},
    "planning_preferences": {
        "ck_planning_preferences_break_minutes_range",
        "ck_planning_preferences_buffer_minutes_range",
        "ck_planning_preferences_default_task_minutes_range",
        "ck_planning_preferences_exam_prep_lead_days_range",
        "ck_planning_preferences_exam_prep_minutes_range",
        "ck_planning_preferences_focus_window_order",
        "ck_planning_preferences_horizon_range",
        "ck_planning_preferences_max_block_minutes_range",
        "ck_planning_preferences_max_continuous_focus_range",
        "ck_planning_preferences_max_focus_per_day_range",
        "ck_planning_preferences_max_proactive_range",
        "ck_planning_preferences_max_task_per_day_range",
        "ck_planning_preferences_max_utilization_range",
        "ck_planning_preferences_min_block_minutes_range",
        "ck_planning_preferences_monitoring_min_importance",
        "ck_planning_preferences_revision_non_negative",
    },
    "reminder_preferences": {"ck_reminder_preferences_reminder_kind"},
    "plan_blocks": {
        "ck_plan_blocks_actual_minutes_non_negative",
        "ck_plan_blocks_move_count_non_negative",
        "ck_plan_blocks_plan_block_kind",
        "ck_plan_blocks_plan_block_source",
        "ck_plan_blocks_plan_block_status",
        "ck_plan_blocks_planned_minutes_non_negative",
        "ck_plan_blocks_task_required",
        "ck_plan_blocks_time_order",
    },
    "reminders": {
        "ck_reminders_anchor_values",
        "ck_reminders_offset_minutes_range",
        "ck_reminders_reminder_delivery",
        "ck_reminders_reminder_kind",
        "ck_reminders_reminder_origin",
        "ck_reminders_reminder_status",
        "ck_reminders_reminder_target_type",
        "ck_reminders_target_matches_type",
    },
    "automation_ticks": {
        "ck_automation_ticks_automation_trigger",
        "ck_automation_ticks_status_values",
    },
    "automation_jobs": {
        "ck_automation_jobs_automation_job_type",
        "ck_automation_jobs_automation_last_status",
        "ck_automation_jobs_consecutive_failures_non_negative",
    },
    "automation_runs": {
        "ck_automation_runs_attempt_positive",
        "ck_automation_runs_automation_job_type",
        "ck_automation_runs_automation_run_status",
        "ck_automation_runs_automation_trigger",
        "ck_automation_runs_items_non_negative",
    },
    "external_changes": {
        "ck_external_changes_change_importance",
        "ck_external_changes_change_kind",
        "ck_external_changes_change_notify_status",
        "ck_external_changes_change_source",
    },
    "daily_reports": {
        "ck_daily_reports_counts_non_negative",
        "ck_daily_reports_daily_report_status",
    },
}

# (table, column) -> (referred table, ON DELETE)
EXPECTED_FKS = {
    ("user_profiles", "user_id"): ("users", "CASCADE"),
    ("projects", "user_id"): ("users", "CASCADE"),
    ("tasks", "user_id"): ("users", "CASCADE"),
    ("tasks", "project_id"): ("projects", "SET NULL"),
    ("tasks", "parent_task_id"): ("tasks", "CASCADE"),
    ("schedules", "user_id"): ("users", "CASCADE"),
    ("calendar_events", "user_id"): ("users", "CASCADE"),
    ("calendar_events", "integration_id"): ("integrations", "SET NULL"),
    ("calendar_events", "task_id"): ("tasks", "SET NULL"),
    ("integrations", "user_id"): ("users", "CASCADE"),
    ("agent_activities", "user_id"): ("users", "CASCADE"),
    ("agent_activities", "task_id"): ("tasks", "SET NULL"),
    ("agent_activities", "conversation_id"): ("conversations", "SET NULL"),
    ("conversations", "user_id"): ("users", "CASCADE"),
    ("messages", "conversation_id"): ("conversations", "CASCADE"),
    ("approval_requests", "user_id"): ("users", "CASCADE"),
    ("approval_requests", "conversation_id"): ("conversations", "SET NULL"),
    ("telegram_accounts", "user_id"): ("users", "CASCADE"),
    ("telegram_accounts", "conversation_id"): ("conversations", "SET NULL"),
    ("telegram_link_codes", "user_id"): ("users", "CASCADE"),
    ("notifications", "user_id"): ("users", "CASCADE"),
    ("oauth_states", "user_id"): ("users", "CASCADE"),
    ("integration_sync_states", "integration_id"): ("integrations", "CASCADE"),
    ("integration_sync_states", "user_id"): ("users", "CASCADE"),
    ("external_records", "user_id"): ("users", "CASCADE"),
    ("external_records", "integration_id"): ("integrations", "SET NULL"),
    ("extracted_deadlines", "user_id"): ("users", "CASCADE"),
    ("extracted_deadlines", "external_record_id"): ("external_records", "CASCADE"),
    ("extracted_deadlines", "calendar_event_id"): ("calendar_events", "CASCADE"),
    # Phase 6
    ("tasks", "schedule_item_id"): ("schedule_items", "SET NULL"),
    ("tasks", "external_record_id"): ("external_records", "SET NULL"),
    ("tasks", "recurrence_parent_id"): ("tasks", "SET NULL"),
    ("document_imports", "user_id"): ("users", "CASCADE"),
    ("document_imports", "conversation_id"): ("conversations", "SET NULL"),
    ("document_import_items", "import_id"): ("document_imports", "CASCADE"),
    ("document_import_items", "user_id"): ("users", "CASCADE"),
    ("class_routines", "user_id"): ("users", "CASCADE"),
    ("class_routines", "source_import_id"): ("document_imports", "SET NULL"),
    ("class_slots", "routine_id"): ("class_routines", "CASCADE"),
    ("class_slots", "user_id"): ("users", "CASCADE"),
    ("schedule_items", "user_id"): ("users", "CASCADE"),
    ("schedule_items", "source_import_id"): ("document_imports", "SET NULL"),
    ("schedule_items", "calendar_event_id"): ("calendar_events", "SET NULL"),
    ("task_dependencies", "user_id"): ("users", "CASCADE"),
    ("task_dependencies", "task_id"): ("tasks", "CASCADE"),
    ("task_dependencies", "depends_on_task_id"): ("tasks", "CASCADE"),
    ("planning_preferences", "user_id"): ("users", "CASCADE"),
    ("reminder_preferences", "user_id"): ("users", "CASCADE"),
    ("plan_blocks", "user_id"): ("users", "CASCADE"),
    ("plan_blocks", "plan_id"): ("schedules", "CASCADE"),
    ("plan_blocks", "task_id"): ("tasks", "CASCADE"),
    ("plan_blocks", "schedule_item_id"): ("schedule_items", "SET NULL"),
    ("reminders", "user_id"): ("users", "CASCADE"),
    ("reminders", "task_id"): ("tasks", "CASCADE"),
    ("reminders", "schedule_item_id"): ("schedule_items", "CASCADE"),
    ("reminders", "class_slot_id"): ("class_slots", "CASCADE"),
    ("reminders", "calendar_event_id"): ("calendar_events", "CASCADE"),
    ("reminders", "notification_id"): ("notifications", "SET NULL"),
    ("automation_jobs", "user_id"): ("users", "CASCADE"),
    ("automation_runs", "job_id"): ("automation_jobs", "CASCADE"),
    ("automation_runs", "user_id"): ("users", "CASCADE"),
    ("automation_runs", "tick_id"): ("automation_ticks", "SET NULL"),
    ("external_changes", "user_id"): ("users", "CASCADE"),
    ("external_changes", "notification_id"): ("notifications", "SET NULL"),
    ("daily_reports", "user_id"): ("users", "CASCADE"),
    ("daily_reports", "plan_id"): ("schedules", "SET NULL"),
    ("daily_reports", "notification_id"): ("notifications", "SET NULL"),
}


def test_exactly_the_expected_tables_are_registered() -> None:
    assert set(Base.metadata.tables) == EXPECTED_TABLES


@pytest.mark.parametrize("table_name", sorted(EXPECTED_TABLES))
def test_uuid_primary_key(table_name: str) -> None:
    table = Base.metadata.tables[table_name]
    pk_cols = list(table.primary_key.columns)
    assert [c.name for c in pk_cols] == ["id"]
    assert isinstance(pk_cols[0].type, Uuid)
    assert table.primary_key.name == f"pk_{table_name}"


@pytest.mark.parametrize("table_name", sorted(EXPECTED_TABLES))
def test_timestamps_are_timezone_aware(table_name: str) -> None:
    table = Base.metadata.tables[table_name]
    names = ("created_at",) if table_name in APPEND_ONLY_TABLES else ("created_at", "updated_at")
    for name in names:
        column = table.c[name]
        assert not column.nullable
        assert column.server_default is not None
    datetime_types = {c.name: c.type for c in table.columns if isinstance(c.type, DateTime)}
    assert datetime_types
    for name, col_type in datetime_types.items():
        assert isinstance(col_type, DateTime)
        assert col_type.timezone, f"{table_name}.{name} must be timestamptz"


@pytest.mark.parametrize("table_name", sorted(EXPECTED_INDEXES))
def test_indexes_exist(table_name: str) -> None:
    names = {i.name for i in Base.metadata.tables[table_name].indexes}
    assert names == EXPECTED_INDEXES[table_name]


def test_email_index_is_unique_and_case_insensitive() -> None:
    (index,) = Base.metadata.tables["users"].indexes
    assert index.unique
    assert "lower(email)" in str(index.expressions[0]).lower()


@pytest.mark.parametrize("table_name", sorted(EXPECTED_UNIQUES))
def test_unique_constraints(table_name: str) -> None:
    table = Base.metadata.tables[table_name]
    names = {str(c.name) for c in table.constraints if isinstance(c, UniqueConstraint)}
    assert names == EXPECTED_UNIQUES[table_name]


@pytest.mark.parametrize("table_name", sorted(EXPECTED_CHECKS))
def test_check_constraints(table_name: str) -> None:
    table = Base.metadata.tables[table_name]
    names = {str(c.name) for c in table.constraints if isinstance(c, CheckConstraint)}
    assert names == EXPECTED_CHECKS[table_name]


def test_foreign_keys_and_delete_behaviour() -> None:
    found: dict[tuple[str, str], tuple[str, str | None]] = {}
    for table in Base.metadata.tables.values():
        for fk in table.constraints:
            if isinstance(fk, ForeignKeyConstraint):
                assert len(fk.columns) == 1
                found[(table.name, fk.column_keys[0])] = (fk.referred_table.name, fk.ondelete)
    assert found == EXPECTED_FKS


def test_integration_has_no_plaintext_token_columns() -> None:
    columns = set(Base.metadata.tables["integrations"].c.keys())
    assert "encrypted_credentials" in columns
    assert not columns & {"access_token", "refresh_token", "password"}


# --- Phase 3 -----------------------------------------------------------------------------------


def test_messages_are_append_only() -> None:
    assert "updated_at" not in Base.metadata.tables["messages"].c


def test_message_sequence_unique_per_conversation() -> None:
    table = Base.metadata.tables["messages"]
    (uq,) = (c for c in table.constraints if isinstance(c, UniqueConstraint))
    assert [c.name for c in uq.columns] == ["conversation_id", "sequence"]


def test_message_metadata_column_is_named_metadata() -> None:
    columns = Base.metadata.tables["messages"].c
    assert "metadata" in columns
    assert not columns["metadata"].nullable


def test_conversation_index_orders_last_message_desc() -> None:
    (index,) = Base.metadata.tables["conversations"].indexes
    rendered = [str(e).lower() for e in index.expressions]
    assert rendered[0].endswith("user_id")
    assert "last_message_at desc" in rendered[1]


def test_approval_status_index_columns() -> None:
    indexes = {str(i.name): i for i in Base.metadata.tables["approval_requests"].indexes}
    assert [c.name for c in indexes["ix_approval_requests_user_id_status"].columns] == [
        "user_id",
        "status",
    ]


@pytest.mark.parametrize(
    ("table_name", "column", "values"),
    [
        ("conversations", "status", {"active", "archived"}),
        ("messages", "role", {"system", "user", "assistant", "tool"}),
        (
            "approval_requests",
            "status",
            {"pending", "approved", "rejected", "expired", "executed", "failed"},
        ),
        (
            "agent_activities",
            "activity_type",
            {
                "chat_turn",
                "tool_execution",
                "approval_request",
                "approval_resolution",
                "document_import",
                "reminder_delivery",
                "automation_run",
                "plan_generation",
            },
        ),
    ],
)
def test_phase3_enum_columns_store_values(table_name: str, column: str, values: set[str]) -> None:
    col_type = Base.metadata.tables[table_name].c[column].type
    assert set(getattr(col_type, "enums", [])) == values
    assert getattr(col_type, "native_enum", True) is False


def test_agent_activity_phase3_columns() -> None:
    table = Base.metadata.tables["agent_activities"]
    for name in ("conversation_id", "tool_name", "duration_ms"):
        assert table.c[name].nullable
    assert not table.c["activity_type"].nullable
    assert table.c["activity_type"].server_default is not None


# --- Phase 4 -----------------------------------------------------------------------------------

MESSAGING_PROVIDER_COLUMNS = [
    ("integrations", "provider"),
    ("projects", "source"),
    ("tasks", "source"),
    ("calendar_events", "source"),
]


@pytest.mark.parametrize(("table_name", "column"), MESSAGING_PROVIDER_COLUMNS)
def test_telegram_replaces_whatsapp(table_name: str, column: str) -> None:
    enums = set(getattr(Base.metadata.tables[table_name].c[column].type, "enums", []))
    assert "telegram" in enums
    assert "whatsapp" not in enums


@pytest.mark.parametrize(
    ("table_name", "column", "values"),
    [
        ("conversations", "channel", {"api", "telegram"}),
        ("telegram_updates", "processing_status", {"processing", "processed", "ignored", "failed"}),
        ("notifications", "channel", {"telegram"}),
        ("notifications", "status", {"queued", "sending", "sent", "failed", "unknown"}),
        (
            "notifications",
            "notification_type",
            {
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
                "check_in",
                "daily_report",
                "conflict",
                "overdue",
                "weather",
                "digest",
            },
        ),
    ],
)
def test_phase4_enum_columns_store_values(table_name: str, column: str, values: set[str]) -> None:
    col_type = Base.metadata.tables[table_name].c[column].type
    assert set(getattr(col_type, "enums", [])) == values
    assert getattr(col_type, "native_enum", True) is False


@pytest.mark.parametrize(
    ("table_name", "column"),
    [
        ("telegram_accounts", "telegram_user_id"),
        ("telegram_accounts", "telegram_chat_id"),
        ("telegram_link_codes", "used_by_telegram_user_id"),
        ("telegram_updates", "telegram_update_id"),
        ("telegram_updates", "telegram_user_id"),
    ],
)
def test_telegram_ids_are_bigint(table_name: str, column: str) -> None:
    assert isinstance(Base.metadata.tables[table_name].c[column].type, BigInteger)


def test_notification_dedupe_unique_columns() -> None:
    table = Base.metadata.tables["notifications"]
    (uq,) = (c for c in table.constraints if isinstance(c, UniqueConstraint))
    assert [c.name for c in uq.columns] == ["user_id", "dedupe_key"]
    assert table.c["dedupe_key"].nullable


def test_notification_user_index_orders_created_desc() -> None:
    indexes = {str(i.name): i for i in Base.metadata.tables["notifications"].indexes}
    rendered = [str(e).lower() for e in indexes["ix_notifications_user_id_created_at"].expressions]
    assert rendered[0].endswith("user_id")
    assert "created_at desc" in rendered[1]


@pytest.mark.parametrize(
    ("table_name", "column", "default"),
    [
        ("conversations", "channel", "api"),
        ("telegram_accounts", "is_active", "true"),
        ("telegram_updates", "processing_status", "processing"),
        ("telegram_updates", "attempts", "1"),
        ("notifications", "status", "queued"),
        ("notifications", "attempts", "0"),
        ("notifications", "payload", "'{}'"),
    ],
)
def test_phase4_server_defaults(table_name: str, column: str, default: str) -> None:
    col = Base.metadata.tables[table_name].c[column]
    assert not col.nullable
    server_default = col.server_default
    assert server_default is not None
    arg = getattr(server_default, "arg", None)
    assert str(getattr(arg, "text", arg)) == default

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
}

# Tables without an updated_at column (append-only rows).
APPEND_ONLY_TABLES = {"messages", "telegram_link_codes", "oauth_states"}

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
    },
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
}

EXPECTED_UNIQUES = {
    "integrations": {"uq_integrations_user_id_provider"},
    "projects": {"uq_projects_user_id_source_external_id"},
    "schedules": {"uq_schedules_user_id_plan_date"},
    "user_profiles": {"uq_user_profiles_user_id"},
    "tasks": {"uq_tasks_user_id_source_external_id"},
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
}

EXPECTED_CHECKS = {
    "integrations": {"ck_integrations_integration_provider", "ck_integrations_integration_status"},
    "projects": {"ck_projects_project_source", "ck_projects_project_status"},
    "schedules": {"ck_schedules_schedule_status"},
    "user_profiles": {"ck_user_profiles_autonomy_level", "ck_user_profiles_workday_order"},
    "tasks": {
        "ck_tasks_estimated_minutes_positive",
        "ck_tasks_scheduled_window_order",
        "ck_tasks_task_priority",
        "ck_tasks_task_source",
        "ck_tasks_task_status",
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
            {"chat_turn", "tool_execution", "approval_request", "approval_resolution"},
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

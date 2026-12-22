"""Model registration and schema metadata (no database needed)."""

import pytest
from sqlalchemy import CheckConstraint, DateTime, ForeignKeyConstraint, UniqueConstraint, Uuid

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
}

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
        "ix_agent_activities_task_id",
        "ix_agent_activities_user_id_created_at",
        "ix_agent_activities_user_id_status",
    },
    "calendar_events": {
        "ix_calendar_events_integration_id",
        "ix_calendar_events_task_id",
        "ix_calendar_events_user_id_starts_at",
    },
}

EXPECTED_UNIQUES = {
    "integrations": {"uq_integrations_user_id_provider"},
    "projects": {"uq_projects_user_id_source_external_id"},
    "schedules": {"uq_schedules_user_id_plan_date"},
    "user_profiles": {"uq_user_profiles_user_id"},
    "tasks": {"uq_tasks_user_id_source_external_id"},
    "calendar_events": {"uq_calendar_events_user_id_source_external_id"},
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
    "agent_activities": {"ck_agent_activities_agent_activity_status"},
    "calendar_events": {
        "ck_calendar_events_calendar_event_source",
        "ck_calendar_events_time_order",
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
    for name in ("created_at", "updated_at"):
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

"""Phase 6 migration (3c87e5412575) on a DISPOSABLE PostgreSQL server from $TEST_DATABASE_URL:
upgrade from Phase 5 with existing rows, the CHECK swaps, the data-cleaning downgrade and the
re-upgrade without drift."""

import uuid
from collections.abc import Iterator

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, Engine, create_engine, inspect, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import NullPool

import app.models  # noqa: F401
from app.database.base import Base
from tests.test_db_models import EXPECTED_TABLES, PHASE6_TABLES
from tests.test_db_postgres import (
    ALEMBIC_INI,
    alembic_config,
    check_definition,
    insert_user,
    server_url,  # noqa: F401  (module fixture)
    temporary_database,
)

pytestmark = pytest.mark.postgres

PHASE5_REVISION = "771c97982c18"
PHASE6_REVISION = "3c87e5412575"

NEW_NOTIFICATION_TYPES = ("check_in", "daily_report", "conflict", "overdue", "weather", "digest")
NEW_ACTIVITY_TYPES = ("document_import", "reminder_delivery", "automation_run", "plan_generation")
SOURCE_CHECKS = [
    ("tasks", "ck_tasks_task_source"),
    ("projects", "ck_projects_project_source"),
    ("calendar_events", "ck_calendar_events_calendar_event_source"),
    ("external_records", "ck_external_records_external_record_source"),
    ("extracted_deadlines", "ck_extracted_deadlines_deadline_source"),
]
NEW_COLUMNS = {
    "tasks": {
        "kind",
        "category",
        "progress_percent",
        "spent_minutes",
        "not_before",
        "original_due_at",
        "reschedule_count",
        "last_planned_at",
        "schedule_item_id",
        "external_record_id",
        "dedupe_key",
        "is_template",
        "recurrence_rule",
        "recurrence_parent_id",
        "occurrence_date",
    },
    "schedules": {
        "timezone",
        "revision",
        "generated_at",
        "inputs_hash",
        "needs_regeneration",
        "dirty_since",
        "capacity_minutes",
        "planned_minutes",
        "overload_minutes",
        "capacity_override_minutes",
        "meta",
    },
    "calendar_events": {"etag", "organizer_self", "nexus_key"},
    "approval_requests": {"preview"},
}
NEW_INDEXES = {
    "notifications": "ix_notifications_user_id_provider_message_id",
    "calendar_events": "ix_calendar_events_user_id_nexus_key",
}


def scalar(c: Connection, sql: str, **params: object) -> object:
    return c.execute(text(sql), params).scalar_one()


def insert(c: Connection, table: str, **values: object) -> uuid.UUID:
    row_id = uuid.uuid4()
    cols = {"id": row_id, **values}
    c.execute(
        text(
            f"INSERT INTO {table} ({', '.join(cols)}) "  # noqa: S608  (test-only names)
            f"VALUES ({', '.join(':' + k for k in cols)})"
        ),
        cols,
    )
    return row_id


def insert_notification(c: Connection, user_id: uuid.UUID, kind: str) -> uuid.UUID:
    return insert(
        c,
        "notifications",
        user_id=user_id,
        channel="telegram",
        notification_type=kind,
        title="t",
        message="m",
    )


def insert_activity(c: Connection, user_id: uuid.UUID, kind: str) -> uuid.UUID:
    return insert(
        c,
        "agent_activities",
        user_id=user_id,
        activity_type=kind,
        agent="a",
        action="x",
        summary="s",
    )


def insert_record(c: Connection, user_id: uuid.UUID, source: str) -> uuid.UUID:
    return insert(
        c,
        "external_records",
        user_id=user_id,
        source=source,
        record_type="coursework",
        external_id=uuid.uuid4().hex,
        title="t",
        first_seen_at="2026-12-22T00:00:00Z",
        last_seen_at="2026-12-22T00:00:00Z",
    )


def insert_deadline(c: Connection, user_id: uuid.UUID, source: str) -> uuid.UUID:
    return insert(
        c,
        "extracted_deadlines",
        user_id=user_id,
        source=source,
        source_external_id=uuid.uuid4().hex,
        extractor="e",
        title="t",
        due_at="2026-12-24T00:00:00Z",
        confidence=0.5,
        verification="inferred",
        extracted_at="2026-12-22T00:00:00Z",
    )


def check_names(c: Connection, table: str) -> set[str]:
    return {str(ck["name"]) for ck in inspect(c).get_check_constraints(table)}


def test_phase6_is_head() -> None:
    script = ScriptDirectory.from_config(Config(str(ALEMBIC_INI)))
    assert script.get_current_head() == PHASE6_REVISION
    revision = script.get_revision(PHASE6_REVISION)
    assert revision is not None and revision.down_revision == PHASE5_REVISION


def test_phase6_upgrade_downgrade_round_trip_with_data(server_url: URL) -> None:  # noqa: F811
    with temporary_database(server_url) as url:
        cfg = alembic_config(url)
        eng = create_engine(url, poolclass=NullPool)
        try:
            # --- Phase 5 rows exist before the upgrade -----------------------------------
            command.upgrade(cfg, PHASE5_REVISION)
            with eng.begin() as c:
                user_id = insert_user(c)
                old_task = insert(c, "tasks", user_id=user_id, title="old")
                old_plan = insert(c, "schedules", user_id=user_id, plan_date="2026-12-22")
                old_event = insert(
                    c,
                    "calendar_events",
                    user_id=user_id,
                    title="e",
                    starts_at="2026-12-22T09:00:00Z",
                    ends_at="2026-12-22T10:00:00Z",
                )

            command.upgrade(cfg, "head")
            with eng.begin() as c:
                assert scalar(c, "SELECT version_num FROM alembic_version") == PHASE6_REVISION
                task_row = c.execute(
                    text(
                        "SELECT kind, category, progress_percent, spent_minutes, "
                        "reschedule_count, is_template FROM tasks WHERE id = :id"
                    ),
                    {"id": old_task},
                ).one()
                assert tuple(task_row) == ("task", None, 0, 0, 0, False)
                plan_row = c.execute(
                    text(
                        "SELECT revision, needs_regeneration, overload_minutes, meta "
                        "FROM schedules WHERE id = :id"
                    ),
                    {"id": old_plan},
                ).one()
                assert tuple(plan_row) == (0, False, 0, {})
                event_row = c.execute(
                    text(
                        "SELECT etag, organizer_self, nexus_key FROM calendar_events WHERE id = :id"
                    ),
                    {"id": old_event},
                ).one()
                assert tuple(event_row) == (None, None, None)

                # New enum values are accepted at head.
                new_notifications = [
                    insert_notification(c, user_id, k) for k in NEW_NOTIFICATION_TYPES
                ]
                kept_notification = insert_notification(c, user_id, "calendar_change")
                new_activities = [insert_activity(c, user_id, k) for k in NEW_ACTIVITY_TYPES]
                kept_activity = insert_activity(c, user_id, "chat_turn")
                doc_task = insert(
                    c,
                    "tasks",
                    user_id=user_id,
                    title="from doc",
                    source="document",
                    external_id="k1",
                    kind="assignment",
                    dedupe_key="k1",
                )
                doc_project = insert(c, "projects", user_id=user_id, name="p", source="document")
                doc_event = insert(
                    c,
                    "calendar_events",
                    user_id=user_id,
                    title="d",
                    starts_at="2026-12-22T09:00:00Z",
                    ends_at="2026-12-22T10:00:00Z",
                    source="document",
                )
                doc_record = insert_record(c, user_id, "document")
                kept_record = insert_record(c, user_id, "google_classroom")
                doc_deadline = insert_deadline(c, user_id, "document")
                kept_deadline = insert_deadline(c, user_id, "gmail")
                # One row in a new table, referencing an altered one.
                item_id = insert(
                    c,
                    "schedule_items",
                    user_id=user_id,
                    kind="exam",
                    title="x",
                    starts_at="2026-12-25T03:00:00Z",
                    timezone="Asia/Dhaka",
                    dedupe_key="d",
                    status="confirmed",
                )
                c.execute(
                    text("UPDATE tasks SET schedule_item_id = :i WHERE id = :id"),
                    {"i": item_id, "id": old_task},
                )
                insert(
                    c,
                    "reminders",
                    user_id=user_id,
                    target_type="schedule_item",
                    schedule_item_id=item_id,
                    kind="exam",
                    remind_at="2026-12-24T03:00:00Z",
                    dedupe_key="rem:x",
                )

            # --- downgrade cleans data, restores CHECKs, drops the schema ------------------
            command.downgrade(cfg, PHASE5_REVISION)
            with eng.connect() as c:
                insp = inspect(c)
                assert set(insp.get_table_names()) == (EXPECTED_TABLES - PHASE6_TABLES) | {
                    "alembic_version"
                }
                for table, columns in NEW_COLUMNS.items():
                    present = {col["name"] for col in insp.get_columns(table)}
                    assert not present & columns, table
                for table, index in NEW_INDEXES.items():
                    assert index not in {i["name"] for i in insp.get_indexes(table)}
                assert "ck_tasks_task_kind" not in check_names(c, "tasks")
                assert "ck_tasks_template_has_rule" not in check_names(c, "tasks")
                assert "ck_schedules_revision_non_negative" not in check_names(c, "schedules")

                def value(table: str, column: str, row_id: uuid.UUID) -> object:
                    return scalar(
                        c,
                        f"SELECT {column} FROM {table} WHERE id = :id",  # noqa: S608
                        id=row_id,
                    )

                for nid in new_notifications:
                    assert value("notifications", "notification_type", nid) == "system"
                assert (
                    value("notifications", "notification_type", kept_notification)
                    == "calendar_change"
                )
                for aid in new_activities:
                    assert value("agent_activities", "activity_type", aid) == "tool_execution"
                assert value("agent_activities", "activity_type", kept_activity) == "chat_turn"
                assert value("tasks", "source", doc_task) == "manual"
                assert value("projects", "source", doc_project) == "manual"
                assert value("calendar_events", "source", doc_event) == "manual"
                gone = scalar(
                    c,
                    "SELECT count(*) FROM external_records WHERE id = :a",
                    a=doc_record,
                )
                assert gone == 0
                assert (
                    scalar(
                        c, "SELECT count(*) FROM extracted_deadlines WHERE id = :a", a=doc_deadline
                    )
                    == 0
                )
                assert (
                    scalar(c, "SELECT count(*) FROM external_records WHERE id = :a", a=kept_record)
                    == 1
                )
                assert (
                    scalar(
                        c, "SELECT count(*) FROM extracted_deadlines WHERE id = :a", a=kept_deadline
                    )
                    == 1
                )
                assert scalar(c, "SELECT count(*) FROM tasks WHERE id = :a", a=old_task) == 1

                type_check = check_definition(c, "ck_notifications_notification_type")
                for kind in NEW_NOTIFICATION_TYPES:
                    assert f"'{kind}'" not in type_check
                assert "'calendar_change'" in type_check
                activity_check = check_definition(c, "ck_agent_activities_activity_type")
                for kind in NEW_ACTIVITY_TYPES:
                    assert f"'{kind}'" not in activity_check
                for _table, name in SOURCE_CHECKS:
                    definition = check_definition(c, name)
                    assert "'document'" not in definition and "'telegram'" in definition, name

            # The Phase 5 CHECKs are in force again.
            with eng.connect() as c, pytest.raises(IntegrityError, match="notification_type"):
                insert_notification(c, user_id, "digest")
            with eng.connect() as c, pytest.raises(IntegrityError, match="activity_type"):
                insert_activity(c, user_id, "automation_run")
            for table, name in SOURCE_CHECKS[:3]:
                values: dict[str, object] = {"user_id": user_id, "source": "document"}
                if table == "tasks":
                    values["title"] = "t"
                elif table == "projects":
                    values["name"] = "p"
                else:
                    values.update(
                        title="t",
                        starts_at="2026-12-22T09:00:00Z",
                        ends_at="2026-12-22T10:00:00Z",
                    )
                with eng.connect() as c, pytest.raises(IntegrityError, match=name):
                    insert(c, table, **values)

            # --- re-upgrade: same schema as the models, no drift -----------------------------
            command.upgrade(cfg, "head")
            with eng.connect() as c:
                assert set(inspect(c).get_table_names()) == EXPECTED_TABLES | {"alembic_version"}
                context = MigrationContext.configure(c, opts={"compare_type": True})
                assert compare_metadata(context, Base.metadata) == []
                for _table, name in SOURCE_CHECKS:
                    assert "'document'" in check_definition(c, name), name
            command.check(cfg)
        finally:
            eng.dispose()


def test_phase6_downgrade_with_empty_new_tables(server_url: URL) -> None:  # noqa: F811
    with temporary_database(server_url) as url:
        cfg = alembic_config(url)
        command.upgrade(cfg, "head")
        command.downgrade(cfg, "-1")
        command.upgrade(cfg, "head")
        eng = create_engine(url, poolclass=NullPool)
        try:
            with eng.connect() as c:
                context = MigrationContext.configure(c, opts={"compare_type": True})
                assert compare_metadata(context, Base.metadata) == []
        finally:
            eng.dispose()


@pytest.fixture(scope="module")
def head_engine(server_url: URL) -> Iterator[Engine]:  # noqa: F811
    with temporary_database(server_url) as url:
        command.upgrade(alembic_config(url), "head")
        eng = create_engine(url, poolclass=NullPool)
        yield eng
        eng.dispose()


@pytest.mark.parametrize(
    ("table", "index", "fragment"),
    [
        ("automation_runs", "ix_automation_runs_user_id_started_at", "(user_id, started_at DESC)"),
        ("automation_runs", "ix_automation_runs_job_id_started_at", "(job_id, started_at DESC)"),
        (
            "external_changes",
            "ix_external_changes_user_id_observed_at",
            "(user_id, observed_at DESC)",
        ),
        ("daily_reports", "ix_daily_reports_user_id_report_date", "(user_id, report_date DESC)"),
    ],
)
def test_descending_indexes(head_engine: Engine, table: str, index: str, fragment: str) -> None:
    with head_engine.connect() as c:
        indexdef = scalar(
            c,
            "SELECT indexdef FROM pg_indexes WHERE tablename = :t AND indexname = :i",
            t=table,
            i=index,
        )
    assert fragment in str(indexdef)


def test_phase6_timestamps_are_timestamptz(head_engine: Engine) -> None:
    tables = sorted(PHASE6_TABLES)
    with head_engine.connect() as c:
        rows = c.execute(
            text(
                "SELECT table_name, column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = ANY(:t) "
                "AND data_type LIKE 'timestamp%'"
            ),
            {"t": tables},
        ).all()
    assert {r.table_name for r in rows} == set(tables)
    assert {r.data_type for r in rows} == {"timestamp with time zone"}

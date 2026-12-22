"""PostgreSQL-specific behaviour, run against a DISPOSABLE server from $TEST_DATABASE_URL.

Each test module run creates its own throwaway databases (``nexus_pytest_<random>``) on that
server, migrates them with Alembic (URL passed via ``config.attributes``, never read from the
environment) and drops them afterwards. Never point TEST_DATABASE_URL at Neon or any database
whose data matters.
"""

import hashlib
import json
import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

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
from app.database.engine import build_engine
from app.database.health import check_database
from app.database.url import to_sqlalchemy_url
from tests.conftest import TEST_DATABASE_URL_ENV, make_settings
from tests.test_db_models import (
    EXPECTED_CHECKS,
    EXPECTED_INDEXES,
    EXPECTED_TABLES,
    EXPECTED_UNIQUES,
    PHASE6_TABLES,
)

pytestmark = pytest.mark.postgres

ALEMBIC_INI = Path(__file__).resolve().parent.parent / "alembic.ini"


@pytest.fixture(scope="module")
def server_url() -> URL:
    raw = os.environ.get(TEST_DATABASE_URL_ENV)
    if not raw:
        pytest.skip(
            f"{TEST_DATABASE_URL_ENV} is not set; PostgreSQL tests need a disposable server"
        )
    url = to_sqlalchemy_url(raw, env_var=TEST_DATABASE_URL_ENV)
    if url.host and "neon" in url.host:
        pytest.fail(f"{TEST_DATABASE_URL_ENV} must not point at Neon; use a disposable server")
    return url


@contextmanager
def temporary_database(server_url: URL) -> Iterator[URL]:
    name = f"nexus_pytest_{uuid.uuid4().hex[:12]}"
    admin = create_engine(server_url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield server_url.set(database=name)
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def alembic_config(url: URL) -> Config:
    cfg = Config(str(ALEMBIC_INI))
    cfg.attributes["configure_logger"] = False
    cfg.attributes["database_url"] = url.render_as_string(hide_password=False)
    return cfg


@pytest.fixture(scope="module")
def db_url(server_url: URL) -> Iterator[URL]:
    with temporary_database(server_url) as url:
        cfg = alembic_config(url)
        # Robust to whatever state the database is in: go to base, then head.
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")
        yield url


@pytest.fixture(scope="module")
def engine(db_url: URL) -> Iterator[Engine]:
    eng = create_engine(db_url, poolclass=NullPool)
    yield eng
    eng.dispose()


@pytest.fixture
def conn(engine: Engine) -> Iterator[Connection]:
    """A connection whose work is always rolled back."""
    with engine.connect() as connection:
        transaction = connection.begin()
        try:
            yield connection
        finally:
            transaction.rollback()


def insert_user(conn: Connection, email: str = "ada@example.com") -> uuid.UUID:
    user_id = uuid.uuid4()
    conn.execute(
        text("INSERT INTO users (id, email) VALUES (:id, :email)"), {"id": user_id, "email": email}
    )
    return user_id


def insert_task(conn: Connection, user_id: uuid.UUID, **values: object) -> uuid.UUID:
    task_id = uuid.uuid4()
    cols = {"id": task_id, "user_id": user_id, "title": "t", **values}
    conn.execute(
        text(
            f"INSERT INTO tasks ({', '.join(cols)}) "  # noqa: S608  (test-only column names)
            f"VALUES ({', '.join(':' + c for c in cols)})"
        ),
        cols,
    )
    return task_id


POSTGRES_MAX_IDENTIFIER = 63


def pg_identifier(name: str) -> str:
    """The name PostgreSQL ends up with: SQLAlchemy shortens names above 63 characters to
    ``name[:55] + "_" + md5(name)[-4:]`` (deterministically, so metadata and database agree)."""
    if len(name) <= POSTGRES_MAX_IDENTIFIER:
        return name
    digest = hashlib.md5(name.encode(), usedforsecurity=False).hexdigest()[-4:]
    return f"{name[: POSTGRES_MAX_IDENTIFIER - 8]}_{digest}"


def count(conn: Connection, table: str, where: str = "TRUE", **params: object) -> int:
    sql = f"SELECT count(*) FROM {table} WHERE {where}"  # noqa: S608  (test-only)
    return int(conn.execute(text(sql), params).scalar_one())


# --- migrations ----------------------------------------------------------------------------


def test_upgrade_downgrade_upgrade_round_trip(server_url: URL) -> None:
    with temporary_database(server_url) as url:
        cfg = alembic_config(url)
        head = ScriptDirectory.from_config(cfg).get_current_head()
        eng = create_engine(url, poolclass=NullPool)
        try:
            command.upgrade(cfg, "head")
            with eng.connect() as c:
                assert set(inspect(c).get_table_names()) == EXPECTED_TABLES | {"alembic_version"}
                assert c.execute(text("SELECT version_num FROM alembic_version")).scalar() == head

            command.downgrade(cfg, "base")
            with eng.connect() as c:
                assert set(inspect(c).get_table_names()) == {"alembic_version"}
                assert c.execute(text("SELECT count(*) FROM alembic_version")).scalar() == 0

            command.upgrade(cfg, "head")
            with eng.connect() as c:
                assert set(inspect(c).get_table_names()) == EXPECTED_TABLES | {"alembic_version"}
        finally:
            eng.dispose()


def test_no_drift_between_models_and_migrations(engine: Engine) -> None:
    with engine.connect() as c:
        context = MigrationContext.configure(c, opts={"compare_type": True})
        diff = compare_metadata(context, Base.metadata)
    assert diff == []


def test_migrated_schema_has_named_indexes_and_checks(engine: Engine) -> None:
    with engine.connect() as c:
        insp = inspect(c)
        for table, expected in EXPECTED_INDEXES.items():
            names = {i["name"] for i in insp.get_indexes(table)}
            assert expected <= names, table
        for table, expected in EXPECTED_CHECKS.items():
            names = {ck["name"] for ck in insp.get_check_constraints(table)}
            assert names == expected, table
        for table, expected in EXPECTED_UNIQUES.items():
            names = {uq["name"] for uq in insp.get_unique_constraints(table)}
            assert names == {pg_identifier(n) for n in expected}, table
        types = {
            (col["name"]): str(col["type"])
            for col in insp.get_columns("tasks")
            if col["name"] in {"created_at", "due_at", "status"}
        }
    assert types == {
        "created_at": "TIMESTAMP",
        "due_at": "TIMESTAMP",
        "status": "VARCHAR(32)",
    }


def test_timestamp_columns_are_timestamptz(conn: Connection) -> None:
    rows = conn.execute(
        text(
            "SELECT table_name, column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'public' AND data_type LIKE 'timestamp%'"
        )
    ).all()
    assert rows
    assert {r.data_type for r in rows} == {"timestamp with time zone"}


# --- constraints -----------------------------------------------------------------------------


def test_email_unique_case_insensitive(conn: Connection) -> None:
    insert_user(conn, "Ada@Example.com")
    with pytest.raises(IntegrityError, match="uq_users_email_lower"):
        insert_user(conn, "ada@example.COM")


def test_task_scheduled_window_check(conn: Connection) -> None:
    user_id = insert_user(conn)
    start = datetime(2026, 12, 22, 9, tzinfo=UTC)
    insert_task(conn, user_id, scheduled_start_at=start, scheduled_end_at=start + timedelta(1))
    with pytest.raises(IntegrityError, match="ck_tasks_scheduled_window_order"):
        insert_task(conn, user_id, scheduled_start_at=start, scheduled_end_at=start)


def test_task_estimated_minutes_check(conn: Connection) -> None:
    user_id = insert_user(conn)
    with pytest.raises(IntegrityError, match="ck_tasks_estimated_minutes_positive"):
        insert_task(conn, user_id, estimated_minutes=0)


def test_calendar_event_time_order_check(conn: Connection) -> None:
    user_id = insert_user(conn)
    start = datetime(2026, 12, 22, 9, tzinfo=UTC)
    sql = text(
        "INSERT INTO calendar_events (id, user_id, title, starts_at, ends_at) "
        "VALUES (:id, :u, 'e', :s, :e)"
    )
    conn.execute(sql, {"id": uuid.uuid4(), "u": user_id, "s": start, "e": start})  # zero length ok
    with pytest.raises(IntegrityError, match="ck_calendar_events_time_order"):
        conn.execute(
            sql, {"id": uuid.uuid4(), "u": user_id, "s": start, "e": start - timedelta(minutes=1)}
        )


def test_invalid_enum_value_rejected_by_check(conn: Connection) -> None:
    user_id = insert_user(conn)
    with pytest.raises(IntegrityError, match="ck_tasks_task_status"):
        insert_task(conn, user_id, status="TODO")  # uppercase name, not the stored value


def test_integration_unique_per_provider(conn: Connection) -> None:
    user_id = insert_user(conn)
    other_id = insert_user(conn, "other@example.com")
    sql = text("INSERT INTO integrations (id, user_id, provider) VALUES (:id, :u, 'gmail')")
    conn.execute(sql, {"id": uuid.uuid4(), "u": user_id})
    conn.execute(sql, {"id": uuid.uuid4(), "u": other_id})
    with pytest.raises(IntegrityError, match="uq_integrations_user_id_provider"):
        conn.execute(sql, {"id": uuid.uuid4(), "u": user_id})


def test_task_external_id_unique_but_nulls_allowed(conn: Connection) -> None:
    user_id = insert_user(conn)
    insert_task(conn, user_id)
    insert_task(conn, user_id)  # NULL external_id never collides
    insert_task(conn, user_id, source="github", external_id="1")
    with pytest.raises(IntegrityError, match="uq_tasks_user_id_source_external_id"):
        insert_task(conn, user_id, source="github", external_id="1")


def test_user_profile_one_per_user(conn: Connection) -> None:
    user_id = insert_user(conn)
    sql = text("INSERT INTO user_profiles (id, user_id) VALUES (:id, :u)")
    conn.execute(sql, {"id": uuid.uuid4(), "u": user_id})
    with pytest.raises(IntegrityError, match="uq_user_profiles_user_id"):
        conn.execute(sql, {"id": uuid.uuid4(), "u": user_id})


# --- delete behaviour (database level, no ORM) ---------------------------------------------


def test_delete_user_cascades(conn: Connection) -> None:
    user_id = insert_user(conn)
    keep_id = insert_user(conn, "keep@example.com")
    project_id = uuid.uuid4()
    conn.execute(
        text("INSERT INTO projects (id, user_id, name) VALUES (:id, :u, 'p')"),
        {"id": project_id, "u": user_id},
    )
    task_id = insert_task(conn, user_id, project_id=project_id)
    insert_task(conn, user_id, parent_task_id=task_id)
    insert_task(conn, keep_id)
    conn.execute(
        text("INSERT INTO user_profiles (id, user_id) VALUES (:id, :u)"),
        {"id": uuid.uuid4(), "u": user_id},
    )
    conn.execute(
        text("INSERT INTO schedules (id, user_id, plan_date) VALUES (:id, :u, '2026-12-22')"),
        {"id": uuid.uuid4(), "u": user_id},
    )
    conn.execute(
        text(
            "INSERT INTO agent_activities (id, user_id, task_id, agent, action, summary) "
            "VALUES (:id, :u, :t, 'assistant', 'task.create', 's')"
        ),
        {"id": uuid.uuid4(), "u": user_id, "t": task_id},
    )

    conn.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})

    for table in ("user_profiles", "projects", "tasks", "schedules", "agent_activities"):
        assert count(conn, table, "user_id = :u", u=user_id) == 0, table
    assert count(conn, "tasks", "user_id = :u", u=keep_id) == 1


def test_delete_parent_task_cascades_to_subtasks(conn: Connection) -> None:
    user_id = insert_user(conn)
    parent = insert_task(conn, user_id)
    insert_task(conn, user_id, parent_task_id=parent)
    conn.execute(text("DELETE FROM tasks WHERE id = :id"), {"id": parent})
    assert count(conn, "tasks", "user_id = :u", u=user_id) == 0


def test_delete_sets_null_on_optional_references(conn: Connection) -> None:
    user_id = insert_user(conn)
    project_id, integration_id, event_id, activity_id = (uuid.uuid4() for _ in range(4))
    conn.execute(
        text("INSERT INTO projects (id, user_id, name) VALUES (:id, :u, 'p')"),
        {"id": project_id, "u": user_id},
    )
    conn.execute(
        text("INSERT INTO integrations (id, user_id, provider) VALUES (:id, :u, 'github')"),
        {"id": integration_id, "u": user_id},
    )
    task_id = insert_task(conn, user_id, project_id=project_id)
    now = datetime.now(UTC)
    conn.execute(
        text(
            "INSERT INTO calendar_events (id, user_id, integration_id, task_id, title, "
            "starts_at, ends_at) VALUES (:id, :u, :i, :t, 'e', :s, :e)"
        ),
        {"id": event_id, "u": user_id, "i": integration_id, "t": task_id, "s": now, "e": now},
    )
    conn.execute(
        text(
            "INSERT INTO agent_activities (id, user_id, task_id, agent, action, summary) "
            "VALUES (:id, :u, :t, 'assistant', 'x', 's')"
        ),
        {"id": activity_id, "u": user_id, "t": task_id},
    )

    conn.execute(text("DELETE FROM projects WHERE id = :id"), {"id": project_id})
    assert conn.execute(
        text("SELECT project_id FROM tasks WHERE id = :id"), {"id": task_id}
    ).one() == (None,)

    conn.execute(text("DELETE FROM integrations WHERE id = :id"), {"id": integration_id})
    conn.execute(text("DELETE FROM tasks WHERE id = :id"), {"id": task_id})
    assert conn.execute(
        text("SELECT integration_id, task_id FROM calendar_events WHERE id = :id"),
        {"id": event_id},
    ).one() == (None, None)
    assert conn.execute(
        text("SELECT task_id FROM agent_activities WHERE id = :id"), {"id": activity_id}
    ).one() == (None,)


# --- types -----------------------------------------------------------------------------------


def test_server_defaults_and_tz_aware_timestamps(conn: Connection) -> None:
    user_id = insert_user(conn)
    row = conn.execute(
        text("SELECT created_at, updated_at, is_active FROM users WHERE id = :id"),
        {"id": user_id},
    ).one()
    assert row.created_at.tzinfo is not None
    assert row.created_at.utcoffset() is not None
    assert abs(datetime.now(UTC) - row.created_at) < timedelta(minutes=5)
    assert row.is_active is True

    conn.execute(
        text("INSERT INTO user_profiles (id, user_id) VALUES (:id, :u)"),
        {"id": uuid.uuid4(), "u": user_id},
    )
    profile = conn.execute(
        text("SELECT timezone, preferences, autonomy_level FROM user_profiles WHERE user_id = :u"),
        {"u": user_id},
    ).one()
    assert tuple(profile) == ("UTC", {}, "ask_before_acting")


def test_jsonb_columns_round_trip(conn: Connection) -> None:
    user_id = insert_user(conn)
    blocks = [{"start": "09:00", "end": "10:30", "task": "write", "tags": ["deep", "focus"]}]
    conn.execute(
        text(
            "INSERT INTO schedules (id, user_id, plan_date, blocks) "
            "VALUES (:id, :u, '2026-12-22', CAST(:b AS jsonb))"
        ),
        {"id": uuid.uuid4(), "u": user_id, "b": json.dumps(blocks)},
    )
    row = conn.execute(
        text(
            "SELECT blocks, pg_typeof(blocks)::text AS kind, blocks -> 0 ->> 'task' AS first "
            "FROM schedules WHERE user_id = :u"
        ),
        {"u": user_id},
    ).one()
    assert row.blocks == blocks
    assert row.kind == "jsonb"
    assert row.first == "write"


# --- ORM over PostgreSQL via the application engine ------------------------------------------


async def test_app_engine_health_and_orm_crud(db_url: URL) -> None:
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.models import Schedule, Task, TaskStatus, User

    settings = make_settings(database_url=db_url.render_as_string(hide_password=False))
    engine = build_engine(settings)
    try:
        info = await check_database(engine)
        assert info.database == db_url.database

        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            user = User(email=f"orm-{uuid.uuid4().hex[:8]}@example.com")
            session.add(user)
            session.add(Task(user=user, title="orm", status=TaskStatus.DONE))
            session.add(
                Schedule(
                    user=user,
                    plan_date=datetime(2026, 12, 22).date(),
                    blocks=[{"k": [1, 2, {"n": None}]}],
                )
            )
            await session.commit()

            task = (await session.execute(select(Task).where(Task.user_id == user.id))).scalar_one()
            assert task.status is TaskStatus.DONE
            await session.refresh(task)
            assert task.created_at.tzinfo is not None
            schedule = (
                await session.execute(select(Schedule).where(Schedule.user_id == user.id))
            ).scalar_one()
            assert schedule.blocks == [{"k": [1, 2, {"n": None}]}]

            await session.delete(user)
            await session.commit()
            remaining = (
                (await session.execute(select(Task).where(Task.user_id == user.id))).scalars().all()
            )
            assert remaining == []
    finally:
        await engine.dispose()


# --- Phase 3: conversations, messages, approvals ---------------------------------------------


def insert_conversation(conn: Connection, user_id: uuid.UUID) -> uuid.UUID:
    conversation_id = uuid.uuid4()
    conn.execute(
        text("INSERT INTO conversations (id, user_id) VALUES (:id, :u)"),
        {"id": conversation_id, "u": user_id},
    )
    return conversation_id


def insert_message(
    conn: Connection, conversation_id: uuid.UUID, sequence: int, role: str = "user"
) -> uuid.UUID:
    message_id = uuid.uuid4()
    conn.execute(
        text("INSERT INTO messages (id, conversation_id, sequence, role) VALUES (:id, :c, :s, :r)"),
        {"id": message_id, "c": conversation_id, "s": sequence, "r": role},
    )
    return message_id


def insert_approval(
    conn: Connection,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID | None = None,
    status: str = "pending",
) -> uuid.UUID:
    approval_id = uuid.uuid4()
    conn.execute(
        text(
            "INSERT INTO approval_requests "
            "(id, user_id, conversation_id, action, tool_name, arguments, status, expires_at) "
            "VALUES (:id, :u, :c, 'a', 't', CAST('{}' AS jsonb), :st, now())"
        ),
        {"id": approval_id, "u": user_id, "c": conversation_id, "st": status},
    )
    return approval_id


def test_phase3_server_defaults(conn: Connection) -> None:
    user_id = insert_user(conn)
    conversation_id = insert_conversation(conn, user_id)
    insert_message(conn, conversation_id, 1)
    insert_approval(conn, user_id)
    conn.execute(
        text(
            "INSERT INTO agent_activities (id, user_id, agent, action, summary) "
            "VALUES (:id, :u, 'assistant', 'x', 's')"
        ),
        {"id": uuid.uuid4(), "u": user_id},
    )
    conversation = conn.execute(
        text("SELECT status, message_count, last_message_at FROM conversations WHERE id = :id"),
        {"id": conversation_id},
    ).one()
    assert tuple(conversation) == ("active", 0, None)
    message = conn.execute(
        text(
            "SELECT content, metadata, pg_typeof(metadata)::text AS kind, token_usage "
            "FROM messages WHERE conversation_id = :c"
        ),
        {"c": conversation_id},
    ).one()
    assert tuple(message) == ("", {}, "jsonb", None)
    activity = conn.execute(
        text("SELECT activity_type, conversation_id, tool_name, duration_ms FROM agent_activities")
    ).one()
    assert tuple(activity) == ("tool_execution", None, None, None)


def test_message_sequence_unique_per_conversation(conn: Connection) -> None:
    user_id = insert_user(conn)
    first = insert_conversation(conn, user_id)
    second = insert_conversation(conn, user_id)
    insert_message(conn, first, 1)
    insert_message(conn, second, 1)  # same sequence in another conversation is fine
    with pytest.raises(IntegrityError, match="uq_messages_conversation_id_sequence"):
        insert_message(conn, first, 1)


@pytest.mark.parametrize(
    ("statement", "constraint"),
    [
        (
            "INSERT INTO conversations (id, user_id, status) VALUES (:id, :u, 'deleted')",
            "ck_conversations_conversation_status",
        ),
        (
            "INSERT INTO approval_requests (id, user_id, action, tool_name, arguments, status, "
            "expires_at) VALUES (:id, :u, 'a', 't', CAST('{}' AS jsonb), 'PENDING', now())",
            "ck_approval_requests_approval_status",
        ),
        (
            "INSERT INTO agent_activities (id, user_id, agent, action, summary, activity_type) "
            "VALUES (:id, :u, 'assistant', 'x', 's', 'chat')",
            "ck_agent_activities_activity_type",
        ),
    ],
)
def test_phase3_enum_checks(conn: Connection, statement: str, constraint: str) -> None:
    user_id = insert_user(conn)
    with pytest.raises(IntegrityError, match=constraint):
        conn.execute(text(statement), {"id": uuid.uuid4(), "u": user_id})


def test_message_role_check(conn: Connection) -> None:
    conversation_id = insert_conversation(conn, insert_user(conn))
    with pytest.raises(IntegrityError, match="ck_messages_message_role"):
        insert_message(conn, conversation_id, 1, role="function")


def test_delete_conversation_cascades_messages_and_nulls_references(conn: Connection) -> None:
    user_id = insert_user(conn)
    conversation_id = insert_conversation(conn, user_id)
    insert_message(conn, conversation_id, 1)
    insert_message(conn, conversation_id, 2, role="assistant")
    approval_id = insert_approval(conn, user_id, conversation_id)
    activity_id = uuid.uuid4()
    conn.execute(
        text(
            "INSERT INTO agent_activities (id, user_id, conversation_id, agent, action, summary) "
            "VALUES (:id, :u, :c, 'assistant', 'x', 's')"
        ),
        {"id": activity_id, "u": user_id, "c": conversation_id},
    )

    conn.execute(text("DELETE FROM conversations WHERE id = :id"), {"id": conversation_id})

    assert count(conn, "messages", "conversation_id = :c", c=conversation_id) == 0
    assert conn.execute(
        text("SELECT conversation_id FROM approval_requests WHERE id = :id"), {"id": approval_id}
    ).one() == (None,)
    assert conn.execute(
        text("SELECT conversation_id FROM agent_activities WHERE id = :id"), {"id": activity_id}
    ).one() == (None,)


def test_delete_user_cascades_phase3_rows(conn: Connection) -> None:
    user_id = insert_user(conn)
    keep_id = insert_user(conn, "keep@example.com")
    conversation_id = insert_conversation(conn, user_id)
    insert_message(conn, conversation_id, 1)
    insert_approval(conn, user_id, conversation_id)
    kept_conversation = insert_conversation(conn, keep_id)
    insert_approval(conn, keep_id, kept_conversation)

    conn.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})

    assert count(conn, "conversations", "user_id = :u", u=user_id) == 0
    assert count(conn, "approval_requests", "user_id = :u", u=user_id) == 0
    assert count(conn, "messages", "conversation_id = :c", c=conversation_id) == 0
    assert count(conn, "conversations", "user_id = :u", u=keep_id) == 1
    assert count(conn, "approval_requests", "user_id = :u", u=keep_id) == 1


def test_conversation_index_is_descending_on_last_message(conn: Connection) -> None:
    indexdef = conn.execute(
        text(
            "SELECT indexdef FROM pg_indexes "
            "WHERE indexname = 'ix_conversations_user_id_last_message_at'"
        )
    ).scalar_one()
    assert "(user_id, last_message_at DESC)" in indexdef


def test_phase3_migration_downgrade_removes_only_phase3(server_url: URL) -> None:
    with temporary_database(server_url) as url:
        cfg = alembic_config(url)
        eng = create_engine(url, poolclass=NullPool)
        try:
            command.upgrade(cfg, "head")
            command.downgrade(cfg, "6fe2bb289b8d")
            with eng.connect() as c:
                insp = inspect(c)
                tables = set(insp.get_table_names())
                assert not tables & {"conversations", "messages", "approval_requests"}
                columns = {col["name"] for col in insp.get_columns("agent_activities")}
                assert not columns & {
                    "conversation_id",
                    "activity_type",
                    "tool_name",
                    "duration_ms",
                }
            command.upgrade(cfg, "head")
            with eng.connect() as c:
                assert set(inspect(c).get_table_names()) == EXPECTED_TABLES | {"alembic_version"}
        finally:
            eng.dispose()


# --- Phase 4: Telegram channel and notifications ---------------------------------------------

PHASE3_REVISION = "2a37b101d4a5"
PHASE4_TABLES = {"telegram_accounts", "telegram_link_codes", "telegram_updates", "notifications"}
PHASE5_TABLES = {
    "oauth_states",
    "integration_sync_states",
    "external_records",
    "extracted_deadlines",
    "weather_cache",
}
BIG_TELEGRAM_ID = 2**31 + 12_345  # beyond a 32-bit INTEGER
# (table, CHECK constraint) pairs whose messaging value changed from whatsapp to telegram.
MESSAGING_CHECKS = [
    ("integrations", "ck_integrations_integration_provider"),
    ("projects", "ck_projects_project_source"),
    ("tasks", "ck_tasks_task_source"),
    ("calendar_events", "ck_calendar_events_calendar_event_source"),
]


def insert_telegram_account(
    conn: Connection,
    user_id: uuid.UUID,
    telegram_user_id: int,
    conversation_id: uuid.UUID | None = None,
) -> uuid.UUID:
    account_id = uuid.uuid4()
    conn.execute(
        text(
            "INSERT INTO telegram_accounts "
            "(id, user_id, telegram_user_id, telegram_chat_id, linked_at, conversation_id) "
            "VALUES (:id, :u, :tg, :tg, now(), :c)"
        ),
        {"id": account_id, "u": user_id, "tg": telegram_user_id, "c": conversation_id},
    )
    return account_id


def insert_link_code(conn: Connection, user_id: uuid.UUID) -> uuid.UUID:
    code_id = uuid.uuid4()
    conn.execute(
        text(
            "INSERT INTO telegram_link_codes (id, user_id, code_hash, expires_at) "
            "VALUES (:id, :u, :h, now() + interval '10 minutes')"
        ),
        {"id": code_id, "u": user_id, "h": uuid.uuid4().hex * 2},
    )
    return code_id


def insert_update(
    conn: Connection, update_id: int, telegram_user_id: int | None = None
) -> uuid.UUID:
    row_id = uuid.uuid4()
    conn.execute(
        text(
            "INSERT INTO telegram_updates (id, telegram_update_id, update_type, telegram_user_id) "
            "VALUES (:id, :upd, 'message', :tg)"
        ),
        {"id": row_id, "upd": update_id, "tg": telegram_user_id},
    )
    return row_id


def insert_notification(
    conn: Connection, user_id: uuid.UUID, dedupe_key: str | None = None
) -> uuid.UUID:
    notification_id = uuid.uuid4()
    conn.execute(
        text(
            "INSERT INTO notifications "
            "(id, user_id, channel, notification_type, title, message, dedupe_key) "
            "VALUES (:id, :u, 'telegram', 'test', 't', 'm', :k)"
        ),
        {"id": notification_id, "u": user_id, "k": dedupe_key},
    )
    return notification_id


def check_definition(c: Connection, name: str) -> str:
    return str(
        c.execute(
            text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"),
            {"n": name},
        ).scalar_one()
    )


def test_phase4_downgrade_removes_only_phase4_and_reupgrades(server_url: URL) -> None:
    with temporary_database(server_url) as url:
        cfg = alembic_config(url)
        eng = create_engine(url, poolclass=NullPool)
        try:
            command.upgrade(cfg, "head")
            command.downgrade(cfg, PHASE3_REVISION)
            with eng.connect() as c:
                insp = inspect(c)
                assert set(insp.get_table_names()) == (
                    EXPECTED_TABLES - PHASE4_TABLES - PHASE5_TABLES - PHASE6_TABLES
                ) | {"alembic_version"}
                assert "channel" not in {col["name"] for col in insp.get_columns("conversations")}
                for _table, name in MESSAGING_CHECKS:
                    definition = check_definition(c, name)
                    assert "'whatsapp'" in definition and "'telegram'" not in definition, name
            command.upgrade(cfg, "head")
            with eng.connect() as c:
                assert set(inspect(c).get_table_names()) == EXPECTED_TABLES | {"alembic_version"}
                for _table, name in MESSAGING_CHECKS:
                    definition = check_definition(c, name)
                    assert "'telegram'" in definition and "'whatsapp'" not in definition, name
                context = MigrationContext.configure(c, opts={"compare_type": True})
                assert compare_metadata(context, Base.metadata) == []
        finally:
            eng.dispose()


def test_whatsapp_rows_become_telegram_and_revert(server_url: URL) -> None:
    with temporary_database(server_url) as url:
        cfg = alembic_config(url)
        eng = create_engine(url, poolclass=NullPool)
        try:
            command.upgrade(cfg, PHASE3_REVISION)
            with eng.begin() as c:
                user_id = insert_user(c)
                task_id = insert_task(c, user_id, source="whatsapp", external_id="wa-1")
                kept_id = insert_task(c, user_id, source="github", external_id="gh-1")
                project_id, event_id, integration_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
                c.execute(
                    text(
                        "INSERT INTO projects (id, user_id, name, source) "
                        "VALUES (:id, :u, 'p', 'whatsapp')"
                    ),
                    {"id": project_id, "u": user_id},
                )
                c.execute(
                    text(
                        "INSERT INTO calendar_events (id, user_id, title, starts_at, ends_at, "
                        "source) VALUES (:id, :u, 'e', now(), now(), 'whatsapp')"
                    ),
                    {"id": event_id, "u": user_id},
                )
                c.execute(
                    text(
                        "INSERT INTO integrations (id, user_id, provider) "
                        "VALUES (:id, :u, 'whatsapp')"
                    ),
                    {"id": integration_id, "u": user_id},
                )

            def values() -> dict[str, str]:
                with eng.connect() as c:
                    return {
                        "task": c.execute(
                            text("SELECT source FROM tasks WHERE id = :id"), {"id": task_id}
                        ).scalar_one(),
                        "kept": c.execute(
                            text("SELECT source FROM tasks WHERE id = :id"), {"id": kept_id}
                        ).scalar_one(),
                        "project": c.execute(
                            text("SELECT source FROM projects WHERE id = :id"), {"id": project_id}
                        ).scalar_one(),
                        "event": c.execute(
                            text("SELECT source FROM calendar_events WHERE id = :id"),
                            {"id": event_id},
                        ).scalar_one(),
                        "integration": c.execute(
                            text("SELECT provider FROM integrations WHERE id = :id"),
                            {"id": integration_id},
                        ).scalar_one(),
                    }

            command.upgrade(cfg, "head")
            assert values() == {
                "task": "telegram",
                "kept": "github",
                "project": "telegram",
                "event": "telegram",
                "integration": "telegram",
            }

            command.downgrade(cfg, PHASE3_REVISION)
            assert values() == {
                "task": "whatsapp",
                "kept": "github",
                "project": "whatsapp",
                "event": "whatsapp",
                "integration": "whatsapp",
            }
        finally:
            eng.dispose()


@pytest.mark.parametrize(
    ("statement", "constraint"),
    [
        (
            "INSERT INTO integrations (id, user_id, provider) VALUES (:id, :u, 'whatsapp')",
            "ck_integrations_integration_provider",
        ),
        (
            "INSERT INTO projects (id, user_id, name, source) VALUES (:id, :u, 'p', 'whatsapp')",
            "ck_projects_project_source",
        ),
        (
            "INSERT INTO tasks (id, user_id, title, source) VALUES (:id, :u, 't', 'whatsapp')",
            "ck_tasks_task_source",
        ),
        (
            "INSERT INTO calendar_events (id, user_id, title, starts_at, ends_at, source) "
            "VALUES (:id, :u, 'e', now(), now(), 'whatsapp')",
            "ck_calendar_events_calendar_event_source",
        ),
    ],
)
def test_whatsapp_rejected_after_upgrade(conn: Connection, statement: str, constraint: str) -> None:
    user_id = insert_user(conn)
    with pytest.raises(IntegrityError, match=constraint):
        conn.execute(text(statement), {"id": uuid.uuid4(), "u": user_id})


def test_telegram_accepted_as_provider_and_source(conn: Connection) -> None:
    user_id = insert_user(conn)
    conn.execute(
        text("INSERT INTO integrations (id, user_id, provider) VALUES (:id, :u, 'telegram')"),
        {"id": uuid.uuid4(), "u": user_id},
    )
    insert_task(conn, user_id, source="telegram")
    assert count(conn, "tasks", "source = 'telegram' AND user_id = :u", u=user_id) == 1


@pytest.mark.parametrize(
    ("statement", "constraint"),
    [
        (
            "INSERT INTO conversations (id, user_id, channel) VALUES (:id, :u, 'whatsapp')",
            "ck_conversations_conversation_channel",
        ),
        (
            "INSERT INTO notifications (id, user_id, channel, notification_type, title, message) "
            "VALUES (:id, :u, 'email', 'test', 't', 'm')",
            "ck_notifications_notification_channel",
        ),
        (
            "INSERT INTO notifications (id, user_id, channel, notification_type, title, message) "
            "VALUES (:id, :u, 'telegram', 'spam', 't', 'm')",
            "ck_notifications_notification_type",
        ),
        (
            "INSERT INTO notifications "
            "(id, user_id, channel, notification_type, title, message, status) "
            "VALUES (:id, :u, 'telegram', 'test', 't', 'm', 'delivered')",
            "ck_notifications_notification_status",
        ),
        (
            "INSERT INTO telegram_updates (id, telegram_update_id, update_type, processing_status) "
            "VALUES (:id, 1, 'message', 'done')",
            "ck_telegram_updates_telegram_update_status",
        ),
    ],
)
def test_phase4_enum_checks(conn: Connection, statement: str, constraint: str) -> None:
    user_id = insert_user(conn)
    with pytest.raises(IntegrityError, match=constraint):
        conn.execute(text(statement), {"id": uuid.uuid4(), "u": user_id})


def test_telegram_update_id_unique(conn: Connection) -> None:
    insert_update(conn, BIG_TELEGRAM_ID)
    insert_update(conn, BIG_TELEGRAM_ID + 1)
    with pytest.raises(IntegrityError, match="uq_telegram_updates_telegram_update_id"):
        insert_update(conn, BIG_TELEGRAM_ID)


def test_telegram_user_id_unique_across_users(conn: Connection) -> None:
    insert_telegram_account(conn, insert_user(conn), BIG_TELEGRAM_ID)
    other = insert_user(conn, "other@example.com")
    with pytest.raises(IntegrityError, match="uq_telegram_accounts_telegram_user_id"):
        insert_telegram_account(conn, other, BIG_TELEGRAM_ID)


def test_one_telegram_account_per_user(conn: Connection) -> None:
    user_id = insert_user(conn)
    insert_telegram_account(conn, user_id, BIG_TELEGRAM_ID)
    with pytest.raises(IntegrityError, match="uq_telegram_accounts_user_id"):
        insert_telegram_account(conn, user_id, BIG_TELEGRAM_ID + 1)


def test_link_code_hash_unique(conn: Connection) -> None:
    user_id = insert_user(conn)
    sql = text(
        "INSERT INTO telegram_link_codes (id, user_id, code_hash, expires_at) "
        "VALUES (:id, :u, 'same-hash', now())"
    )
    conn.execute(sql, {"id": uuid.uuid4(), "u": user_id})
    with pytest.raises(IntegrityError, match="uq_telegram_link_codes_code_hash"):
        conn.execute(sql, {"id": uuid.uuid4(), "u": user_id})


def test_notification_dedupe_unique_per_user_nulls_allowed(conn: Connection) -> None:
    user_id = insert_user(conn)
    other = insert_user(conn, "other@example.com")
    insert_notification(conn, user_id)
    insert_notification(conn, user_id)  # NULL dedupe_key never collides
    insert_notification(conn, user_id, "approval:1")
    insert_notification(conn, other, "approval:1")  # same key for another user is fine
    assert count(conn, "notifications", "user_id = :u", u=user_id) == 3
    with pytest.raises(IntegrityError, match="uq_notifications_user_id_dedupe_key"):
        insert_notification(conn, user_id, "approval:1")


def test_phase4_server_defaults(conn: Connection) -> None:
    user_id = insert_user(conn)
    conversation_id = insert_conversation(conn, user_id)
    account_id = insert_telegram_account(conn, user_id, BIG_TELEGRAM_ID)
    update_id = insert_update(conn, 1)
    notification_id = insert_notification(conn, user_id)
    code_id = insert_link_code(conn, user_id)

    assert conn.execute(
        text("SELECT channel FROM conversations WHERE id = :id"), {"id": conversation_id}
    ).one() == ("api",)
    account = conn.execute(
        text("SELECT is_active, created_at, updated_at FROM telegram_accounts WHERE id = :id"),
        {"id": account_id},
    ).one()
    assert account.is_active is True and account.created_at.tzinfo is not None
    update = conn.execute(
        text(
            "SELECT processing_status, attempts, outcome, processed_at "
            "FROM telegram_updates WHERE id = :id"
        ),
        {"id": update_id},
    ).one()
    assert tuple(update) == ("processing", 1, None, None)
    notification = conn.execute(
        text(
            "SELECT status, attempts, payload, pg_typeof(payload)::text AS kind, dedupe_key, "
            "sent_at FROM notifications WHERE id = :id"
        ),
        {"id": notification_id},
    ).one()
    assert tuple(notification) == ("queued", 0, {}, "jsonb", None, None)
    code = conn.execute(
        text("SELECT used_at, revoked_at, created_at FROM telegram_link_codes WHERE id = :id"),
        {"id": code_id},
    ).one()
    assert code.used_at is None and code.revoked_at is None and code.created_at is not None


def test_bigint_holds_large_telegram_ids(conn: Connection) -> None:
    huge = 2**53 + 7  # far beyond INTEGER; Telegram ids can exceed 2^31
    user_id = insert_user(conn)
    insert_telegram_account(conn, user_id, huge)
    insert_update(conn, huge, telegram_user_id=huge)
    conn.execute(
        text("UPDATE telegram_link_codes SET used_by_telegram_user_id = :tg WHERE id = :id"),
        {"tg": huge, "id": insert_link_code(conn, user_id)},
    )
    assert conn.execute(
        text("SELECT telegram_user_id, telegram_chat_id FROM telegram_accounts WHERE user_id = :u"),
        {"u": user_id},
    ).one() == (huge, huge)
    assert conn.execute(
        text("SELECT telegram_update_id, telegram_user_id FROM telegram_updates")
    ).one() == (huge, huge)
    assert (
        conn.execute(
            text("SELECT used_by_telegram_user_id FROM telegram_link_codes WHERE user_id = :u"),
            {"u": user_id},
        ).scalar_one()
        == huge
    )
    types = {
        (r.table_name, r.column_name): r.data_type
        for r in conn.execute(
            text(
                "SELECT table_name, column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = 'public' AND column_name IN "
                "('telegram_user_id', 'telegram_chat_id', 'telegram_update_id', "
                "'used_by_telegram_user_id')"
            )
        )
    }
    assert types == {
        ("telegram_accounts", "telegram_user_id"): "bigint",
        ("telegram_accounts", "telegram_chat_id"): "bigint",
        ("telegram_updates", "telegram_update_id"): "bigint",
        ("telegram_updates", "telegram_user_id"): "bigint",
        ("telegram_link_codes", "used_by_telegram_user_id"): "bigint",
    }


def test_delete_user_cascades_phase4_rows(conn: Connection) -> None:
    user_id = insert_user(conn)
    keep_id = insert_user(conn, "keep@example.com")
    insert_telegram_account(conn, user_id, BIG_TELEGRAM_ID, insert_conversation(conn, user_id))
    insert_link_code(conn, user_id)
    insert_notification(conn, user_id, "k")
    insert_telegram_account(conn, keep_id, BIG_TELEGRAM_ID + 1)
    insert_link_code(conn, keep_id)
    insert_notification(conn, keep_id, "k")
    insert_update(conn, 42, telegram_user_id=BIG_TELEGRAM_ID)

    conn.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})

    for table in ("telegram_accounts", "telegram_link_codes", "notifications"):
        assert count(conn, table, "user_id = :u", u=user_id) == 0, table
        assert count(conn, table, "user_id = :u", u=keep_id) == 1, table
    # Updates are a ledger keyed by Telegram id, not by user: they survive.
    assert count(conn, "telegram_updates") == 1


def test_delete_conversation_nulls_telegram_account_conversation(conn: Connection) -> None:
    user_id = insert_user(conn)
    conversation_id = insert_conversation(conn, user_id)
    account_id = insert_telegram_account(conn, user_id, BIG_TELEGRAM_ID, conversation_id)
    conn.execute(text("DELETE FROM conversations WHERE id = :id"), {"id": conversation_id})
    assert conn.execute(
        text("SELECT conversation_id, is_active FROM telegram_accounts WHERE id = :id"),
        {"id": account_id},
    ).one() == (None, True)


def test_notification_index_is_descending_on_created_at(conn: Connection) -> None:
    indexdef = conn.execute(
        text(
            "SELECT indexdef FROM pg_indexes "
            "WHERE indexname = 'ix_notifications_user_id_created_at'"
        )
    ).scalar_one()
    assert "(user_id, created_at DESC)" in indexdef


def test_alembic_check_reports_no_drift(db_url: URL) -> None:
    command.check(alembic_config(db_url))  # raises AutogenerateDiffsDetected on drift


# --- Phase 5: Google integrations, external records, deadlines, weather ------------------------

PHASE4_REVISION = "915d319284b0"
PHASE5_REVISION = "771c97982c18"
PHASE5_CALENDAR_COLUMNS = {
    "category",
    "category_source",
    "status",
    "calendar_id",
    "html_link",
    "timezone",
    "recurring_event_id",
    "external_updated_at",
}
NEW_NOTIFICATION_TYPES = ("assignment", "email", "deadline", "calendar_change")


def insert_integration(conn: Connection, user_id: uuid.UUID, provider: str) -> uuid.UUID:
    integration_id = uuid.uuid4()
    conn.execute(
        text("INSERT INTO integrations (id, user_id, provider) VALUES (:id, :u, :p)"),
        {"id": integration_id, "u": user_id, "p": provider},
    )
    return integration_id


def insert_typed_notification(conn: Connection, user_id: uuid.UUID, kind: str) -> uuid.UUID:
    notification_id = uuid.uuid4()
    conn.execute(
        text(
            "INSERT INTO notifications (id, user_id, channel, notification_type, title, message) "
            "VALUES (:id, :u, 'telegram', :k, 't', 'm')"
        ),
        {"id": notification_id, "u": user_id, "k": kind},
    )
    return notification_id


def test_phase5_revision_follows_phase4() -> None:
    # Phase 6 is head now (tests/test_migration_phase6.py checks it).
    cfg = Config(str(ALEMBIC_INI))
    script = ScriptDirectory.from_config(cfg)
    revision = script.get_revision(PHASE5_REVISION)
    assert revision is not None and revision.down_revision == PHASE4_REVISION


def test_phase5_downgrade_cleans_data_removes_schema_and_reupgrades(server_url: URL) -> None:
    with temporary_database(server_url) as url:
        cfg = alembic_config(url)
        eng = create_engine(url, poolclass=NullPool)
        try:
            command.upgrade(cfg, "head")
            with eng.begin() as c:
                user_id = insert_user(c)
                google_id = insert_integration(c, user_id, "google")
                github_id = insert_integration(c, user_id, "github")
                c.execute(
                    text(
                        "UPDATE integrations SET encrypted_credentials = 'ciphertext' "
                        "WHERE id = :id"
                    ),
                    {"id": google_id},
                )
                c.execute(
                    text(
                        "INSERT INTO integration_sync_states (id, integration_id, user_id, "
                        "resource) VALUES (:id, :i, :u, 'gmail')"
                    ),
                    {"id": uuid.uuid4(), "i": google_id, "u": user_id},
                )
                new_ids = {
                    kind: insert_typed_notification(c, user_id, kind)
                    for kind in NEW_NOTIFICATION_TYPES
                }
                kept_ids = {
                    kind: insert_typed_notification(c, user_id, kind)
                    for kind in ("test", "reminder", "approval_request")
                }

            command.downgrade(cfg, PHASE4_REVISION)
            with eng.connect() as c:
                insp = inspect(c)
                assert set(insp.get_table_names()) == (
                    EXPECTED_TABLES - PHASE5_TABLES - PHASE6_TABLES
                ) | {"alembic_version"}
                calendar_columns = {col["name"] for col in insp.get_columns("calendar_events")}
                assert not calendar_columns & PHASE5_CALENDAR_COLUMNS
                assert "settings" not in {col["name"] for col in insp.get_columns("integrations")}
                assert "ck_calendar_events_event_category" not in {
                    ck["name"] for ck in insp.get_check_constraints("calendar_events")
                }
                # The Google connection cannot exist before Phase 5: it is deleted.
                providers = c.execute(
                    text("SELECT id, provider FROM integrations WHERE user_id = :u"),
                    {"u": user_id},
                ).all()
                assert [(r.id, r.provider) for r in providers] == [(github_id, "github")]
                for nid in new_ids.values():
                    assert (
                        c.execute(
                            text("SELECT notification_type FROM notifications WHERE id = :id"),
                            {"id": nid},
                        ).scalar_one()
                        == "system"
                    )
                for kind, nid in kept_ids.items():
                    assert (
                        c.execute(
                            text("SELECT notification_type FROM notifications WHERE id = :id"),
                            {"id": nid},
                        ).scalar_one()
                        == kind
                    )
                provider_check = check_definition(c, "ck_integrations_integration_provider")
                assert "'google'" not in provider_check and "'gmail'" in provider_check
                type_check = check_definition(c, "ck_notifications_notification_type")
                for kind in NEW_NOTIFICATION_TYPES:
                    assert f"'{kind}'" not in type_check
                assert "'approval_result'" in type_check
            # The Phase 4 CHECKs are back in force.
            with (
                eng.connect() as c,
                pytest.raises(IntegrityError, match="ck_integrations_integration_provider"),
            ):
                insert_integration(c, user_id, "google")
            with (
                eng.connect() as c,
                pytest.raises(IntegrityError, match="ck_notifications_notification_type"),
            ):
                insert_typed_notification(c, user_id, "deadline")

            command.upgrade(cfg, "head")
            with eng.connect() as c:
                assert set(inspect(c).get_table_names()) == EXPECTED_TABLES | {"alembic_version"}
                context = MigrationContext.configure(c, opts={"compare_type": True})
                assert compare_metadata(context, Base.metadata) == []
                # Existing rows got the server defaults of the new columns.
                assert (
                    c.execute(
                        text("SELECT settings FROM integrations WHERE id = :id"), {"id": github_id}
                    ).scalar_one()
                    == {}
                )
        finally:
            eng.dispose()


def test_phase5_existing_calendar_events_get_defaults_on_upgrade(server_url: URL) -> None:
    with temporary_database(server_url) as url:
        cfg = alembic_config(url)
        eng = create_engine(url, poolclass=NullPool)
        try:
            command.upgrade(cfg, PHASE4_REVISION)
            event_id = uuid.uuid4()
            with eng.begin() as c:
                user_id = insert_user(c)
                c.execute(
                    text(
                        "INSERT INTO calendar_events (id, user_id, title, starts_at, ends_at) "
                        "VALUES (:id, :u, 'e', now(), now())"
                    ),
                    {"id": event_id, "u": user_id},
                )
            command.upgrade(cfg, "head")
            with eng.connect() as c:
                row = c.execute(
                    text(
                        "SELECT category, category_source, status, calendar_id, timezone "
                        "FROM calendar_events WHERE id = :id"
                    ),
                    {"id": event_id},
                ).one()
            assert tuple(row) == ("other", "default", "confirmed", None, None)
        finally:
            eng.dispose()


def test_phase5_new_enum_values_accepted_at_head(conn: Connection) -> None:
    user_id = insert_user(conn)
    insert_integration(conn, user_id, "google")
    for kind in NEW_NOTIFICATION_TYPES:
        insert_typed_notification(conn, user_id, kind)
    assert count(conn, "notifications", "user_id = :u", u=user_id) == len(NEW_NOTIFICATION_TYPES)
    assert count(conn, "integrations", "provider = 'google' AND user_id = :u", u=user_id) == 1


@pytest.mark.parametrize(
    ("statement", "constraint"),
    [
        (
            "INSERT INTO calendar_events (id, user_id, title, starts_at, ends_at, category) "
            "VALUES (:id, :u, 'e', now(), now(), 'school')",
            "ck_calendar_events_event_category",
        ),
        (
            "INSERT INTO oauth_states (id, user_id, provider, state_hash, "
            "encrypted_code_verifier, expires_at) VALUES (:id, :u, 'facebook', 'h', 'v', now())",
            "ck_oauth_states_oauth_state_provider",
        ),
        (
            "INSERT INTO external_records (id, user_id, source, record_type, external_id, title, "
            "first_seen_at, last_seen_at) "
            "VALUES (:id, :u, 'outlook', 'email', 'x', 't', now(), now())",
            "ck_external_records_external_record_source",
        ),
        (
            "INSERT INTO external_records (id, user_id, source, record_type, external_id, title, "
            "first_seen_at, last_seen_at) "
            "VALUES (:id, :u, 'gmail', 'EMAIL', 'x', 't', now(), now())",
            "ck_external_records_external_record_type",
        ),
        (
            "INSERT INTO extracted_deadlines (id, user_id, source, source_external_id, extractor, "
            "title, due_at, confidence, verification, extracted_at) "
            "VALUES (:id, :u, 'gmail', 'x', 'e', 't', now(), 0.5, 'guessed', now())",
            "ck_extracted_deadlines_deadline_verification",
        ),
        (
            "INSERT INTO extracted_deadlines (id, user_id, source, source_external_id, extractor, "
            "title, due_at, confidence, verification, status, extracted_at) "
            "VALUES (:id, :u, 'gmail', 'x', 'e', 't', now(), 0.5, 'inferred', 'done', now())",
            "ck_extracted_deadlines_deadline_status",
        ),
        (
            "INSERT INTO extracted_deadlines (id, user_id, source, source_external_id, extractor, "
            "title, due_at, confidence, verification, extracted_at) "
            "VALUES (:id, :u, 'whatsapp', 'x', 'e', 't', now(), 0.5, 'inferred', now())",
            "ck_extracted_deadlines_deadline_source",
        ),
        (
            "INSERT INTO extracted_deadlines (id, user_id, source, source_external_id, extractor, "
            "title, due_at, confidence, verification, extracted_at) "
            "VALUES (:id, :u, 'gmail', 'x', 'e', 't', now(), 1.01, 'inferred', now())",
            "ck_extracted_deadlines_confidence_range",
        ),
    ],
)
def test_phase5_checks(conn: Connection, statement: str, constraint: str) -> None:
    user_id = insert_user(conn)
    with pytest.raises(IntegrityError, match=constraint):
        conn.execute(text(statement), {"id": uuid.uuid4(), "u": user_id})


def test_phase5_long_unique_name_is_shortened_consistently(conn: Connection) -> None:
    long_name = "uq_extracted_deadlines_user_id_source_source_external_id_extractor"
    assert len(long_name) > POSTGRES_MAX_IDENTIFIER
    stored = conn.execute(
        text("SELECT conname FROM pg_constraint WHERE conname LIKE 'uq_extracted_deadlines%'")
    ).scalar_one()
    assert stored == pg_identifier(long_name)
    user_id = insert_user(conn)
    sql = text(
        "INSERT INTO extracted_deadlines (id, user_id, source, source_external_id, extractor, "
        "title, due_at, confidence, verification, extracted_at) "
        "VALUES (:id, :u, 'gmail', 'm1', 'email_date_pattern', 't', now(), 0.4, 'inferred', now())"
    )
    conn.execute(sql, {"id": uuid.uuid4(), "u": user_id})
    with pytest.raises(IntegrityError, match=stored):
        conn.execute(sql, {"id": uuid.uuid4(), "u": user_id})


def test_phase5_server_defaults_and_jsonb(conn: Connection) -> None:
    user_id = insert_user(conn)
    integration_id = insert_integration(conn, user_id, "google")
    record_id, deadline_id, state_id, oauth_id = (uuid.uuid4() for _ in range(4))
    conn.execute(
        text(
            "INSERT INTO external_records (id, user_id, integration_id, source, record_type, "
            "external_id, title, first_seen_at, last_seen_at) "
            "VALUES (:id, :u, :i, 'gmail', 'email', 'm1', 't', now(), now())"
        ),
        {"id": record_id, "u": user_id, "i": integration_id},
    )
    conn.execute(
        text(
            "INSERT INTO extracted_deadlines (id, user_id, source, source_external_id, "
            "external_record_id, extractor, title, due_at, confidence, verification, "
            "extracted_at) VALUES (:id, :u, 'gmail', 'm1', :r, 'x', 't', now(), 1, "
            "'verified', now())"
        ),
        {"id": deadline_id, "u": user_id, "r": record_id},
    )
    conn.execute(
        text(
            "INSERT INTO integration_sync_states (id, integration_id, user_id, resource) "
            "VALUES (:id, :i, :u, 'gmail')"
        ),
        {"id": state_id, "i": integration_id, "u": user_id},
    )
    conn.execute(
        text(
            "INSERT INTO oauth_states (id, user_id, provider, state_hash, "
            "encrypted_code_verifier, expires_at) VALUES (:id, :u, 'google', 'h', 'v', now())"
        ),
        {"id": oauth_id, "u": user_id},
    )
    integration = conn.execute(
        text("SELECT settings, pg_typeof(settings)::text AS kind FROM integrations WHERE id = :id"),
        {"id": integration_id},
    ).one()
    assert tuple(integration) == ({}, "jsonb")
    record = conn.execute(
        text(
            "SELECT data, pg_typeof(data)::text AS kind, due_has_time, removed_at "
            "FROM external_records WHERE id = :id"
        ),
        {"id": record_id},
    ).one()
    assert tuple(record) == ({}, "jsonb", False, None)
    deadline = conn.execute(
        text("SELECT status, due_has_time FROM extracted_deadlines WHERE id = :id"),
        {"id": deadline_id},
    ).one()
    assert tuple(deadline) == ("open", True)
    state = conn.execute(
        text(
            "SELECT consecutive_failures, items_synced, cursor, lease_expires_at "
            "FROM integration_sync_states WHERE id = :id"
        ),
        {"id": state_id},
    ).one()
    assert tuple(state) == (0, 0, None, None)
    oauth = conn.execute(
        text(
            "SELECT requested_scopes, pg_typeof(requested_scopes)::text AS kind, used_at, "
            "created_at FROM oauth_states WHERE id = :id"
        ),
        {"id": oauth_id},
    ).one()
    assert oauth.requested_scopes == [] and oauth.kind == "jsonb" and oauth.used_at is None
    assert oauth.created_at.tzinfo is not None


def test_delete_user_cascades_phase5_rows(conn: Connection) -> None:
    user_id = insert_user(conn)
    keep_id = insert_user(conn, "keep@example.com")
    for owner in (user_id, keep_id):
        integration_id = insert_integration(conn, owner, "google")
        record_id = uuid.uuid4()
        conn.execute(
            text(
                "INSERT INTO external_records (id, user_id, integration_id, source, record_type, "
                "external_id, title, first_seen_at, last_seen_at) "
                "VALUES (:id, :u, :i, 'gmail', 'email', 'm1', 't', now(), now())"
            ),
            {"id": record_id, "u": owner, "i": integration_id},
        )
        conn.execute(
            text(
                "INSERT INTO extracted_deadlines (id, user_id, source, source_external_id, "
                "external_record_id, extractor, title, due_at, confidence, verification, "
                "extracted_at) VALUES (:id, :u, 'gmail', 'm1', :r, 'x', 't', now(), 0.5, "
                "'inferred', now())"
            ),
            {"id": uuid.uuid4(), "u": owner, "r": record_id},
        )
        conn.execute(
            text(
                "INSERT INTO integration_sync_states (id, integration_id, user_id, resource) "
                "VALUES (:id, :i, :u, 'gmail')"
            ),
            {"id": uuid.uuid4(), "i": integration_id, "u": owner},
        )
        conn.execute(
            text(
                "INSERT INTO oauth_states (id, user_id, provider, state_hash, "
                "encrypted_code_verifier, expires_at) VALUES (:id, :u, 'google', :h, 'v', now())"
            ),
            {"id": uuid.uuid4(), "u": owner, "h": uuid.uuid4().hex},
        )

    conn.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})

    for table in (
        "integrations",
        "external_records",
        "extracted_deadlines",
        "integration_sync_states",
        "oauth_states",
    ):
        assert count(conn, table, "user_id = :u", u=user_id) == 0, table
        assert count(conn, table, "user_id = :u", u=keep_id) == 1, table


def test_delete_integration_nulls_records_and_drops_sync_states(conn: Connection) -> None:
    user_id = insert_user(conn)
    integration_id = insert_integration(conn, user_id, "google")
    record_id = uuid.uuid4()
    conn.execute(
        text(
            "INSERT INTO external_records (id, user_id, integration_id, source, record_type, "
            "external_id, title, first_seen_at, last_seen_at) "
            "VALUES (:id, :u, :i, 'google_classroom', 'course', 'c1', 't', now(), now())"
        ),
        {"id": record_id, "u": user_id, "i": integration_id},
    )
    conn.execute(
        text(
            "INSERT INTO integration_sync_states (id, integration_id, user_id, resource) "
            "VALUES (:id, :i, :u, 'classroom')"
        ),
        {"id": uuid.uuid4(), "i": integration_id, "u": user_id},
    )
    conn.execute(text("DELETE FROM integrations WHERE id = :id"), {"id": integration_id})
    assert conn.execute(
        text("SELECT integration_id FROM external_records WHERE id = :id"), {"id": record_id}
    ).one() == (None,)
    assert count(conn, "integration_sync_states", "user_id = :u", u=user_id) == 0

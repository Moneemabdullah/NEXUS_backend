"""PostgreSQL-specific behaviour, run against a DISPOSABLE server from $TEST_DATABASE_URL.

Each test module run creates its own throwaway databases (``nexus_pytest_<random>``) on that
server, migrates them with Alembic (URL passed via ``config.attributes``, never read from the
environment) and drops them afterwards. Never point TEST_DATABASE_URL at Neon or any database
whose data matters.
"""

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
from tests.test_db_models import EXPECTED_CHECKS, EXPECTED_INDEXES, EXPECTED_TABLES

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

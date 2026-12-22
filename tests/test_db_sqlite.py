"""ORM behaviour on in-memory SQLite (only features SQLite implements faithfully).

Foreign keys are enforced via ``PRAGMA foreign_keys=ON`` so ON DELETE CASCADE / SET NULL work.
PostgreSQL-specific behaviour (JSONB, lower(email) uniqueness semantics, timestamptz) is
covered in test_db_postgres.py.
"""

from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload
from sqlalchemy.pool import StaticPool

from app.database.base import Base
from app.models import (
    AgentActivity,
    AutonomyLevel,
    CalendarEvent,
    Integration,
    IntegrationProvider,
    Project,
    Schedule,
    Task,
    TaskStatus,
    User,
    UserProfile,
)


def _enable_fks(dbapi_connection: Any, _record: Any) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    event.listen(engine.sync_engine, "connect", _enable_fks)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        yield s
    await engine.dispose()


async def _user(session: AsyncSession, email: str = "ada@example.com") -> User:
    user = User(email=email)
    session.add(user)
    await session.flush()
    return user


async def test_create_all_and_defaults(session: AsyncSession) -> None:
    user = await _user(session)
    task = Task(user=user, title="Write tests")
    session.add(task)
    await session.commit()
    await session.refresh(task)
    await session.refresh(user)

    assert user.is_active is True
    assert user.created_at is not None
    assert task.status is TaskStatus.TODO
    assert task.id is not None


async def test_foreign_keys_are_enforced(session: AsyncSession) -> None:
    import uuid

    session.add(Task(user_id=uuid.uuid4(), title="orphan"))
    with pytest.raises(IntegrityError):
        await session.flush()


async def test_user_profile_one_to_one(session: AsyncSession) -> None:
    user = await _user(session)
    user.profile = UserProfile(timezone="Asia/Dhaka", autonomy_level=AutonomyLevel.SUGGEST_ONLY)
    await session.commit()
    session.expunge_all()

    loaded = (await session.execute(select(User).options(selectinload(User.profile)))).scalar_one()
    assert loaded.profile is not None
    assert loaded.profile.timezone == "Asia/Dhaka"
    assert loaded.profile.autonomy_level is AutonomyLevel.SUGGEST_ONLY
    assert loaded.profile.preferences == {}

    session.add(UserProfile(user_id=loaded.id))
    with pytest.raises(IntegrityError):
        await session.flush()


async def test_project_tasks_and_subtasks(session: AsyncSession) -> None:
    user = await _user(session)
    project = Project(user=user, name="NEXUS")
    parent = Task(user=user, project=project, title="Phase 2")
    parent.subtasks = [Task(user=user, title="Models"), Task(user=user, title="Migrations")]
    session.add_all([project, parent])
    await session.commit()
    session.expunge_all()

    loaded_project = (
        await session.execute(select(Project).options(selectinload(Project.tasks)))
    ).scalar_one()
    assert [t.title for t in loaded_project.tasks] == ["Phase 2"]

    loaded_parent = (
        await session.execute(
            select(Task).where(Task.title == "Phase 2").options(selectinload(Task.subtasks))
        )
    ).scalar_one()
    assert sorted(t.title for t in loaded_parent.subtasks) == ["Migrations", "Models"]
    assert all(t.parent_task_id == loaded_parent.id for t in loaded_parent.subtasks)


async def test_deleting_user_removes_all_children(session: AsyncSession) -> None:
    user = await _user(session)
    other = await _user(session, "other@example.com")
    now = datetime.now(UTC)
    project = Project(user=user, name="P")
    task = Task(user=user, project=project, title="T")
    integration = Integration(user=user, provider=IntegrationProvider.GITHUB)
    session.add_all(
        [
            UserProfile(user=user),
            project,
            task,
            Task(user=user, parent_task=task, title="sub"),
            Schedule(user=user, plan_date=date(2026, 12, 22)),
            integration,
            CalendarEvent(
                user=user,
                integration=integration,
                task=task,
                title="E",
                starts_at=now,
                ends_at=now + timedelta(hours=1),
            ),
            AgentActivity(user=user, task=task, agent="assistant", action="x", summary="s"),
            Task(user=other, title="keep me"),
        ]
    )
    await session.commit()

    await session.delete(user)
    await session.commit()
    session.expunge_all()

    for model in (UserProfile, Project, Schedule, CalendarEvent, Integration, AgentActivity):
        count = (await session.execute(select(func.count()).select_from(model))).scalar_one()
        assert count == 0, model.__name__
    remaining = (await session.execute(select(Task.title))).scalars().all()
    assert remaining == ["keep me"]


async def test_deleting_project_keeps_tasks_with_null_project(session: AsyncSession) -> None:
    user = await _user(session)
    project = Project(user=user, name="P")
    session.add(Task(user=user, project=project, title="survivor"))
    await session.commit()
    project_id = project.id

    await session.execute(text("DELETE FROM projects WHERE id = :id"), {"id": project_id.hex})
    await session.commit()
    session.expunge_all()

    task = (await session.execute(select(Task))).scalar_one()
    assert task.title == "survivor"
    assert task.project_id is None


async def test_deleting_parent_task_cascades_to_subtasks(session: AsyncSession) -> None:
    user = await _user(session)
    parent = Task(user=user, title="parent")
    parent.subtasks = [Task(user=user, title="child")]
    session.add(parent)
    await session.commit()

    await session.delete(parent)
    await session.commit()
    count = (await session.execute(select(func.count()).select_from(Task))).scalar_one()
    assert count == 0


async def test_enums_stored_as_lowercase_values(session: AsyncSession) -> None:
    user = await _user(session)
    session.add(Task(user=user, title="t", status=TaskStatus.IN_PROGRESS))
    session.add(Integration(user=user, provider=IntegrationProvider.GOOGLE_CALENDAR))
    await session.commit()

    row = (await session.execute(text("SELECT status, priority, source FROM tasks"))).one()
    assert tuple(row) == ("in_progress", "medium", "manual")
    row = (await session.execute(text("SELECT provider, status FROM integrations"))).one()
    assert tuple(row) == ("google_calendar", "not_connected")


async def test_invalid_enum_value_rejected_by_orm(session: AsyncSession) -> None:
    user = await _user(session)
    session.add(Task(user=user, title="t", status="nope"))
    with pytest.raises(StatementError):
        await session.flush()


async def test_invalid_enum_value_rejected_by_check_constraint(session: AsyncSession) -> None:
    user = await _user(session)
    with pytest.raises(IntegrityError):
        await session.execute(
            text("INSERT INTO tasks (id, user_id, title, status) VALUES (:id, :u, 't', 'nope')"),
            {"id": "0" * 32, "u": user.id.hex},
        )


async def test_task_check_constraints(session: AsyncSession) -> None:
    user = await _user(session)
    now = datetime.now(UTC)
    session.add(Task(user=user, title="t", scheduled_start_at=now, scheduled_end_at=now))
    with pytest.raises(IntegrityError):
        await session.flush()
    await session.rollback()

    user = await _user(session)
    session.add(Task(user=user, title="t", estimated_minutes=0))
    with pytest.raises(IntegrityError):
        await session.flush()


async def test_integration_unique_per_user_and_provider(session: AsyncSession) -> None:
    user = await _user(session)
    session.add(Integration(user=user, provider=IntegrationProvider.GMAIL))
    await session.flush()
    session.add(Integration(user=user, provider=IntegrationProvider.GMAIL))
    with pytest.raises(IntegrityError):
        await session.flush()


async def test_schedule_unique_per_user_and_day(session: AsyncSession) -> None:
    user = await _user(session)
    session.add(Schedule(user=user, plan_date=date(2026, 1, 1)))
    await session.flush()
    session.add(Schedule(user=user, plan_date=date(2026, 1, 1)))
    with pytest.raises(IntegrityError):
        await session.flush()


async def test_json_columns_round_trip(session: AsyncSession) -> None:
    user = await _user(session)
    blocks = [{"start": "09:00", "task": "write", "tags": ["deep"]}]
    schedule = Schedule(user=user, plan_date=date(2026, 1, 2), blocks=blocks)
    integration = Integration(user=user, provider=IntegrationProvider.NOTION, scopes=["read"])
    session.add_all([schedule, integration])
    await session.commit()
    session.expunge_all()

    loaded = (await session.execute(select(Schedule))).scalar_one()
    assert loaded.blocks == blocks
    assert (await session.execute(select(Integration.scopes))).scalar_one() == ["read"]

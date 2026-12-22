"""Verify the runtime (pooled) database connection and run a small CRUD smoke test.

Usage:  uv run python -m scripts.verify_neon

Uses DATABASE_URL only. Requires migrations to have been applied (alembic upgrade head).
All rows it creates belong to one throwaway user and are deleted at the end, even on failure.
Never prints connection strings.
"""

import asyncio
import sys
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import selectinload

from app.core.config import Settings
from app.database.engine import build_engine
from app.database.health import check_database
from app.models import Priority, Project, Task, TaskStatus, User, UserProfile


async def main() -> int:
    engine = build_engine(Settings())
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    email = f"nexus-smoke-{uuid.uuid4().hex[:12]}@example.invalid"
    user_id: uuid.UUID | None = None
    try:
        info = await check_database(engine)
        print(
            f"SELECT 1 ok | database={info.database} user={info.user} server={info.server_version}"
        )

        async with sessions() as s:  # create
            user = User(email=email, display_name="Smoke Test", profile=UserProfile(timezone="UTC"))
            project = Project(user=user, name="Smoke project")
            task = Task(
                user=user,
                project=project,
                title="Smoke task",
                priority=Priority.HIGH,
                due_at=datetime.now(UTC) + timedelta(days=1),
            )
            s.add_all([user, project, task])
            await s.commit()
            user_id = user.id
        print("create ok")

        async with sessions() as s:  # read + update
            loaded = await s.scalar(
                select(Task).where(Task.user_id == user_id).options(selectinload(Task.project))
            )
            assert loaded is not None and loaded.project is not None
            assert loaded.due_at is not None and loaded.due_at.tzinfo is not None
            loaded.status = TaskStatus.DONE
            loaded.completed_at = datetime.now(UTC)
            await s.commit()
            assert (
                await s.scalar(select(Task.status).where(Task.id == loaded.id)) == TaskStatus.DONE
            )
        print("read/update ok")
    finally:
        if user_id is not None:
            async with sessions() as s:  # delete (cascades to profile, project, task)
                doomed = await s.get(User, user_id)
                if doomed is not None:
                    await s.delete(doomed)
                    await s.commit()
                left = await s.scalar(
                    select(func.count()).select_from(Task).where(Task.user_id == user_id)
                )
                print(f"cleanup ok | remaining smoke tasks={left}")
        await engine.dispose()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

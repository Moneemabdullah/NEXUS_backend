"""Connection verification used by scripts and future readiness checks."""

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine


@dataclass(frozen=True)
class DatabaseInfo:
    database: str
    user: str
    server_version: str


async def check_database(engine: AsyncEngine) -> DatabaseInfo:
    """Run SELECT 1 and read basic server identity. Raises on failure."""
    async with engine.connect() as conn:
        one = (await conn.execute(text("SELECT 1"))).scalar_one()
        if one != 1:
            raise RuntimeError("SELECT 1 returned an unexpected value")
        row = (
            await conn.execute(
                text("SELECT current_database(), current_user, current_setting('server_version')")
            )
        ).one()
    return DatabaseInfo(database=row[0], user=row[1], server_version=row[2])

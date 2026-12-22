"""FastAPI dependency yielding one AsyncSession per request."""

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.engine import get_session_factory


async def get_db_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Open a session for the request; roll back on error and always close.

    Handlers commit explicitly. Anything left uncommitted is rolled back on close.
    """
    factory = get_session_factory(request.app.state.settings)
    async with factory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


DbSession = Annotated[AsyncSession, Depends(get_db_session)]

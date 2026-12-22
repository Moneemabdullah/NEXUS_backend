"""A separate database session for integration bookkeeping inside an agent turn.

Agent tools run inside the conversation turn's transaction (and a per-tool savepoint). Sync
leases, token refreshes and the weather cache must commit independently, and committing the
turn's session from a tool would end the turn's transaction early (releasing the
conversation lock and persisting a half-finished turn). So those writes go through a sibling
session bound to the same engine, with its own connection and transaction.

Exception: an engine with a single shared connection (``StaticPool``, used for in-memory
SQLite in tests) cannot give the sibling its own connection. There the sibling joins the
caller's transaction through a savepoint ("create_savepoint" mode): its commits release a
savepoint instead of committing the caller's work.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.pool import StaticPool


@asynccontextmanager
async def side_session(session: AsyncSession) -> AsyncIterator[AsyncSession]:
    bind = session.bind
    if isinstance(bind, AsyncEngine) and isinstance(bind.sync_engine.pool, StaticPool):
        connection = await session.connection()
        async with AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
        ) as joined:
            yield joined
        return
    async with AsyncSession(bind=bind, expire_on_commit=False) as side:
        yield side

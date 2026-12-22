"""Lazy async engine and session factory for the pooled (runtime) connection.

Nothing here connects at import time. The engine is created on first use and reused by
the process. It uses ``NullPool``: Neon's PgBouncer pooler already pools server-side, and
holding client-side connections in a serverless function risks stale sockets between
invocations. ``prepare_threshold=None`` disables server-side prepared statements, which
transaction-mode PgBouncer does not reliably support.
"""

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.database.url import DatabaseConfigError, redact, to_sqlalchemy_url

logger = get_logger(__name__)

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def build_engine(settings: Settings) -> AsyncEngine:
    if settings.database_url is None:
        raise DatabaseConfigError(
            "DATABASE_URL is not set. Add the Neon pooled connection string to the environment "
            "(see .env.example)."
        )
    url = to_sqlalchemy_url(settings.database_url.get_secret_value(), env_var="DATABASE_URL")
    logger.info("database_engine_created", url=redact(url))
    return create_async_engine(
        url,
        poolclass=NullPool,
        echo=settings.database_echo,
        # Keep bound values (email subjects, encrypted credentials, ...) out of
        # exception messages and tracebacks outside local development.
        hide_parameters=settings.environment != "development",
        connect_args={
            "connect_timeout": settings.database_connect_timeout,
            "prepare_threshold": None,
        },
    )


def get_engine(settings: Settings | None = None) -> AsyncEngine:
    global _engine
    if _engine is None:
        _engine = build_engine(settings or get_settings())
    return _engine


def get_session_factory(settings: Settings | None = None) -> async_sessionmaker[AsyncSession]:
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(get_engine(settings), expire_on_commit=False)
    return _session_factory


async def dispose_engine() -> None:
    """Release the engine (app shutdown, tests). Safe to call when none was created."""
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_factory = None

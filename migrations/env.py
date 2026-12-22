"""Alembic environment.

Migrations run ONLY over the direct (non-pooled) Neon connection in DIRECT_URL. The pooled
DATABASE_URL is never used here: PgBouncer transaction pooling breaks session-level features
that DDL and Alembic's version locking rely on.

Programmatic callers (tests) may pass a URL via ``config.attributes["database_url"]``.
"""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool
from sqlalchemy.engine import URL

import app.models  # noqa: F401  (registers every table on Base.metadata)
from app.core.config import Settings
from app.database.base import Base
from app.database.url import to_sqlalchemy_url

config = context.config
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


class MigrationConfigError(RuntimeError):
    pass


def resolve_migration_url() -> URL:
    override = config.attributes.get("database_url")
    if override:
        return to_sqlalchemy_url(str(override), env_var="database_url override")
    settings = Settings()
    if settings.direct_url is None:
        raise MigrationConfigError(
            "DIRECT_URL is not set. Alembic migrations require Neon's DIRECT (non-pooled) "
            "connection string: in the Neon console open Connect, turn 'Connection pooling' "
            "off and copy the URL (its host has no '-pooler'). Set it as DIRECT_URL and retry. "
            "Migrations never run over the pooled DATABASE_URL."
        )
    url = to_sqlalchemy_url(settings.direct_url.get_secret_value(), env_var="DIRECT_URL")
    if url.host and "-pooler" in url.host:
        raise MigrationConfigError(
            "DIRECT_URL points at a Neon pooler host ('-pooler'). Use the direct connection "
            "string for migrations."
        )
    return url


def run_migrations_offline() -> None:
    context.configure(
        url=resolve_migration_url().render_as_string(hide_password=False),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(resolve_migration_url(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

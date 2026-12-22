"""PostgreSQL URL handling. Credentials never leave this module in plain text."""

from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

from app.core.errors import AppError

_POSTGRES_SCHEMES = {"postgres", "postgresql", "postgresql+psycopg"}


class DatabaseConfigError(AppError):
    """Raised when database configuration is missing or invalid."""

    status_code = 503
    code = "service_unavailable"


def to_sqlalchemy_url(raw: str, *, env_var: str) -> URL:
    """Parse a postgres:// or postgresql:// URL and select the psycopg 3 driver.

    Query parameters such as ``sslmode`` and ``channel_binding`` are kept: psycopg passes
    them to libpq, which supports them natively.
    """
    try:
        url = make_url(raw.strip())
    except ArgumentError:
        raise DatabaseConfigError(f"{env_var} is not a valid database URL.") from None
    if url.drivername not in _POSTGRES_SCHEMES:
        raise DatabaseConfigError(
            f"{env_var} must be a PostgreSQL URL (postgresql://...), got scheme '{url.drivername}'."
        )
    if not url.host or not url.database:
        raise DatabaseConfigError(f"{env_var} must include a host and a database name.")
    return url.set(drivername="postgresql+psycopg")


def redact(url: URL) -> str:
    """Safe string form for logs: password hidden."""
    return url.render_as_string(hide_password=True)

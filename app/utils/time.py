"""Time helpers. All stored timestamps are UTC."""

from datetime import UTC, datetime


def utcnow() -> datetime:
    return datetime.now(UTC)


def ensure_aware(value: datetime) -> datetime:
    """Treat a naive datetime as UTC (SQLite drops tzinfo; PostgreSQL timestamptz keeps it)."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)

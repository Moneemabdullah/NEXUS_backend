"""Domain enums.

Stored as VARCHAR + CHECK constraint (non-native enums) so adding a value later is a plain
constraint change in a migration instead of an ALTER TYPE on a PostgreSQL enum.
"""

from enum import StrEnum

from sqlalchemy import Enum as SAEnum


class TaskStatus(StrEnum):
    TODO = "todo"
    IN_PROGRESS = "in_progress"
    BLOCKED = "blocked"
    DONE = "done"
    CANCELLED = "cancelled"


class Priority(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    URGENT = "urgent"


class ProjectStatus(StrEnum):
    ACTIVE = "active"
    ON_HOLD = "on_hold"
    COMPLETED = "completed"
    ARCHIVED = "archived"


class DataSource(StrEnum):
    """Where a record came from. MANUAL = created through the NEXUS API."""

    MANUAL = "manual"
    AGENT = "agent"
    GMAIL = "gmail"
    GOOGLE_CLASSROOM = "google_classroom"
    GOOGLE_CALENDAR = "google_calendar"
    GITHUB = "github"
    WHATSAPP = "whatsapp"
    NOTION = "notion"


class ScheduleStatus(StrEnum):
    DRAFT = "draft"
    ACTIVE = "active"
    COMPLETED = "completed"


class AutonomyLevel(StrEnum):
    SUGGEST_ONLY = "suggest_only"
    ASK_BEFORE_ACTING = "ask_before_acting"
    AUTONOMOUS = "autonomous"


class IntegrationProvider(StrEnum):
    GMAIL = "gmail"
    GOOGLE_CALENDAR = "google_calendar"
    GOOGLE_CLASSROOM = "google_classroom"
    WHATSAPP = "whatsapp"
    GITHUB = "github"
    OPEN_METEO = "open_meteo"
    NOTION = "notion"


class IntegrationStatus(StrEnum):
    NOT_CONNECTED = "not_connected"
    CONNECTED = "connected"
    ERROR = "error"
    REVOKED = "revoked"


class AgentActivityStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


def enum_type(enum_cls: type[StrEnum], name: str) -> SAEnum:
    """VARCHAR column restricted to the enum's values by a named CHECK constraint."""
    return SAEnum(
        enum_cls,
        name=name,
        native_enum=False,
        create_constraint=True,
        validate_strings=True,
        length=32,
        values_callable=lambda members: [m.value for m in members],
    )

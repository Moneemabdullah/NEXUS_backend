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
    TELEGRAM = "telegram"
    NOTION = "notion"


class ScheduleStatus(StrEnum):
    DRAFT = "draft"
    ACTIVE = "active"
    COMPLETED = "completed"


class EventCategory(StrEnum):
    """What a calendar event is. Never assumed: derived from the user's per-calendar setting,
    then keywords, else OTHER."""

    UNIVERSITY = "university"
    WORK = "work"
    PERSONAL = "personal"
    DEADLINE = "deadline"
    OTHER = "other"


class ExternalRecordType(StrEnum):
    COURSE = "course"
    COURSEWORK = "coursework"
    ANNOUNCEMENT = "announcement"
    EMAIL = "email"


class DeadlineVerification(StrEnum):
    """VERIFIED: an explicit due date from the source system (e.g. Classroom dueDate).
    INFERRED: extracted from free text or heuristics; never shown as confirmed."""

    VERIFIED = "verified"
    INFERRED = "inferred"


class DeadlineStatus(StrEnum):
    OPEN = "open"
    DISMISSED = "dismissed"
    CONFIRMED = "confirmed"  # an inferred deadline the user confirmed


class AutonomyLevel(StrEnum):
    SUGGEST_ONLY = "suggest_only"
    ASK_BEFORE_ACTING = "ask_before_acting"
    AUTONOMOUS = "autonomous"


class IntegrationProvider(StrEnum):
    # One Google OAuth connection (credentials + scopes) serves Calendar, Classroom and Gmail.
    GOOGLE = "google"
    GMAIL = "gmail"
    GOOGLE_CALENDAR = "google_calendar"
    GOOGLE_CLASSROOM = "google_classroom"
    TELEGRAM = "telegram"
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


class ConversationChannel(StrEnum):
    """Where a conversation's messages arrive from."""

    API = "api"
    TELEGRAM = "telegram"


class TelegramUpdateStatus(StrEnum):
    PROCESSING = "processing"
    PROCESSED = "processed"
    IGNORED = "ignored"
    FAILED = "failed"


class NotificationChannel(StrEnum):
    TELEGRAM = "telegram"


class NotificationType(StrEnum):
    TEST = "test"
    SYSTEM = "system"
    REMINDER = "reminder"
    TASK = "task"
    SCHEDULE = "schedule"
    BRIEFING = "briefing"
    AGENT_RESULT = "agent_result"
    APPROVAL_REQUEST = "approval_request"
    APPROVAL_RESULT = "approval_result"
    ASSIGNMENT = "assignment"
    EMAIL = "email"
    DEADLINE = "deadline"
    CALENDAR_CHANGE = "calendar_change"


class NotificationStatus(StrEnum):
    """Delivery state. SENT means the channel accepted it, not that the person read it.

    QUEUED: stored, not yet attempted (or waiting for a retry at ``next_attempt_at``).
    SENDING: an attempt is in progress (claimed by one request).
    SENT: the channel API accepted the message.
    FAILED: permanently failed, or retries exhausted.
    UNKNOWN: the outcome of an attempt could not be determined (e.g. timeout after sending).
    """

    QUEUED = "queued"
    SENDING = "sending"
    SENT = "sent"
    FAILED = "failed"
    UNKNOWN = "unknown"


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


class ConversationStatus(StrEnum):
    ACTIVE = "active"
    ARCHIVED = "archived"


class MessageRole(StrEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class ActivityType(StrEnum):
    CHAT_TURN = "chat_turn"
    TOOL_EXECUTION = "tool_execution"
    APPROVAL_REQUEST = "approval_request"
    APPROVAL_RESOLUTION = "approval_resolution"


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    EXECUTED = "executed"
    FAILED = "failed"

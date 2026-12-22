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


# Not finished yet: the single definition used by carry-over, check-ins, briefings and
# reports. BLOCKED work is still owed (it is carried over and reported as pending).
PENDING_TASK_STATUSES: frozenset[TaskStatus] = frozenset(
    {TaskStatus.TODO, TaskStatus.IN_PROGRESS, TaskStatus.BLOCKED}
)
# Pending work the planner may place in time: BLOCKED tasks are deliberately left out
# (the engine reports them as unscheduled with a ``blocked`` warning instead).
SCHEDULABLE_TASK_STATUSES: frozenset[TaskStatus] = PENDING_TASK_STATUSES - {TaskStatus.BLOCKED}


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
    # Phase 6: imported from a document the user sent (exam routine, class routine, ...).
    DOCUMENT = "document"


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
    # Phase 6: proactive planning messages.
    CHECK_IN = "check_in"
    DAILY_REPORT = "daily_report"
    CONFLICT = "conflict"
    OVERDUE = "overdue"
    WEATHER = "weather"
    DIGEST = "digest"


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
    # Phase 6
    DOCUMENT_IMPORT = "document_import"
    REMINDER_DELIVERY = "reminder_delivery"
    AUTOMATION_RUN = "automation_run"
    PLAN_GENERATION = "plan_generation"


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    EXECUTED = "executed"
    FAILED = "failed"


# --- Phase 6: scheduling, documents, tasks, planning, reminders, automation, monitoring ---


class ScheduleItemKind(StrEnum):
    EXAM = "exam"
    MEETING = "meeting"
    CLASS = "class"
    BUSY = "busy"
    EVENT = "event"
    WORK_SHIFT = "work_shift"
    OTHER = "other"


class ScheduleItemStatus(StrEnum):
    TENTATIVE = "tentative"
    CONFIRMED = "confirmed"
    DONE = "done"
    CANCELLED = "cancelled"


class Verification(StrEnum):
    """How a schedule item's facts are known. EXTRACTED (from a document) is never treated
    as confirmed until the user confirms it (USER_CONFIRMED)."""

    USER_STATED = "user_stated"
    EXTRACTED = "extracted"
    USER_CONFIRMED = "user_confirmed"


class RoutineStatus(StrEnum):
    DRAFT = "draft"
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    ARCHIVED = "archived"


class ClassSlotType(StrEnum):
    LECTURE = "lecture"
    LAB = "lab"
    TUTORIAL = "tutorial"
    OTHER = "other"


class DocumentImportStatus(StrEnum):
    EXTRACTING = "extracting"
    READY = "ready"
    NEEDS_CLARIFICATION = "needs_clarification"
    IMPORTING = "importing"
    IMPORTED = "imported"
    PARTIALLY_IMPORTED = "partially_imported"
    FAILED = "failed"
    DISCARDED = "discarded"
    EXPIRED = "expired"


class DocumentKindHint(StrEnum):
    EXAM_ROUTINE = "exam_routine"
    CLASS_ROUTINE = "class_routine"
    ASSIGNMENTS = "assignments"
    WORK_SCHEDULE = "work_schedule"
    OTHER = "other"


class DateOrder(StrEnum):
    """How a document writes numeric dates: day/month/year, month/day/year, or not known."""

    DMY = "dmy"
    MDY = "mdy"
    UNKNOWN = "unknown"


class ImportItemType(StrEnum):
    EXAM = "exam"
    CLASS_SLOT = "class_slot"
    ASSIGNMENT = "assignment"
    EVENT = "event"
    WORK_SHIFT = "work_shift"
    OTHER = "other"


class ImportItemStatus(StrEnum):
    NEEDS_CLARIFICATION = "needs_clarification"
    READY = "ready"
    DUPLICATE = "duplicate"
    CHANGED = "changed"
    SKIPPED = "skipped"
    IMPORTED = "imported"
    FAILED = "failed"


class TaskKind(StrEnum):
    TASK = "task"
    ASSIGNMENT = "assignment"
    EXAM_PREP = "exam_prep"
    PREPARATION = "preparation"
    PERSONAL = "personal"
    WORK = "work"


class TaskCategory(StrEnum):
    STUDY = "study"
    WORK = "work"
    PERSONAL = "personal"
    HEALTH = "health"
    ERRAND = "errand"
    OUTDOOR = "outdoor"
    OTHER = "other"


class PlanBlockKind(StrEnum):
    TASK = "task"
    BREAK = "break"


class PlanBlockStatus(StrEnum):
    PROPOSED = "proposed"
    CONFIRMED = "confirmed"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    PARTIAL = "partial"
    SKIPPED = "skipped"
    MOVED = "moved"
    CANCELLED = "cancelled"


class PlanBlockSource(StrEnum):
    ENGINE = "engine"
    USER = "user"
    AGENT = "agent"


class ReminderTargetType(StrEnum):
    TASK = "task"
    SCHEDULE_ITEM = "schedule_item"
    CLASS_SLOT = "class_slot"
    CALENDAR_EVENT = "calendar_event"
    CUSTOM = "custom"


class ReminderKind(StrEnum):
    EXAM = "exam"
    ASSIGNMENT = "assignment"
    CLASS = "class"
    MEETING = "meeting"
    TASK = "task"
    PREPARATION = "preparation"
    EVENT = "event"
    WORK_SHIFT = "work_shift"
    RECURRING = "recurring"
    CUSTOM = "custom"


class ReminderOrigin(StrEnum):
    DEFAULT = "default"
    USER = "user"
    AGENT = "agent"


class ReminderDelivery(StrEnum):
    TELEGRAM = "telegram"
    GOOGLE_POPUP = "google_popup"


class ReminderStatus(StrEnum):
    """SENT means Telegram accepted the message, never that the user read it."""

    SCHEDULED = "scheduled"
    QUEUED = "queued"
    SENT = "sent"
    FAILED = "failed"
    UNKNOWN = "unknown"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    SKIPPED = "skipped"


class AutomationJobType(StrEnum):
    REMINDER_DISPATCH = "reminder_dispatch"
    MORNING_BRIEFING = "morning_briefing"
    EVENING_CHECKIN = "evening_checkin"
    DAILY_REPORT = "daily_report"
    GOOGLE_SYNC = "google_sync"
    WEATHER_REFRESH = "weather_refresh"
    MONITOR = "monitor"
    PLAN_GENERATION = "plan_generation"
    TASK_MAINTENANCE = "task_maintenance"
    HOUSEKEEPING = "housekeeping"


class AutomationRunStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    SKIPPED = "skipped"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    ABANDONED = "abandoned"


class AutomationTrigger(StrEnum):
    VERCEL_SCHEDULE = "vercel_schedule"
    VERCEL_CRON = "vercel_cron"
    PINGER = "pinger"
    MANUAL = "manual"
    OPPORTUNISTIC = "opportunistic"


class ChangeSource(StrEnum):
    GOOGLE_CALENDAR = "google_calendar"
    GOOGLE_CLASSROOM = "google_classroom"
    GMAIL = "gmail"
    TASKS = "tasks"
    SCHEDULE = "schedule"
    WEATHER = "weather"
    PLAN = "plan"


class ChangeKind(StrEnum):
    NEW = "new"
    UPDATED = "updated"
    CANCELLED = "cancelled"
    DUE_CHANGED = "due_changed"
    REMOVED = "removed"
    OVERDUE = "overdue"
    DUE_SOON = "due_soon"
    CONFLICT = "conflict"
    WEATHER_CHANGE = "weather_change"


class ChangeImportance(StrEnum):
    """Ordered: compare with ``IMPORTANCE_ORDER``, never alphabetically."""

    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    CRITICAL = "critical"


IMPORTANCE_ORDER: dict[ChangeImportance, int] = {
    ChangeImportance.LOW: 0,
    ChangeImportance.NORMAL: 1,
    ChangeImportance.HIGH: 2,
    ChangeImportance.CRITICAL: 3,
}


class ChangeNotifyStatus(StrEnum):
    PENDING = "pending"
    NOTIFIED = "notified"
    DIGESTED = "digested"
    SUPPRESSED = "suppressed"
    IGNORED = "ignored"


class DailyReportStatus(StrEnum):
    DRAFT = "draft"
    FINAL = "final"

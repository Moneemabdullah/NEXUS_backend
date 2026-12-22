"""All ORM models. Importing this package registers every table on Base.metadata."""

from app.models.activity import AgentActivity
from app.models.approval import ApprovalRequest
from app.models.calendar import CalendarEvent
from app.models.conversation import Conversation, Message
from app.models.enums import (
    ActivityType,
    AgentActivityStatus,
    ApprovalStatus,
    AutonomyLevel,
    ConversationChannel,
    ConversationStatus,
    DataSource,
    DeadlineStatus,
    DeadlineVerification,
    EventCategory,
    ExternalRecordType,
    IntegrationProvider,
    IntegrationStatus,
    MessageRole,
    NotificationChannel,
    NotificationStatus,
    NotificationType,
    Priority,
    ProjectStatus,
    ScheduleStatus,
    TaskStatus,
    TelegramUpdateStatus,
)
from app.models.external import (
    ExternalRecord,
    ExtractedDeadline,
    IntegrationSyncState,
    OAuthState,
    WeatherCache,
)
from app.models.integration import Integration
from app.models.notification import Notification
from app.models.project import Project
from app.models.schedule import Schedule
from app.models.task import Task
from app.models.telegram import TelegramAccount, TelegramLinkCode, TelegramUpdate
from app.models.user import User, UserProfile

__all__ = [
    "ActivityType",
    "AgentActivity",
    "AgentActivityStatus",
    "ApprovalRequest",
    "ApprovalStatus",
    "AutonomyLevel",
    "CalendarEvent",
    "Conversation",
    "ConversationChannel",
    "ConversationStatus",
    "DataSource",
    "DeadlineStatus",
    "DeadlineVerification",
    "EventCategory",
    "ExternalRecord",
    "ExternalRecordType",
    "ExtractedDeadline",
    "Integration",
    "IntegrationProvider",
    "IntegrationStatus",
    "IntegrationSyncState",
    "Message",
    "MessageRole",
    "Notification",
    "NotificationChannel",
    "NotificationStatus",
    "NotificationType",
    "OAuthState",
    "Priority",
    "Project",
    "ProjectStatus",
    "Schedule",
    "ScheduleStatus",
    "Task",
    "TaskStatus",
    "TelegramAccount",
    "TelegramLinkCode",
    "TelegramUpdate",
    "TelegramUpdateStatus",
    "User",
    "UserProfile",
    "WeatherCache",
]

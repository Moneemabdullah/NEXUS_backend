"""All ORM models. Importing this package registers every table on Base.metadata."""

from app.models.activity import AgentActivity
from app.models.calendar import CalendarEvent
from app.models.enums import (
    AgentActivityStatus,
    AutonomyLevel,
    DataSource,
    IntegrationProvider,
    IntegrationStatus,
    Priority,
    ProjectStatus,
    ScheduleStatus,
    TaskStatus,
)
from app.models.integration import Integration
from app.models.project import Project
from app.models.schedule import Schedule
from app.models.task import Task
from app.models.user import User, UserProfile

__all__ = [
    "AgentActivity",
    "AgentActivityStatus",
    "AutonomyLevel",
    "CalendarEvent",
    "DataSource",
    "Integration",
    "IntegrationProvider",
    "IntegrationStatus",
    "Priority",
    "Project",
    "ProjectStatus",
    "Schedule",
    "ScheduleStatus",
    "Task",
    "TaskStatus",
    "User",
    "UserProfile",
]

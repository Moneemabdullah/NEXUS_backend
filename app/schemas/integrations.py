"""Request bodies and response wrappers for the Phase 5 data endpoints (calendar, classroom,
gmail, weather, context, Google sync). Items reuse the normalized models of
``app.integrations.types`` directly."""

from pydantic import BaseModel, ConfigDict, Field

from app.integrations.google.scopes import GoogleService
from app.integrations.types import SourceStatus
from app.models.enums import DeadlineStatus, EventCategory


class ItemList[T](BaseModel):
    """A list of items. ``source_status`` is the freshness of the underlying source after an
    optional ``refresh=true`` (null when no refresh was requested or the data is live)."""

    items: list[T]
    count: int
    source_status: SourceStatus | None = None

    @classmethod
    def of(cls, items: list[T], source_status: SourceStatus | None = None) -> "ItemList[T]":
        return cls(items=items, count=len(items), source_status=source_status)


class CalendarCategoryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: EventCategory | None = Field(
        description="Category for every event of this calendar; null clears the setting."
    )


class CalendarCategoryResult(BaseModel):
    updated_events: int


class DeadlineStatusUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: DeadlineStatus


class GoogleSyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    services: list[GoogleService] | None = Field(
        default=None,
        max_length=3,
        description="Services to sync (calendar, classroom, gmail); null syncs every granted one.",
    )
    notify: bool = Field(
        default=False, description="Send Telegram notifications for new/changed items."
    )

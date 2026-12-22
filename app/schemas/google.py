"""Request/response schemas for the Google integration endpoints.

None of these ever carry access/refresh tokens, authorization codes, the OAuth state or the
client secret.
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

GoogleServiceName = Literal["calendar", "classroom", "gmail"]
GoogleCapabilityName = Literal["calendar_write"]


class GoogleAuthorizeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    services: list[GoogleServiceName] | None = Field(
        default=None,
        min_length=1,
        max_length=3,
        description="Services to request access to; omitted means all of them. With a "
        "stored connection, already granted services are requested again as well.",
    )
    capabilities: list[GoogleCapabilityName] | None = Field(
        default=None,
        min_length=1,
        max_length=1,
        description="Optional write capabilities: calendar_write lets NEXUS create, change "
        "and delete events on calendars you own (each change still needs your approval).",
    )


class GoogleAuthorizeRead(BaseModel):
    """Open ``authorization_url`` in the owner's browser. It is single use and expires."""

    authorization_url: str
    expires_at: datetime
    scopes: list[str]


class GoogleCallbackRead(BaseModel):
    status: Literal["connected"] = "connected"
    account: str | None
    services: list[GoogleServiceName]


class GoogleConfiguredRead(BaseModel):
    oauth: bool
    encryption: bool


class GoogleStatusRead(BaseModel):
    configured: GoogleConfiguredRead
    connected: bool
    status: str
    account_label: str | None
    granted_services: list[GoogleServiceName]
    missing_services: list[GoogleServiceName]
    capabilities: dict[GoogleCapabilityName, bool] = Field(
        description="Whether each optional write capability was granted."
    )
    missing_capabilities: list[GoogleCapabilityName]
    scopes: list[str]
    token_expires_at: datetime | None
    last_synced_at: datetime | None
    last_error: str | None = Field(description="Error code only, never a message.")
    connected_at: datetime | None


class GoogleDisconnectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    purge_data: bool = Field(
        default=False,
        description="Also delete synced Google data (records, deadlines, calendar events).",
    )


class GoogleDisconnectRead(BaseModel):
    disconnected: bool = True
    revoked: bool
    revoke_error: str | None
    data_purged: bool

"""Tool contracts.

A tool is a named, typed, server-side function. The model can only *request* a tool by
name with JSON arguments; the backend validates the arguments against the tool's Pydantic
model, checks permissions, and runs the fixed handler. Nothing the model sends is executed
as code.
"""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings


class PermissionLevel(StrEnum):
    READ = "read"  # retrieve the user's own information
    WRITE = "write"  # create or update the user's own information
    SENSITIVE = "sensitive"  # always needs explicit approval (delete, send, submit)
    ADMIN = "admin"  # privileged system operations; never available to the agent


Access = Literal["read", "write"]


@dataclass(frozen=True)
class ToolContext:
    """Everything a tool may use. ``user_id`` is the authenticated user; tools must scope
    every query by it."""

    session: AsyncSession
    user_id: uuid.UUID
    settings: Settings
    timezone: str
    now: Callable[[], datetime]
    conversation_id: uuid.UUID | None = None


class ToolError(Exception):
    """Expected, user-facing tool failure (e.g. 'Task not found'). Message is shown to the model."""


Handler = Callable[[ToolContext, Any], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: Handler
    permission: PermissionLevel
    access: Access
    requires_approval: bool = False
    timeout_seconds: float | None = None
    # Human-readable label used for approval requests, e.g. "Delete task".
    action_label: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

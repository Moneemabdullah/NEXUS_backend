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
    # False for tools that return untrusted external content (email bodies, calendar and
    # Classroom text): the full result reaches the model in the current turn only. Stored
    # conversation messages and the activity log keep a stub (see ``persisted_output``).
    persist_output: bool = True
    # Builds the stub's safe, non-content fields (counts, ids, freshness). Defaults to
    # ``default_output_summary``.
    output_summary: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    # Argument names whose values are never stored: activity input and stored tool calls
    # hold ``REDACTED_ARG`` instead (e.g. a Gmail search query).
    redact_args: frozenset[str] = frozenset()


OMITTED_NOTE = "untrusted external content not persisted; call the tool again to see it"
REDACTED_ARG = "[omitted]"


def default_output_summary(result: dict[str, Any]) -> dict[str, Any]:
    """Only numbers, source names and freshness states: never text from the result."""
    summary: dict[str, Any] = {}
    count = result.get("count")
    if isinstance(count, int) and not isinstance(count, bool):
        summary["count"] = count
    counts = {key: len(value) for key, value in result.items() if isinstance(value, list)}
    if counts:
        summary["counts"] = counts
    freshness: dict[str, Any] = {}
    statuses = result.get("source_status")
    if isinstance(statuses, dict):
        for source, status in statuses.items():
            if isinstance(status, dict):
                freshness[str(source)] = status.get("freshness")
    sources = result.get("sources")
    if isinstance(sources, list):
        for status in sources:
            if isinstance(status, dict) and "source" in status:
                freshness[str(status["source"])] = status.get("freshness")
    if freshness:
        summary["freshness"] = freshness
    return summary


def persisted_output(
    tool: ToolSpec, status: str, result: dict[str, Any] | None
) -> dict[str, Any] | None:
    """What may be stored for ``result``: the result itself, or a stub without content."""
    if tool.persist_output or result is None:
        return result
    summarize = tool.output_summary or default_output_summary
    return {**summarize(result), "tool": tool.name, "status": status, "omitted": OMITTED_NOTE}


def persisted_arguments(tool: ToolSpec, arguments: dict[str, Any]) -> dict[str, Any]:
    """``arguments`` with the values of ``tool.redact_args`` replaced by a placeholder."""
    if not tool.redact_args:
        return arguments
    return {
        key: REDACTED_ARG if key in tool.redact_args and value is not None else value
        for key, value in arguments.items()
    }

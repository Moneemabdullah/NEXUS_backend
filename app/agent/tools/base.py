"""Tool contracts.

A tool is a named, typed, server-side function. The model can only *request* a tool by
name with JSON arguments; the backend validates the arguments against the tool's Pydantic
model, checks permissions, and runs the fixed handler. Nothing the model sends is executed
as code.
"""

import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime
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
    # Set only when the call runs because the user approved it (ApprovalService.approve):
    # write tools derive idempotency keys from it (e.g. a deterministic Calendar event id).
    approval_id: uuid.UUID | None = None
    # The user's own text for this turn (never model text, never a server note). None outside
    # a chat turn (approvals, Telegram buttons).
    user_message: str | None = None


class ToolError(Exception):
    """Expected, user-facing tool failure (e.g. 'Task not found'). Message is shown to the model."""


Handler = Callable[[ToolContext, Any], Awaitable[dict[str, Any]]]
# Computes the server-side preview stored with an approval request and shown with the
# approval buttons (local times, before -> after, conflicts, etag, ...). Raising ToolError
# means the action cannot succeed: no approval is created and the model gets the error.
ApprovalPreview = Callable[[ToolContext, Any], Awaitable[dict[str, Any] | None]]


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
    # True for tools whose (persisted) result can quote text that did not come from the user
    # in this conversation: titles of tasks, schedule items, plan blocks or reminders, which
    # may come from Classroom, Calendar or an uploaded document. Running one marks the turn
    # as having read untrusted content (policy rule 5), whatever ``persist_output`` is.
    returns_untrusted: bool = False
    # True only for a tool whose effect is fully resolved server-side from the user's own
    # reply (record_checkin: numbered refs map to the notification's stored ids). Policy
    # rule 5 then ignores the untrusted sources that are just a NEXUS proactive notice or a
    # reply note in the window; any other untrusted source (a tool that read external
    # content this turn) still requires approval.
    allowed_after_notices: bool = False
    # Builds the stub's safe, non-content fields (counts, ids, freshness). Defaults to
    # ``default_output_summary``.
    output_summary: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    # Argument names whose values are never stored: activity input and stored tool calls
    # hold ``REDACTED_ARG`` instead (e.g. a Gmail search query).
    redact_args: frozenset[str] = frozenset()
    # Called by the orchestrator when the policy requires approval (see ApprovalPreview).
    approval_preview: ApprovalPreview | None = None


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


# --- id-preserving summaries ----------------------------------------------------------------

MAX_SUMMARY_REFS = 50
_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_SAFE_KIND = re.compile(r"^[a-z][a-z0-9_]{0,31}$")


def _iso_or_none(value: Any) -> str | None:
    """``value`` if it is an ISO 8601 date or date-time string, else None (never free text)."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        datetime.fromisoformat(value)
    except ValueError:
        try:
            date.fromisoformat(value)
        except ValueError:
            return None
    return value


def summary_ref(row: Any, kind: str | None = None) -> dict[str, Any] | None:
    """``{id, kind, starts_at, ends_at}`` of one result row, or None without a safe id.

    Only identifiers, a short lowercase kind token and ISO timestamps survive: titles,
    descriptions and any other text are dropped, so the ref is safe to store and replay.
    """
    if not isinstance(row, dict):
        return None
    row_id = row.get("id")
    if not isinstance(row_id, str) or not _SAFE_TOKEN.match(row_id):
        return None
    row_kind = kind if kind is not None else row.get("kind")
    return {
        "id": row_id,
        "kind": row_kind if isinstance(row_kind, str) and _SAFE_KIND.match(row_kind) else None,
        "starts_at": _iso_or_none(row.get("starts_at")),
        "ends_at": _iso_or_none(row.get("ends_at")),
    }


def id_output_summary(
    *, items_key: str = "items", kind: str | None = None, limit: int = MAX_SUMMARY_REFS
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """An ``output_summary`` that keeps ``default_output_summary`` plus ``refs``: one
    ``summary_ref`` per row of ``result[items_key]`` (at most ``limit``), so a later turn can
    still name "that event" by id after the untrusted content itself was dropped. ``kind``
    overrides each row's own ``kind`` (e.g. "event" for Calendar rows, which have none)."""

    def summarize(result: dict[str, Any]) -> dict[str, Any]:
        summary = default_output_summary(result)
        rows = result.get(items_key)
        if isinstance(rows, list):
            refs = [ref for row in rows[:limit] if (ref := summary_ref(row, kind)) is not None]
            summary["refs"] = refs
            if len(rows) > limit:
                summary["refs_truncated"] = True
        return summary

    return summarize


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

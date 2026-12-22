"""Runs one validated tool call: savepoint, timeout, error capture and audit record."""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel

from app.agent.activity import ActivityLogger
from app.agent.tools.base import (
    ToolContext,
    ToolError,
    ToolSpec,
    persisted_arguments,
    persisted_output,
)
from app.core.logging import get_logger
from app.models import ActivityType, AgentActivityStatus
from app.utils.redaction import redact_text

logger = get_logger(__name__)

ExecutionStatus = Literal["succeeded", "failed", "timed_out"]

# Hard ceiling for any tool, whatever its spec says: the whole turn must fit in the 300 s
# Vercel function (agent_turn_timeout_seconds is at most 280).
MAX_TOOL_TIMEOUT_SECONDS = 120.0


@dataclass(frozen=True)
class ToolOutcome:
    status: ExecutionStatus
    result: dict[str, Any] | None
    error: str | None
    duration_ms: int
    # What may be stored instead of ``result``; differs only for tools with
    # ``persist_output=False`` (a stub without the untrusted external content).
    persisted_result: dict[str, Any] | None = None
    content_persisted: bool = True

    def to_model_payload(self) -> dict[str, Any]:
        """Sent to the model in the current turn: the full result."""
        if self.status == "succeeded":
            return {"status": "ok", "result": self.result}
        return {"status": "error", "error": self.error}

    def to_persisted_payload(self) -> dict[str, Any]:
        """Stored as the conversation's tool message and replayed in later turns."""
        if self.status == "succeeded" and not self.content_persisted:
            return {"status": "ok", "result": self.persisted_result}
        return self.to_model_payload()

    @property
    def stored_result(self) -> dict[str, Any] | None:
        return self.result if self.content_persisted else self.persisted_result


async def execute_tool(
    tool: ToolSpec,
    args: BaseModel,
    ctx: ToolContext,
    activity: ActivityLogger,
    *,
    default_timeout: float,
    via_approval: bool = False,
) -> ToolOutcome:
    """Run ``tool`` inside a SAVEPOINT so a failure undoes only this tool's changes."""
    timeout = min(tool.timeout_seconds or default_timeout, MAX_TOOL_TIMEOUT_SECONDS)
    started = datetime.now(UTC)
    result: dict[str, Any] | None = None
    error: str | None = None
    status: ExecutionStatus = "succeeded"
    try:
        async with ctx.session.begin_nested():
            result = await asyncio.wait_for(tool.handler(ctx, args), timeout=timeout)
    except ToolError as exc:
        status, error = "failed", redact_text(str(exc))
    except TimeoutError:
        status, error = "timed_out", f"The tool did not finish within {timeout:g} seconds."
    except Exception as exc:  # unexpected bug or database error: never leak internals
        logger.exception("tool_execution_error", tool=tool.name, error_type=type(exc).__name__)
        status, error = "failed", "The tool failed due to an internal error."
    completed = datetime.now(UTC)
    stored = persisted_output(tool, status, result)

    await activity.record(
        activity_type=ActivityType.TOOL_EXECUTION,
        action=f"tool.{tool.name}",
        status=AgentActivityStatus.SUCCEEDED
        if status == "succeeded"
        else AgentActivityStatus.FAILED,
        summary=f"{tool.action_label or tool.name}: {status.replace('_', ' ')}"
        + (" (after approval)" if via_approval else ""),
        tool_name=tool.name,
        input=persisted_arguments(tool, args.model_dump(mode="json")),
        output=stored,
        error=error,
        started_at=started,
        completed_at=completed,
    )
    return ToolOutcome(
        status=status,
        result=result,
        error=error,
        duration_ms=int((completed - started).total_seconds() * 1000),
        persisted_result=stored,
        content_persisted=tool.persist_output,
    )

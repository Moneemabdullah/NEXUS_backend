"""Runs one validated tool call: savepoint, timeout, error capture and audit record."""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel

from app.agent.activity import ActivityLogger
from app.agent.tools.base import ToolContext, ToolError, ToolSpec
from app.core.logging import get_logger
from app.models import ActivityType, AgentActivityStatus
from app.utils.redaction import redact_text

logger = get_logger(__name__)

ExecutionStatus = Literal["succeeded", "failed", "timed_out"]


@dataclass(frozen=True)
class ToolOutcome:
    status: ExecutionStatus
    result: dict[str, Any] | None
    error: str | None
    duration_ms: int

    def to_model_payload(self) -> dict[str, Any]:
        if self.status == "succeeded":
            return {"status": "ok", "result": self.result}
        return {"status": "error", "error": self.error}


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
    timeout = tool.timeout_seconds or default_timeout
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

    await activity.record(
        activity_type=ActivityType.TOOL_EXECUTION,
        action=f"tool.{tool.name}",
        status=AgentActivityStatus.SUCCEEDED
        if status == "succeeded"
        else AgentActivityStatus.FAILED,
        summary=f"{tool.action_label or tool.name}: {status.replace('_', ' ')}"
        + (" (after approval)" if via_approval else ""),
        tool_name=tool.name,
        input=args.model_dump(mode="json"),
        output=result,
        error=error,
        started_at=started,
        completed_at=completed,
    )
    return ToolOutcome(
        status=status,
        result=result,
        error=error,
        duration_ms=int((completed - started).total_seconds() * 1000),
    )

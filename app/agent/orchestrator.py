"""Provider-independent tool-calling loop.

    request model -> for each tool call: look up, validate, check policy, approve or run,
    record -> feed results back -> repeat until a final answer or a limit is reached.

Safety properties:
- Only registered tools run; arguments are validated by the tool's Pydantic model.
- Permission decisions come from ``PermissionPolicy``; the model cannot bypass them.
- Bounded by max iterations, max tool calls per turn and a turn timeout. On the last
  iteration tools are withheld so the model must answer in text.
- Identical write calls within one turn run once (duplicate protection).
- WRITE tools need approval once untrusted content entered the turn: a tool with
  ``persist_output=False`` or ``returns_untrusted=True`` ran, or the caller passed
  ``untrusted_context`` (policy rule 5).
- Tools with ``persist_output=False`` (untrusted external content) give the model their full
  result in this turn only: ``TurnResult.new_messages`` (what gets stored and replayed in
  later turns) holds a stub with the same ``tool_call_id``, and arguments named in
  ``redact_args`` are replaced by a placeholder in the stored assistant tool calls.
"""

import asyncio
import json
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from app.agent.activity import ActivityLogger
from app.agent.approvals import create_approval
from app.agent.context import UNTRUSTED_PROACTIVE_NOTICE, UNTRUSTED_REPLY_NOTE
from app.agent.executor import MAX_TOOL_TIMEOUT_SECONDS, execute_tool
from app.agent.policy import Decision, PermissionPolicy
from app.agent.tool_router import select_tool_names
from app.agent.tools.base import ToolContext, ToolError, ToolSpec, persisted_arguments
from app.agent.tools.registry import ArgumentValidationError, ToolRegistry
from app.ai.errors import LLMInvalidRequestError
from app.ai.provider import LLMProvider
from app.ai.types import LLMMessage, LLMResponse, TokenUsage, ToolCall, ToolDefinition
from app.core.logging import get_logger
from app.models import ActivityType, AgentActivityStatus, AutonomyLevel
from app.utils.redaction import redact_text

logger = get_logger(__name__)

NO_ANSWER = "I wasn't able to produce a response. Please try again."
# Untrusted sources that are only NEXUS's own proactive notices or reply notes in the window.
NOTICE_SOURCES = frozenset({UNTRUSTED_PROACTIVE_NOTICE, UNTRUSTED_REPLY_NOTE})
OMITTED_PREVIEW = "preview not stored (it may quote untrusted content); see the approval request"
_TOOL_LIMIT_MESSAGE = "Tool call limit reached for this message; no more tools will run."


class TurnState(StrEnum):
    COMPLETED = "completed"
    ITERATION_LIMIT = "iteration_limit"
    TOOL_LIMIT = "tool_call_limit"


class ToolCallStatus(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    INVALID_ARGUMENTS = "invalid_arguments"
    UNKNOWN_TOOL = "unknown_tool"
    DENIED = "denied"
    APPROVAL_REQUIRED = "approval_required"
    DUPLICATE = "duplicate"
    LIMIT_REACHED = "limit_reached"


@dataclass(frozen=True)
class OrchestratorLimits:
    max_iterations: int
    max_tool_calls: int
    default_tool_timeout: float
    # Token budget for the tool definitions sent per model call (see app.agent.tool_router).
    # None: every tool, with its full schema.
    tool_budget_tokens: int | None = None


@dataclass(frozen=True)
class AgentEvent:
    """Structured internal event (kept in the turn's activity record, not sent to clients)."""

    type: str
    data: dict[str, Any]
    at: datetime


@dataclass(frozen=True)
class ToolCallRecord:
    name: str
    status: ToolCallStatus
    approval_id: uuid.UUID | None = None


@dataclass
class TurnResult:
    final_message: str
    # The turn's messages as they may be stored: untrusted tool content replaced by stubs.
    new_messages: list[LLMMessage]
    state: TurnState
    iterations: int = 0
    usage: TokenUsage = field(default_factory=TokenUsage)
    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    events: list[AgentEvent] = field(default_factory=list)
    model: str = ""


class Orchestrator:
    def __init__(
        self,
        provider: LLMProvider,
        registry: ToolRegistry,
        policy: PermissionPolicy,
        limits: OrchestratorLimits,
        *,
        approval_ttl: timedelta,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.provider = provider
        self.registry = registry
        self.policy = policy
        self.limits = limits
        self.approval_ttl = approval_ttl
        self.now = now

    async def run(
        self,
        messages: list[LLMMessage],
        *,
        ctx: ToolContext,
        autonomy: AutonomyLevel,
        activity: ActivityLogger,
        untrusted_context: Iterable[str] = (),
    ) -> TurnResult:
        """``untrusted_context`` names untrusted text already in ``messages`` before any tool
        runs (e.g. a proactive briefing in the history, a reply note quoting item titles):
        it counts like a tool that returned untrusted content (policy rule 5)."""
        conversation = list(messages)
        result = TurnResult(final_message="", new_messages=[], state=TurnState.COMPLETED)
        if self.limits.tool_budget_tokens is None:
            tools = self.registry.definitions()
        else:
            tools = self.registry.definitions(
                select_tool_names(
                    self.registry, conversation, budget_tokens=self.limits.tool_budget_tokens
                ),
                compact=True,
            )
        executed_writes: set[str] = set()
        # Sources of untrusted external content in this turn (see policy rule 5): tools that
        # returned it, plus what the context already holds.
        untrusted: set[str] = set(untrusted_context)
        tool_calls_used = 0

        def event(kind: str, **data: Any) -> None:
            result.events.append(AgentEvent(type=kind, data=data, at=self.now()))

        for iteration in range(1, self.limits.max_iterations + 1):
            last = iteration == self.limits.max_iterations
            budget_left = tool_calls_used < self.limits.max_tool_calls
            offer_tools = tools if (not last and budget_left) else None
            event("llm_request", iteration=iteration, tools_offered=offer_tools is not None)

            response = await self._complete(conversation, offer_tools, event)
            result.iterations = iteration
            result.usage = result.usage + response.usage
            result.model = response.model
            event(
                "llm_response",
                iteration=iteration,
                tool_calls=len(response.tool_calls),
                finish_reason=response.finish_reason,
            )

            # Tool calls are only honoured when tools were offered: on the last iteration (or
            # once the budget is spent) any calls the model returns anyway are ignored.
            calls = response.tool_calls if offer_tools is not None else ()
            if not calls:
                result.final_message = (response.content or "").strip() or NO_ANSWER
                result.new_messages.append(
                    LLMMessage(role="assistant", content=result.final_message)
                )
                return result

            assistant = LLMMessage(role="assistant", content=response.content, tool_calls=calls)
            conversation.append(assistant)
            result.new_messages.append(
                replace(assistant, tool_calls=tuple(self._stored_call(c) for c in calls))
            )

            for call in calls:
                if tool_calls_used >= self.limits.max_tool_calls:
                    status, payload = (
                        ToolCallStatus.LIMIT_REACHED,
                        {
                            "status": "error",
                            "error": _TOOL_LIMIT_MESSAGE,
                        },
                    )
                    result.state = TurnState.TOOL_LIMIT
                    approval_id = None
                    stored_payload = None
                else:
                    tool_calls_used += 1
                    status, payload, approval_id, stored_payload = await self._handle_call(
                        call,
                        ctx=ctx,
                        autonomy=autonomy,
                        activity=activity,
                        executed_writes=executed_writes,
                        untrusted=untrusted,
                    )
                event("tool_call", name=call.name, status=status.value)
                result.tool_calls.append(ToolCallRecord(call.name, status, approval_id))
                tool_message = LLMMessage(
                    role="tool",
                    content=json.dumps(payload, default=str),
                    tool_call_id=call.id,
                    name=call.name,
                )
                conversation.append(tool_message)
                result.new_messages.append(
                    tool_message
                    if stored_payload is None
                    else replace(tool_message, content=json.dumps(stored_payload, default=str))
                )

        # Unreachable when max_iterations >= 1: the last iteration offers no tools. Kept as a
        # guard in case a provider returns tool calls anyway.
        result.state = TurnState.ITERATION_LIMIT
        result.final_message = (
            "I stopped before finishing because this request needed too many steps. "
            "What was done so far is recorded in the activity log."
        )
        result.new_messages.append(LLMMessage(role="assistant", content=result.final_message))
        return result

    async def _complete(
        self,
        conversation: list[LLMMessage],
        tools: list[ToolDefinition] | None,
        event: Callable[..., None],
    ) -> LLMResponse:
        """Call the provider, retrying once when the model emitted a malformed tool call."""
        try:
            return await self.provider.complete(conversation, tools=tools)
        except LLMInvalidRequestError as exc:
            if tools is None or exc.provider_code != "tool_use_failed":
                raise
            event("llm_retry", reason="tool_use_failed")
            return await self.provider.complete(conversation, tools=tools)

    def _stored_call(self, call: ToolCall) -> ToolCall:
        """``call`` as it may be stored: values of the tool's ``redact_args`` replaced."""
        tool = self.registry.get(call.name)
        if tool is None or not tool.redact_args:
            return call
        try:
            parsed = json.loads(call.arguments or "{}")
        except ValueError:
            parsed = None
        stored = persisted_arguments(tool, parsed) if isinstance(parsed, dict) else {}
        return replace(call, arguments=json.dumps(stored))

    async def _handle_call(
        self,
        call: ToolCall,
        *,
        ctx: ToolContext,
        autonomy: AutonomyLevel,
        activity: ActivityLogger,
        executed_writes: set[str],
        untrusted: set[str],
    ) -> tuple[ToolCallStatus, dict[str, Any], uuid.UUID | None, dict[str, Any] | None]:
        """Returns (status, payload for the model, approval id, payload to store instead of
        the model's payload, or None to store it unchanged)."""
        tool = self.registry.get(call.name)
        if tool is None:
            await self._record_rejection(activity, call.name, "Unknown tool requested.")
            return (
                ToolCallStatus.UNKNOWN_TOOL,
                {
                    "status": "error",
                    "error": f"Unknown tool '{call.name[:64]}'. Use only the tools provided.",
                },
                None,
                None,
            )

        try:
            args = self.registry.validate_arguments(tool, call.arguments)
        except ArgumentValidationError as exc:
            await self._record_rejection(activity, tool.name, "Invalid tool arguments.")
            return (
                ToolCallStatus.INVALID_ARGUMENTS,
                {
                    "status": "error",
                    "error": "Invalid arguments.",
                    "issues": exc.issues,
                },
                None,
                None,
            )

        sources = untrusted - NOTICE_SOURCES if tool.allowed_after_notices else untrusted
        decision = self.policy.evaluate(tool, autonomy, untrusted_content=bool(sources))
        if decision.decision is Decision.DENY:
            await self._record_rejection(activity, tool.name, decision.reason)
            return (
                ToolCallStatus.DENIED,
                {"status": "denied", "error": decision.reason},
                None,
                None,
            )

        arguments = args.model_dump(mode="json")
        if decision.decision is Decision.REQUIRE_APPROVAL:
            preview: dict[str, Any] | None = None
            if tool.approval_preview is not None:
                preview_status, preview, preview_error = await self._preview(tool, args, ctx)
                if preview_error is not None:
                    # The action cannot succeed (missing scope, unknown item, ...): asking the
                    # user to approve it would only produce a doomed approval.
                    await self._record_rejection(activity, tool.name, preview_error)
                    return (
                        preview_status,
                        {"status": "error", "error": preview_error},
                        None,
                        None,
                    )
            approval = await create_approval(
                ctx.session,
                user_id=ctx.user_id,
                conversation_id=ctx.conversation_id,
                tool=tool,
                arguments=arguments,
                ttl=self.approval_ttl,
                now=self.now(),
                preview=preview,
            )
            now = self.now()
            await activity.record(
                activity_type=ActivityType.APPROVAL_REQUEST,
                action=f"approval.request.{tool.name}",
                status=AgentActivityStatus.AWAITING_APPROVAL,
                summary=f"Approval requested: {tool.action_label or tool.name}",
                tool_name=tool.name,
                input=persisted_arguments(tool, arguments),
                output={"approval_id": str(approval.id)},
                requires_approval=True,
                started_at=now,
                completed_at=now,
            )
            payload: dict[str, Any] = {
                "status": "approval_required",
                "approval_id": str(approval.id),
                "action": approval.action,
                "message": "Not done yet. The user must approve this in NEXUS before it runs.",
            }
            stored_payload: dict[str, Any] | None = None
            if approval.preview is not None:
                payload["preview"] = approval.preview
                if not tool.persist_output:
                    # The preview may quote untrusted content: this turn only, like results.
                    stored_payload = {**payload, "preview": {"omitted": OMITTED_PREVIEW}}
            return ToolCallStatus.APPROVAL_REQUIRED, payload, approval.id, stored_payload

        if tool.access == "write":
            key = f"{tool.name}:{json.dumps(arguments, sort_keys=True)}"
            if key in executed_writes:
                return (
                    ToolCallStatus.DUPLICATE,
                    {
                        "status": "skipped",
                        "error": "An identical change was already made in this turn; not repeated.",
                    },
                    None,
                    None,
                )
            executed_writes.add(key)

        outcome = await execute_tool(
            tool, args, ctx, activity, default_timeout=self.limits.default_tool_timeout
        )
        if (not tool.persist_output or tool.returns_untrusted) and outcome.status == "succeeded":
            untrusted.add(tool.name)
        status = {
            "succeeded": ToolCallStatus.SUCCEEDED,
            "failed": ToolCallStatus.FAILED,
            "timed_out": ToolCallStatus.TIMED_OUT,
        }[outcome.status]
        stored = None if outcome.content_persisted else outcome.to_persisted_payload()
        return status, outcome.to_model_payload(), None, stored

    async def _preview(
        self, tool: ToolSpec, args: Any, ctx: ToolContext
    ) -> tuple[ToolCallStatus, dict[str, Any] | None, str | None]:
        """Run ``tool.approval_preview`` under the tool's timeout, inside a SAVEPOINT so a
        failure leaves the turn's transaction usable. Returns (status, preview, error)."""
        assert tool.approval_preview is not None
        timeout = min(
            tool.timeout_seconds or self.limits.default_tool_timeout, MAX_TOOL_TIMEOUT_SECONDS
        )
        try:
            async with ctx.session.begin_nested():
                preview = await asyncio.wait_for(tool.approval_preview(ctx, args), timeout)
        except ToolError as exc:
            return ToolCallStatus.FAILED, None, redact_text(str(exc))
        except TimeoutError:
            return (
                ToolCallStatus.TIMED_OUT,
                None,
                f"Preparing the approval did not finish within {timeout:g} seconds.",
            )
        except Exception as exc:  # unexpected bug or database error: never leak internals
            # No traceback: a database error's message can hold bound parameters (titles).
            logger.error("approval_preview_error", tool=tool.name, error_type=type(exc).__name__)
            return (
                ToolCallStatus.FAILED,
                None,
                "Preparing the approval failed due to an internal error.",
            )
        if preview is not None and not isinstance(preview, dict):
            logger.error("approval_preview_invalid", tool=tool.name)
            return (
                ToolCallStatus.FAILED,
                None,
                "Preparing the approval failed due to an internal error.",
            )
        return ToolCallStatus.APPROVAL_REQUIRED, preview, None

    async def _record_rejection(
        self, activity: ActivityLogger, tool_name: str, reason: str
    ) -> None:
        now = self.now()
        await activity.record(
            activity_type=ActivityType.TOOL_EXECUTION,
            action=f"tool.{tool_name[:64]}",
            status=AgentActivityStatus.FAILED,
            summary=f"Tool call rejected: {reason}",
            tool_name=tool_name[:64],
            error=reason,
            started_at=now,
            completed_at=now,
        )

"""Approval requests: created by the orchestrator, resolved only by an authenticated user."""

import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.activity import ActivityLogger
from app.agent.executor import execute_tool
from app.agent.policy import Decision, PermissionPolicy
from app.agent.tools.base import PermissionLevel, ToolContext, ToolSpec
from app.agent.tools.registry import ArgumentValidationError, ToolRegistry
from app.core.config import Settings
from app.core.errors import AppError, NotFoundError
from app.models import (
    ActivityType,
    AgentActivityStatus,
    ApprovalRequest,
    ApprovalStatus,
    UserProfile,
)
from app.utils.redaction import sanitize
from app.utils.time import ensure_aware


class ApprovalConflictError(AppError):
    status_code = 409
    code = "approval_not_pending"


def _json_default(value: Any) -> str:
    isoformat = getattr(value, "isoformat", None)
    return str(isoformat()) if callable(isoformat) else str(value)


def normalize_preview(preview: dict[str, Any] | None) -> dict[str, Any] | None:
    """JSON-safe copy of a preview (datetimes as ISO strings), secrets redacted, bounded."""
    if preview is None:
        return None
    plain = json.loads(json.dumps(preview, default=_json_default))
    bounded = sanitize(plain, max_string=1000, max_items=100)
    return bounded if isinstance(bounded, dict) else None


async def create_approval(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID | None,
    tool: ToolSpec,
    arguments: dict[str, Any],
    ttl: timedelta,
    now: datetime,
    preview: dict[str, Any] | None = None,
) -> ApprovalRequest:
    """``preview`` is the tool's server-computed ``approval_preview`` (never model text)."""
    approval = ApprovalRequest(
        user_id=user_id,
        conversation_id=conversation_id,
        action=tool.action_label or tool.name,
        tool_name=tool.name,
        arguments=arguments,
        status=ApprovalStatus.PENDING,
        expires_at=now + ttl,
        preview=normalize_preview(preview),
    )
    session.add(approval)
    await session.flush()
    return approval


async def expire_stale(session: AsyncSession, user_id: uuid.UUID, now: datetime) -> None:
    await session.execute(
        update(ApprovalRequest)
        .where(
            ApprovalRequest.user_id == user_id,
            ApprovalRequest.status == ApprovalStatus.PENDING,
            ApprovalRequest.expires_at <= now,
        )
        .values(status=ApprovalStatus.EXPIRED, resolved_at=now)
        # "fetch": re-read the affected ids instead of comparing datetimes in Python against
        # objects already in the session (which may be naive on some drivers).
        .execution_options(synchronize_session="fetch")
    )


async def list_approvals(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    status: ApprovalStatus | None,
    limit: int,
    offset: int,
    now: datetime,
) -> tuple[list[ApprovalRequest], int]:
    await expire_stale(session, user_id, now)
    await session.commit()
    base = select(ApprovalRequest).where(ApprovalRequest.user_id == user_id)
    if status is not None:
        base = base.where(ApprovalRequest.status == status)
    total = await session.scalar(select(func.count()).select_from(base.subquery())) or 0
    rows = await session.scalars(
        base.order_by(
            ApprovalRequest.created_at.desc(),
            ApprovalRequest.expires_at.desc(),
            ApprovalRequest.id,
        )
        .limit(limit)
        .offset(offset)
    )
    return list(rows.all()), total


class ApprovalService:
    def __init__(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        settings: Settings,
        registry: ToolRegistry,
        policy: PermissionPolicy,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.session = session
        self.user_id = user_id
        self.settings = settings
        self.registry = registry
        self.policy = policy
        self.now = now

    async def _get_pending_locked(self, approval_id: uuid.UUID) -> ApprovalRequest:
        approval = await self.session.scalar(
            select(ApprovalRequest)
            .where(ApprovalRequest.id == approval_id, ApprovalRequest.user_id == self.user_id)
            .with_for_update()
        )
        if approval is None:
            raise NotFoundError("Approval request not found.")
        if (
            approval.status is ApprovalStatus.PENDING
            and ensure_aware(approval.expires_at) <= self.now()
        ):
            approval.status = ApprovalStatus.EXPIRED
            approval.resolved_at = self.now()
            await self.session.commit()
        if approval.status is not ApprovalStatus.PENDING:
            raise ApprovalConflictError(
                f"This request is already {approval.status.value}.",
                details={"status": approval.status.value},
            )
        return approval

    async def reject(self, approval_id: uuid.UUID, reason: str | None) -> ApprovalRequest:
        approval = await self._get_pending_locked(approval_id)
        now = self.now()
        approval.status = ApprovalStatus.REJECTED
        approval.resolved_at = now
        await ActivityLogger(self.session, self.user_id, approval.conversation_id).record(
            activity_type=ActivityType.APPROVAL_RESOLUTION,
            action=f"approval.reject.{approval.tool_name}",
            status=AgentActivityStatus.SUCCEEDED,
            summary=f"Rejected: {approval.action}",
            tool_name=approval.tool_name,
            input={"approval_id": str(approval.id), "reason": reason},
            started_at=now,
            completed_at=now,
        )
        await self.session.commit()
        return approval

    async def approve(self, approval_id: uuid.UUID) -> ApprovalRequest:
        """Mark approved, then run the stored tool call with the user's identity."""
        approval = await self._get_pending_locked(approval_id)
        now = self.now()
        activity = ActivityLogger(self.session, self.user_id, approval.conversation_id)
        approval.status = ApprovalStatus.APPROVED
        approval.resolved_at = now
        await activity.record(
            activity_type=ActivityType.APPROVAL_RESOLUTION,
            action=f"approval.approve.{approval.tool_name}",
            status=AgentActivityStatus.SUCCEEDED,
            summary=f"Approved: {approval.action}",
            tool_name=approval.tool_name,
            input={"approval_id": str(approval.id)},
            started_at=now,
            completed_at=now,
        )

        tool = self.registry.get(approval.tool_name)
        if tool is None or tool.permission is PermissionLevel.ADMIN:
            return await self._finish(approval, error="This action is no longer available.")
        try:
            args = self.registry.validate_arguments(tool, approval.arguments)
        except ArgumentValidationError:
            return await self._finish(approval, error="The stored arguments are no longer valid.")
        # Re-check policy at execution time; approval satisfies REQUIRE_APPROVAL, never DENY.
        profile = await self.session.scalar(
            select(UserProfile).where(UserProfile.user_id == self.user_id)
        )
        autonomy = profile.autonomy_level if profile else None
        if autonomy is not None and self.policy.evaluate(tool, autonomy).decision is Decision.DENY:
            return await self._finish(approval, error="This action is not permitted.")

        ctx = ToolContext(
            session=self.session,
            user_id=self.user_id,
            settings=self.settings,
            timezone=profile.timezone if profile else self.settings.default_timezone,
            now=self.now,
            conversation_id=approval.conversation_id,
            approval_id=approval.id,
        )
        outcome = await execute_tool(
            tool,
            args,
            ctx,
            activity,
            default_timeout=self.settings.agent_default_tool_timeout_seconds,
            via_approval=True,
        )
        if outcome.status == "succeeded":
            return await self._finish(approval, result=outcome.stored_result)
        return await self._finish(approval, error=outcome.error or "The action failed.")

    async def _finish(
        self,
        approval: ApprovalRequest,
        *,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> ApprovalRequest:
        approval.status = ApprovalStatus.FAILED if error else ApprovalStatus.EXECUTED
        approval.result = sanitize(result) if result is not None else None
        approval.error_message = error
        await self.session.commit()
        return approval

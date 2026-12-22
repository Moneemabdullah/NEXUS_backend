"""Approval requests: list them, and approve or reject one (the only way they resolve)."""

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Body, Depends, Query, status

from app.agent.approvals import ApprovalService, list_approvals
from app.agent.dependencies import get_permission_policy, get_tool_registry
from app.agent.policy import PermissionPolicy
from app.agent.tools.registry import ToolRegistry
from app.core.auth import CurrentUser
from app.core.config import Settings, get_app_settings
from app.database.session import DbSession
from app.models import ApprovalStatus
from app.schemas.approvals import ApprovalRead, ApprovalRejectRequest
from app.schemas.pagination import Page, PageParams, page_params

router = APIRouter(prefix="/approvals", tags=["approvals"])


def _service(
    user: CurrentUser,
    session: DbSession,
    settings: Annotated[Settings, Depends(get_app_settings)],
    registry: Annotated[ToolRegistry, Depends(get_tool_registry)],
    policy: Annotated[PermissionPolicy, Depends(get_permission_policy)],
) -> ApprovalService:
    return ApprovalService(session, user.id, settings, registry, policy)


Service = Annotated[ApprovalService, Depends(_service)]


@router.get(
    "",
    response_model=Page[ApprovalRead],
    status_code=status.HTTP_200_OK,
    summary="List approval requests, newest first",
)
async def get_approvals(
    user: CurrentUser,
    session: DbSession,
    page: Annotated[PageParams, Depends(page_params)],
    approval_status: Annotated[
        ApprovalStatus | None, Query(alias="status", description="Filter by status")
    ] = None,
) -> Page[ApprovalRead]:
    items, total = await list_approvals(
        session,
        user.id,
        status=approval_status,
        limit=page.limit,
        offset=page.offset,
        now=datetime.now(UTC),
    )
    return Page[ApprovalRead](
        items=[ApprovalRead.model_validate(item) for item in items],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post(
    "/{approval_id}/approve",
    response_model=ApprovalRead,
    status_code=status.HTTP_200_OK,
    summary="Approve a pending request and run the held action",
)
async def approve(approval_id: uuid.UUID, service: Service) -> ApprovalRead:
    return ApprovalRead.model_validate(await service.approve(approval_id))


@router.post(
    "/{approval_id}/reject",
    response_model=ApprovalRead,
    status_code=status.HTTP_200_OK,
    summary="Reject a pending request",
)
async def reject(
    approval_id: uuid.UUID,
    service: Service,
    body: Annotated[ApprovalRejectRequest | None, Body()] = None,
) -> ApprovalRead:
    reason = body.reason if body is not None else None
    return ApprovalRead.model_validate(await service.reject(approval_id, reason))

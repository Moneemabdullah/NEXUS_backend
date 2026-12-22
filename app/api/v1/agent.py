"""Agent introspection: the tool catalogue and the user's activity log."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, select

from app.agent.dependencies import get_tool_registry
from app.agent.tools.base import PermissionLevel
from app.agent.tools.registry import ToolRegistry
from app.core.auth import CurrentUser
from app.core.config import Settings, get_app_settings
from app.database.session import DbSession
from app.models import ActivityType, AgentActivity, AgentActivityStatus
from app.schemas.agent import ActivityRead, ToolRead
from app.schemas.pagination import Page, PageParams, page_params

router = APIRouter(prefix="/agent", tags=["agent"])


@router.get(
    "/tools",
    response_model=list[ToolRead],
    status_code=status.HTTP_200_OK,
    summary="List the tools the assistant may use",
)
async def list_tools(
    _user: CurrentUser,
    settings: Annotated[Settings, Depends(get_app_settings)],
    registry: Annotated[ToolRegistry, Depends(get_tool_registry)],
) -> list[ToolRead]:
    return [
        ToolRead(
            name=tool.name,
            description=tool.description,
            permission=tool.permission,
            access=tool.access,
            requires_approval=tool.requires_approval
            or tool.permission is PermissionLevel.SENSITIVE,
            timeout_seconds=tool.timeout_seconds or settings.agent_default_tool_timeout_seconds,
            parameters=tool.args_model.model_json_schema(),
        )
        for tool in registry.list_tools()
        if tool.permission is not PermissionLevel.ADMIN
    ]


@router.get(
    "/activity",
    response_model=Page[ActivityRead],
    status_code=status.HTTP_200_OK,
    summary="List the agent's activity log, newest first",
)
async def list_activity(
    user: CurrentUser,
    session: DbSession,
    page: Annotated[PageParams, Depends(page_params)],
    activity_status: Annotated[
        AgentActivityStatus | None, Query(alias="status", description="Filter by status")
    ] = None,
    activity_type: Annotated[ActivityType | None, Query(description="Filter by type")] = None,
    conversation_id: Annotated[
        uuid.UUID | None, Query(description="Filter by conversation")
    ] = None,
    tool_name: Annotated[
        str | None, Query(max_length=64, description="Filter by tool name")
    ] = None,
) -> Page[ActivityRead]:
    base = select(AgentActivity).where(AgentActivity.user_id == user.id)
    if activity_status is not None:
        base = base.where(AgentActivity.status == activity_status)
    if activity_type is not None:
        base = base.where(AgentActivity.activity_type == activity_type)
    if conversation_id is not None:
        base = base.where(AgentActivity.conversation_id == conversation_id)
    if tool_name is not None:
        base = base.where(AgentActivity.tool_name == tool_name)

    total = await session.scalar(select(func.count()).select_from(base.subquery())) or 0
    rows = await session.scalars(
        base.order_by(
            AgentActivity.created_at.desc(),
            AgentActivity.started_at.desc().nulls_last(),
            AgentActivity.id,
        )
        .limit(page.limit)
        .offset(page.offset)
    )
    return Page[ActivityRead](
        items=[ActivityRead.model_validate(row) for row in rows.all()],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )

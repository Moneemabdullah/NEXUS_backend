"""Conversation endpoints."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from app.agent.dependencies import get_permission_policy, get_tool_registry
from app.agent.policy import PermissionPolicy
from app.agent.tools.registry import ToolRegistry
from app.ai.dependencies import get_llm_provider
from app.ai.provider import LLMProvider
from app.conversations.repository import ConversationRepository
from app.conversations.service import ConversationService, TurnOutcome
from app.core.auth import CurrentUser
from app.core.config import Settings, get_app_settings
from app.database.session import DbSession
from app.models import ConversationStatus
from app.schemas.conversations import (
    ConversationCreate,
    ConversationCreated,
    ConversationRead,
    MessageCreate,
    MessageRead,
    TokenUsageRead,
    ToolCallSummary,
    TurnRead,
)
from app.schemas.pagination import Page, PageParams, page_params
from app.telegram.approvals import notify_pending_approvals
from app.telegram.dependencies import TelegramBot

router = APIRouter(prefix="/conversations", tags=["conversations"])


def get_conversation_service(
    session: DbSession,
    user: CurrentUser,
    settings: Annotated[Settings, Depends(get_app_settings)],
    provider: Annotated[LLMProvider, Depends(get_llm_provider)],
    registry: Annotated[ToolRegistry, Depends(get_tool_registry)],
    policy: Annotated[PermissionPolicy, Depends(get_permission_policy)],
) -> ConversationService:
    return ConversationService(
        session=session,
        user=user,
        settings=settings,
        provider=provider,
        registry=registry,
        policy=policy,
    )


Service = Annotated[ConversationService, Depends(get_conversation_service)]


async def _notify_approvals(service: ConversationService, bot: TelegramBot, turn: TurnRead) -> None:
    """Approvals created in this turn also go to the owner's linked Telegram, with buttons."""
    await notify_pending_approvals(
        service.session, service.settings, bot, service.user_id, turn.pending_approval_ids
    )


def _turn_read(outcome: TurnOutcome) -> TurnRead:
    result = outcome.result
    return TurnRead(
        conversation=ConversationRead.model_validate(outcome.conversation),
        user_message=MessageRead.model_validate(outcome.user_message),
        assistant_message=MessageRead.model_validate(outcome.assistant_message),
        state=result.state,
        tool_calls=[
            ToolCallSummary(name=t.name, status=t.status, approval_id=t.approval_id)
            for t in result.tool_calls
        ],
        pending_approval_ids=[t.approval_id for t in result.tool_calls if t.approval_id],
        usage=TokenUsageRead(
            prompt_tokens=result.usage.prompt_tokens,
            completion_tokens=result.usage.completion_tokens,
            total_tokens=result.usage.total_tokens,
        ),
        model=result.model,
    )


@router.post(
    "",
    response_model=ConversationCreated,
    status_code=status.HTTP_201_CREATED,
    summary="Create a conversation, optionally sending the first message",
)
async def create_conversation(
    body: ConversationCreate, service: Service, bot: TelegramBot
) -> ConversationCreated:
    if body.message is None:
        conversation = await service.create_conversation(body.title)
        return ConversationCreated(conversation=ConversationRead.model_validate(conversation))
    outcome = await service.send_message(body.message, title=body.title)
    turn = _turn_read(outcome)
    await _notify_approvals(service, bot, turn)
    return ConversationCreated(conversation=turn.conversation, turn=turn)


@router.get("", response_model=Page[ConversationRead], summary="List conversations")
async def list_conversations(
    session: DbSession,
    user: CurrentUser,
    page: Annotated[PageParams, Depends(page_params)],
    status_filter: Annotated[ConversationStatus | None, Query(alias="status")] = None,
) -> Page[ConversationRead]:
    items, total = await ConversationRepository(session, user.id).list_conversations(
        status=status_filter, limit=page.limit, offset=page.offset
    )
    return Page(
        items=[ConversationRead.model_validate(c) for c in items],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/{conversation_id}", response_model=ConversationRead, summary="Get a conversation")
async def get_conversation(
    conversation_id: uuid.UUID, session: DbSession, user: CurrentUser
) -> ConversationRead:
    conversation = await ConversationRepository(session, user.id).get(conversation_id)
    return ConversationRead.model_validate(conversation)


@router.get(
    "/{conversation_id}/messages",
    response_model=Page[MessageRead],
    summary="Conversation history (user and assistant messages, oldest first)",
)
async def list_messages(
    conversation_id: uuid.UUID,
    session: DbSession,
    user: CurrentUser,
    page: Annotated[PageParams, Depends(page_params)],
) -> Page[MessageRead]:
    repo = ConversationRepository(session, user.id)
    await repo.get(conversation_id)
    items, total = await repo.visible_messages(
        conversation_id, limit=page.limit, offset=page.offset
    )
    return Page(
        items=[MessageRead.model_validate(m) for m in items],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post(
    "/{conversation_id}/messages",
    response_model=TurnRead,
    summary="Send a message and get the assistant's reply",
)
async def send_message(
    conversation_id: uuid.UUID, body: MessageCreate, service: Service, bot: TelegramBot
) -> TurnRead:
    outcome = await service.send_message(body.content, conversation_id=conversation_id)
    turn = _turn_read(outcome)
    await _notify_approvals(service, bot, turn)
    return turn

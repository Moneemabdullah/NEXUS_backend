"""Notifications: history of what NEXUS sent the user, and a test message."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Body, Depends, Query, status

from app.core.auth import CurrentUser
from app.core.config import Settings, get_app_settings
from app.core.errors import NotFoundError
from app.database.session import DbSession
from app.models import NotificationChannel, NotificationStatus, NotificationType
from app.notifications.service import (
    ChannelNotLinkedError,
    NotificationDraft,
    NotificationService,
    get_notification,
    list_notifications,
)
from app.schemas.notifications import NotificationRead, NotificationTestRequest
from app.schemas.pagination import Page, PageParams, page_params
from app.telegram.dependencies import TelegramBot
from app.telegram.formatting import escape

router = APIRouter(prefix="/notifications", tags=["notifications"])

TEST_TITLE = "NEXUS test notification"
DEFAULT_TEST_MESSAGE = "Notifications from NEXUS reach you here."


@router.get(
    "",
    response_model=Page[NotificationRead],
    status_code=status.HTTP_200_OK,
    summary="List notifications, newest first",
)
async def get_notifications(
    user: CurrentUser,
    session: DbSession,
    page: Annotated[PageParams, Depends(page_params)],
    notification_status: Annotated[
        NotificationStatus | None, Query(alias="status", description="Filter by status")
    ] = None,
    notification_type: Annotated[
        NotificationType | None, Query(description="Filter by type")
    ] = None,
    channel: Annotated[NotificationChannel | None, Query(description="Filter by channel")] = None,
) -> Page[NotificationRead]:
    items, total = await list_notifications(
        session,
        user.id,
        status=notification_status,
        notification_type=notification_type,
        channel=channel,
        limit=page.limit,
        offset=page.offset,
    )
    return Page[NotificationRead](
        items=[NotificationRead.model_validate(item) for item in items],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get(
    "/{notification_id}",
    response_model=NotificationRead,
    status_code=status.HTTP_200_OK,
    summary="Get one notification",
)
async def get_one(
    notification_id: uuid.UUID, user: CurrentUser, session: DbSession
) -> NotificationRead:
    row = await get_notification(session, user.id, notification_id)
    if row is None:
        raise NotFoundError("Notification not found.")
    return NotificationRead.model_validate(row)


@router.post(
    "/test",
    response_model=NotificationRead,
    status_code=status.HTTP_201_CREATED,
    summary="Send a test notification to the linked Telegram account",
    description=(
        "Delivers inside the request. The response carries the real outcome: `sent` "
        "(accepted by Telegram, not necessarily read), `failed`, `queued` (will be retried "
        "later) or `unknown` (timed out; may have arrived, never retried automatically)."
    ),
)
async def send_test(
    user: CurrentUser,
    session: DbSession,
    settings: Annotated[Settings, Depends(get_app_settings)],
    bot: TelegramBot,
    body: Annotated[NotificationTestRequest | None, Body()] = None,
) -> NotificationRead:
    service = NotificationService(session, settings, bot)
    if not await service.is_linked(user.id, NotificationChannel.TELEGRAM):
        raise ChannelNotLinkedError("Link a Telegram account before sending notifications.")
    text = body.message if body is not None and body.message else DEFAULT_TEST_MESSAGE
    row = await service.notify(
        NotificationDraft(
            user_id=user.id,
            notification_type=NotificationType.TEST,
            title=TEST_TITLE,
            message=escape(text),
        )
    )
    return NotificationRead.model_validate(row)

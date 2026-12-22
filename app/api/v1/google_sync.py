"""Explicit Google synchronization (``/integrations/google/sync``) and the helpers shared by
the Phase 5 data routers: a clock dependency, ``Cache-Control: no-store`` and the
``refresh=true`` freshness check."""

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Body, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import CurrentUser
from app.core.config import Settings, get_app_settings
from app.core.logging import get_logger
from app.database.session import DbSession
from app.integrations.errors import IntegrationError, ReauthorizationRequiredError
from app.integrations.google.scopes import GoogleService
from app.integrations.sync import SyncCoordinator, needs_reauthorization, usable
from app.integrations.types import (
    FreshnessState,
    SourceName,
    SourceStatus,
    SyncReport,
    SyncStateItem,
)
from app.schemas.integrations import GoogleSyncRequest
from app.telegram.dependencies import TelegramBot

logger = get_logger(__name__)


# --- shared dependencies -------------------------------------------------------------------


def get_clock() -> Callable[[], datetime]:
    """The current-time source handed to services. Tests override it for fixed times."""
    return lambda: datetime.now(UTC)


Clock = Annotated[Callable[[], datetime], Depends(get_clock)]


def current_user_id(user: CurrentUser) -> uuid.UUID:
    """The authenticated user's id, read once: services commit (and a failed refresh rolls
    back), which expires ORM instances, so routes keep the plain id instead of the ``User``."""
    return user.id


UserId = Annotated[uuid.UUID, Depends(current_user_id)]
AppSettings = Annotated[Settings, Depends(get_app_settings)]


def no_store(response: Response) -> None:
    """Personal data must never be cached by browsers or intermediaries."""
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


NO_STORE = [Depends(no_store)]

RefreshFlag = Annotated[
    bool,
    Query(
        description=(
            "Sync this source from Google first when its data is stale. Upstream failures never "
            "fail the read: stored data is returned with `source_status` describing the problem."
        )
    ),
]

SERVICE_SOURCES: dict[GoogleService, SourceName] = {
    "calendar": "google_calendar",
    "classroom": "google_classroom",
    "gmail": "gmail",
}


async def refresh_source(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    now: Callable[[], datetime],
    service: GoogleService,
    *,
    budget_seconds: float = 15.0,
) -> SourceStatus:
    """``SyncCoordinator.ensure_fresh`` that never fails the surrounding read."""
    coordinator = SyncCoordinator(session, settings, user_id, now=now)
    try:
        return await coordinator.ensure_fresh(service, budget_seconds=budget_seconds)
    except IntegrationError as exc:
        # ensure_fresh should already turn these into a status; stay safe if it does not.
        await session.rollback()
        logger.info("refresh_failed", service=service, error_code=exc.code)
        freshness: FreshnessState = (
            "not_connected" if exc.code == "integration_not_connected" else "error"
        )
        return SourceStatus(
            source=SERVICE_SOURCES[service], freshness=freshness, error_code=exc.code
        )


async def maybe_refresh(
    refresh: bool,
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    now: Callable[[], datetime],
    service: GoogleService,
) -> SourceStatus | None:
    if not refresh:
        return None
    return await refresh_source(session, settings, user_id, now, service)


# --- routes --------------------------------------------------------------------------------

router = APIRouter(prefix="/integrations/google", tags=["google"], dependencies=NO_STORE)


@router.post(
    "/sync",
    response_model=SyncReport,
    status_code=status.HTTP_200_OK,
    summary="Synchronize Calendar, Classroom and Gmail now",
    description=(
        "Runs inside the request within `GOOGLE_SYNC_BUDGET_SECONDS`. Each result reports "
        "`succeeded`, `partial`, `failed` or `skipped` (e.g. `insufficient_scope`). With "
        "`notify: true`, new coursework, important emails, calendar changes and near "
        "deadlines are sent to the linked Telegram account (never repeated). When Google "
        "access was revoked (`reauthorization_required`) and nothing could be synced, the "
        "response is 409 with that code; otherwise the report lists it per service."
    ),
)
async def sync_now(
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
    bot: TelegramBot,
    body: Annotated[GoogleSyncRequest | None, Body()] = None,
) -> SyncReport:
    request = body or GoogleSyncRequest()
    services = list(dict.fromkeys(request.services)) if request.services is not None else None
    coordinator = SyncCoordinator(
        session, settings, user_id, now=now, bot=bot if request.notify else None
    )
    report = await coordinator.sync(services, notify=request.notify)
    if needs_reauthorization(report.results) and not usable(report.results):
        # Nothing could be synced because the token was revoked: the caller must reconnect.
        raise ReauthorizationRequiredError(
            "Google access was revoked or expired. Reconnect Google."
        )
    return report


@router.get(
    "/sync/status",
    response_model=list[SyncStateItem],
    summary="Synchronization state of every Google resource",
)
async def google_sync_status(
    user_id: UserId, session: DbSession, settings: AppSettings, now: Clock
) -> list[SyncStateItem]:
    return await SyncCoordinator(session, settings, user_id, now=now).status()

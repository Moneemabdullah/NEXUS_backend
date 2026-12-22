"""Reminders API: create, list, update, cancel, preferences.

Every route is scoped to the authenticated user and sends ``Cache-Control: no-store``.
``delivery_status`` "sent_to_telegram" means Telegram accepted the message, never that it
was read; ``delivery`` says how a scheduled reminder will actually be delivered.
"""

import uuid
from datetime import date, datetime, time
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.google_sync import NO_STORE, AppSettings, Clock, UserId
from app.core.config import Settings
from app.database.session import DbSession
from app.domain.contracts import ReminderSpec, TargetRef
from app.models import ReminderKind, ReminderOrigin, ReminderStatus
from app.reminders.service import PreferenceView, ReminderService
from app.reminders.timing import local_to_utc, resolve_local
from app.schemas.pagination import Page, PageParams, page_params
from app.schemas.reminders import (
    ReminderCreate,
    ReminderPreferenceRead,
    ReminderPreferenceUpdate,
    ReminderRead,
    ReminderUpdate,
)

router = APIRouter(prefix="/reminders", tags=["reminders"], dependencies=NO_STORE)


def _service(
    session: AsyncSession, settings: Settings, user_id: uuid.UUID, clock: Clock
) -> ReminderService:
    return ReminderService(session, settings, user_id, now=clock)


@router.post(
    "",
    response_model=ReminderRead,
    status_code=status.HTTP_201_CREATED,
    summary="Create a reminder",
    description=(
        "201 for a new reminder, 200 with `duplicate: true` when the same reminder already "
        "exists. `delivery` is `telegram_scheduled`, `automation_not_configured` (saved, but "
        "nothing will send it on time), `in_app_only` (Telegram not linked) or `google_popup`."
    ),
)
async def create_reminder(
    body: ReminderCreate,
    response: Response,
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    clock: Clock,
) -> ReminderRead:
    service = _service(session, settings, user_id, clock)
    target = TargetRef(body.target_type, body.target_id, body.occurrence_date)
    resolved = await service.resolve_target(target)
    outcome = await service.create(
        ReminderSpec(
            target=target,
            kind=body.kind or resolved.kind,
            offsets_minutes=(body.offset_minutes,) if body.offset_minutes is not None else (),
            remind_at=body.remind_at,
            title=body.title,
            recurrence_rule=body.recurrence_rule,
            origin=ReminderOrigin.USER,
        ),
        commit=True,
    )
    duplicates = frozenset(outcome.duplicates)
    if outcome.reminders[0].id in duplicates:
        response.status_code = status.HTTP_200_OK
    (view,) = await service.describe(
        outcome.reminders[:1],
        duplicates=duplicates,
        delivery=(outcome.delivery, outcome.expected_delay_minutes),
    )
    return ReminderRead.model_validate(view)


@router.get(
    "",
    response_model=Page[ReminderRead],
    summary="List reminders by time",
)
async def list_reminders(
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    clock: Clock,
    page: Annotated[PageParams, Depends(page_params)],
    reminder_status: Annotated[ReminderStatus | None, Query(alias="status")] = None,
    start: Annotated[
        datetime | date | None, Query(alias="from", description="remind_at on or after")
    ] = None,
    end: Annotated[
        datetime | date | None, Query(alias="to", description="remind_at before")
    ] = None,
    target_id: uuid.UUID | None = None,
) -> Page[ReminderRead]:
    service = _service(session, settings, user_id, clock)
    tz = await service.timezone()
    rows, total = await service.list_reminders(
        status=reminder_status,
        start=_bound(start, tz),
        end=_bound(end, tz),
        target_id=target_id,
        limit=page.limit,
        offset=page.offset,
    )
    views = await service.describe(rows)
    return Page[ReminderRead](
        items=[ReminderRead.model_validate(v) for v in views],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


def _bound(value: datetime | date | None, tz: ZoneInfo) -> datetime | None:
    """A date means local midnight; a naive datetime is local wall time."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return resolve_local(value, tz)
    return local_to_utc(value, time(0, 0), tz)


@router.get(
    "/preferences",
    response_model=list[ReminderPreferenceRead],
    summary="Reminder preferences per kind (code defaults filled in)",
)
async def get_preferences(
    user_id: UserId, session: DbSession, settings: AppSettings, clock: Clock
) -> list[ReminderPreferenceRead]:
    views = await _service(session, settings, user_id, clock).preferences()
    return [_pref_read(v) for v in views]


@router.put(
    "/preferences/{kind}",
    response_model=ReminderPreferenceRead,
    summary="Set the default offsets for one kind (existing reminders are unchanged)",
)
async def put_preference(
    kind: ReminderKind,
    body: ReminderPreferenceUpdate,
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    clock: Clock,
) -> ReminderPreferenceRead:
    view = await _service(session, settings, user_id, clock).set_preference(
        kind,
        offsets_minutes=body.offsets_minutes,
        enabled=body.enabled,
        day_offset_time=body.day_offset_time,
        commit=True,
    )
    return _pref_read(view)


def _pref_read(view: PreferenceView) -> ReminderPreferenceRead:
    return ReminderPreferenceRead(
        kind=view.kind,
        offsets_minutes=list(view.offsets_minutes),
        enabled=view.enabled,
        day_offset_time=view.day_offset_time,
        is_default=view.is_default,
        auto_created=view.auto_created,
    )


@router.get("/{reminder_id}", response_model=ReminderRead, summary="Get one reminder")
async def get_reminder(
    reminder_id: uuid.UUID,
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    clock: Clock,
) -> ReminderRead:
    service = _service(session, settings, user_id, clock)
    (view,) = await service.describe([await service.get(reminder_id)])
    return ReminderRead.model_validate(view)


@router.patch("/{reminder_id}", response_model=ReminderRead, summary="Move a scheduled reminder")
async def patch_reminder(
    reminder_id: uuid.UUID,
    body: ReminderUpdate,
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    clock: Clock,
) -> ReminderRead:
    service = _service(session, settings, user_id, clock)
    row = await service.update(
        reminder_id, offset_minutes=body.offset_minutes, remind_at=body.remind_at, commit=True
    )
    (view,) = await service.describe([row])
    return ReminderRead.model_validate(view)


@router.post(
    "/{reminder_id}/cancel",
    response_model=ReminderRead,
    summary="Cancel a scheduled reminder",
    description="409 `already_dispatched` once it was handed to Telegram (cannot be recalled).",
)
async def cancel_reminder(
    reminder_id: uuid.UUID,
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    clock: Clock,
) -> ReminderRead:
    service = _service(session, settings, user_id, clock)
    row = await service.cancel(reminder_id, commit=True)
    (view,) = await service.describe([row])
    return ReminderRead.model_validate(view)

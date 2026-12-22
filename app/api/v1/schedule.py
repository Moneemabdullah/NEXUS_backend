"""Schedule API (/schedule): the merged agenda, schedule items and class routines.

Every route is scoped to the authenticated user and sends ``Cache-Control: no-store``. The
owner may change fixed commitments here directly (the authenticated owner is acting; the
agent needs an approval for the same change). Mounted in ``app/api/v1/__init__.py``.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Body, Depends, Path, Query, Response, status
from fastapi.exceptions import RequestValidationError

from app.api.v1.google_sync import NO_STORE, AppSettings, Clock, UserId
from app.database.session import DbSession
from app.models.enums import DataSource, RoutineStatus, ScheduleItemKind, ScheduleItemStatus
from app.scheduling.agenda import MAX_AGENDA_DAYS, agenda
from app.scheduling.conflicts import user_timezone
from app.scheduling.dates import local_day_bounds
from app.scheduling.routines import list_routines
from app.scheduling.service import (
    ScheduleItemPatch,
    ScheduleItemService,
    ScheduleItemSpec,
)
from app.schemas.pagination import Page, PageParams, page_params
from app.schemas.schedule import (
    AgendaItemRead,
    AgendaRead,
    ClassRoutineRead,
    ConflictRead,
    ScheduleItemCreate,
    ScheduleItemRead,
    ScheduleItemSaveRead,
    ScheduleItemUpdate,
)

router = APIRouter(prefix="/schedule", tags=["schedule"], dependencies=NO_STORE)

AGENDA_KINDS = {k.value for k in ScheduleItemKind} | {"event", "class"}


def _invalid(field: str, message: str) -> RequestValidationError:
    return RequestValidationError(
        [{"loc": ("query", field), "msg": message, "type": "value_error"}]
    )


@router.get("/agenda", response_model=AgendaRead, summary="Merged agenda for local dates")
async def get_agenda(
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    start: Annotated[date, Query(description="First local date, YYYY-MM-DD")],
    end: Annotated[date | None, Query(description="Last local date (inclusive)")] = None,
    kinds: Annotated[list[str] | None, Query(description="Entry kinds to include")] = None,
) -> AgendaRead:
    last = end or start
    if last < start:
        raise _invalid("end", "end must not be before start")
    if (last - start).days >= MAX_AGENDA_DAYS:
        raise _invalid("end", f"The agenda may span at most {MAX_AGENDA_DAYS} days")
    if kinds and not set(kinds) <= AGENDA_KINDS:
        raise _invalid("kinds", f"kinds must be among {sorted(AGENDA_KINDS)}")
    tz = await user_timezone(session, settings, user_id)
    entries = await agenda(session, settings, user_id, start, last, kinds=kinds, tz=tz)
    items = [AgendaItemRead.of(e) for e in entries]
    return AgendaRead(start=start, end=last, timezone=tz, items=items, count=len(items))


@router.get("/items", response_model=Page[ScheduleItemRead], summary="List schedule items")
async def list_items(
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
    page: Annotated[PageParams, Depends(page_params)],
    kind: Annotated[list[ScheduleItemKind] | None, Query()] = None,
    item_status: Annotated[list[ScheduleItemStatus] | None, Query(alias="status")] = None,
    start: Annotated[date | None, Query(description="From this local date")] = None,
    end: Annotated[date | None, Query(description="Up to this local date (inclusive)")] = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
) -> Page[ScheduleItemRead]:
    tz = await user_timezone(session, settings, user_id)
    service = ScheduleItemService(session, settings, user_id, now=now)
    rows, total = await service.search(
        query=q,
        kinds=kind,
        statuses=item_status,
        start=local_day_bounds(start, tz)[0] if start else None,
        end=local_day_bounds(end, tz)[1] if end else None,
        limit=page.limit,
        offset=page.offset,
    )
    return Page[ScheduleItemRead](
        items=[ScheduleItemRead.of(r) for r in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post(
    "/items",
    response_model=ScheduleItemSaveRead,
    status_code=status.HTTP_201_CREATED,
    summary="Create a schedule item (200 with duplicate=true when it already exists)",
)
async def create_item(
    body: Annotated[ScheduleItemCreate, Body()],
    response: Response,
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
) -> ScheduleItemSaveRead:
    service = ScheduleItemService(session, settings, user_id, now=now)
    result = await service.save(
        ScheduleItemSpec(
            kind=body.kind,
            date=body.date,
            title=body.title,
            start_time=body.start_time,
            end_time=body.end_time,
            duration_minutes=body.duration_minutes,
            all_day=body.all_day,
            timezone=body.timezone,
            course_code=body.course_code,
            course_name=body.course_name,
            location=body.location,
            notes=body.notes,
            status=ScheduleItemStatus(body.status),
            source=DataSource.MANUAL,
        ),
        commit=True,
    )
    if not result.created:
        response.status_code = status.HTTP_200_OK
    return ScheduleItemSaveRead(
        item=ScheduleItemRead.of(result.item),
        created=result.created,
        duplicate=result.duplicate,
        reactivated=result.reactivated,
        conflicts=[ConflictRead.of(c) for c in result.conflicts],
        warnings=list(result.warnings),
    )


@router.get("/items/{item_id}", response_model=ScheduleItemRead, summary="One schedule item")
async def get_item(
    item_id: Annotated[uuid.UUID, Path()],
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
) -> ScheduleItemRead:
    item = await ScheduleItemService(session, settings, user_id, now=now).get(item_id)
    return ScheduleItemRead.of(item)


@router.patch("/items/{item_id}", response_model=ScheduleItemRead, summary="Change a schedule item")
async def update_item(
    item_id: Annotated[uuid.UUID, Path()],
    body: Annotated[ScheduleItemUpdate, Body()],
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
) -> ScheduleItemRead:
    service = ScheduleItemService(session, settings, user_id, now=now)
    item = await service.update(
        item_id,
        ScheduleItemPatch(
            title=body.title,
            kind=body.kind,
            date=body.date,
            start_time=body.start_time,
            end_time=body.end_time,
            duration_minutes=body.duration_minutes,
            all_day=body.all_day,
            clear_times=body.clear_times,
            timezone=body.timezone,
            course_code=body.course_code,
            course_name=body.course_name,
            location=body.location,
            notes=body.notes,
            status=ScheduleItemStatus(body.status) if body.status else None,
        ),
        allow_fixed=True,
        commit=True,
    )
    return ScheduleItemRead.of(item)


@router.get("/routines", response_model=list[ClassRoutineRead], summary="Class routines with slots")
async def get_routines(
    user_id: UserId,
    session: DbSession,
    routine_status: Annotated[list[RoutineStatus] | None, Query(alias="status")] = None,
) -> list[ClassRoutineRead]:
    routines = await list_routines(session, user_id, statuses=routine_status)
    return [ClassRoutineRead.of(r) for r in routines]

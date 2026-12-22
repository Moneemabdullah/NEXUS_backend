"""Google Classroom data synced into NEXUS: courses, assignments and announcements."""

from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Query

from app.api.v1.google_sync import NO_STORE, AppSettings, Clock, RefreshFlag, UserId, maybe_refresh
from app.database.session import DbSession
from app.integrations.google.classroom import AssignmentFilter, ClassroomService
from app.integrations.types import AnnouncementItem, AssignmentItem, CourseItem
from app.schemas.integrations import ItemList

router = APIRouter(prefix="/classroom", tags=["classroom"], dependencies=NO_STORE)

CourseId = Annotated[
    str | None,
    Query(min_length=1, max_length=255, description="Classroom course id (external id)"),
]


@router.get("/courses", response_model=ItemList[CourseItem], summary="Stored Classroom courses")
async def list_courses(
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
    include_archived: Annotated[bool, Query()] = False,
    refresh: RefreshFlag = False,
) -> ItemList[CourseItem]:
    source_status = await maybe_refresh(refresh, session, settings, user_id, now, "classroom")
    items = await ClassroomService(session, settings, user_id, now=now).courses(
        include_archived=include_archived
    )
    return ItemList[CourseItem].of(items, source_status)


@router.get(
    "/assignments",
    response_model=ItemList[AssignmentItem],
    summary="Stored coursework with due dates and own submission state",
    description=(
        "`status`: `all`, `upcoming`, `overdue`, `no_due_date` or `turned_in`. A null `due_at` "
        "means the teacher set no due date."
    ),
)
async def list_assignments(
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
    assignment_status: Annotated[AssignmentFilter, Query(alias="status")] = "all",
    course_id: CourseId = None,
    refresh: RefreshFlag = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> ItemList[AssignmentItem]:
    source_status = await maybe_refresh(refresh, session, settings, user_id, now, "classroom")
    items = await ClassroomService(session, settings, user_id, now=now).assignments(
        status=assignment_status, course_external_id=course_id, limit=limit
    )
    return ItemList[AssignmentItem].of(items, source_status)


@router.get(
    "/announcements",
    response_model=ItemList[AnnouncementItem],
    summary="Stored announcements of the last `days` days, newest first",
)
async def list_announcements(
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
    days: Annotated[int, Query(ge=1, le=60)] = 14,
    course_id: CourseId = None,
    refresh: RefreshFlag = False,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> ItemList[AnnouncementItem]:
    source_status = await maybe_refresh(refresh, session, settings, user_id, now, "classroom")
    items = await ClassroomService(session, settings, user_id, now=now).announcements(
        since=now() - timedelta(days=days), course_external_id=course_id, limit=limit
    )
    return ItemList[AnnouncementItem].of(items, source_status)

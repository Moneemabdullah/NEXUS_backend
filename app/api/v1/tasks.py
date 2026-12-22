"""Tasks API: create (idempotent), list, upcoming, overdue, update, complete, progress,
dependencies, breakdown and carry-over of unfinished plan work.

Every route is owner-scoped through ``TaskService`` (another user's task is a 404) and sends
``Cache-Control: no-store``. Mutations commit.
"""

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Query, Response, status

from app.api.v1.google_sync import NO_STORE, AppSettings, Clock, UserId
from app.core.errors import NotFoundError
from app.database.session import DbSession
from app.domain.contracts import StepSpec
from app.domain.contracts import TaskCreate as TaskCreateSpec
from app.models import DataSource, Task, TaskCategory, TaskKind, TaskStatus
from app.planning.service import PlanningService
from app.schemas.integrations import ItemList
from app.schemas.pagination import Page, PageParams, page_params
from app.schemas.planning import PlanWarningRead
from app.schemas.tasks import (
    BreakdownRequest,
    CarryOverRead,
    CarryOverRequest,
    DependencyCreate,
    DependencyRead,
    TaskCreate,
    TaskCreated,
    TaskDetail,
    TaskProgress,
    TaskRead,
    TaskUpdate,
)
from app.tasks.service import TaskService
from app.utils.time import ensure_aware

router = APIRouter(prefix="/tasks", tags=["tasks"], dependencies=NO_STORE)

_NULLABLE = frozenset({"description", "due_at", "estimated_minutes", "category", "not_before"})


def _service(
    session: DbSession, settings: AppSettings, user_id: UserId, clock: Clock
) -> TaskService:
    return TaskService(session, settings, user_id, now=clock)


Service = Annotated[TaskService, Depends(_service)]


def _aware(value: datetime | None) -> datetime | None:
    return ensure_aware(value) if value is not None else None


async def _read(service: TaskService, task: Task) -> dict[str, Any]:
    remaining, assumed = TaskService.remaining_minutes(task, await service.prefs())
    return {
        "id": task.id,
        "title": task.title,
        "description": task.description,
        "status": task.status,
        "priority": task.priority,
        "kind": task.kind,
        "category": task.category,
        "source": task.source,
        "due_at": _aware(task.due_at),
        "original_due_at": _aware(task.original_due_at),
        "overdue": service.is_overdue(task),
        "not_before": _aware(task.not_before),
        "estimated_minutes": task.estimated_minutes,
        "progress_percent": task.progress_percent,
        "spent_minutes": task.spent_minutes,
        "remaining_minutes": remaining,
        "estimate_assumed": assumed,
        "project_id": task.project_id,
        "parent_task_id": task.parent_task_id,
        "schedule_item_id": task.schedule_item_id,
        "external_record_id": task.external_record_id,
        "is_template": task.is_template,
        "recurrence_rule": task.recurrence_rule,
        "recurrence_parent_id": task.recurrence_parent_id,
        "occurrence_date": task.occurrence_date,
        "reschedule_count": task.reschedule_count,
        "completed_at": _aware(task.completed_at),
        "created_at": _aware(task.created_at),
        "updated_at": _aware(task.updated_at),
    }


async def _task_read(service: TaskService, task: Task) -> TaskRead:
    return TaskRead.model_validate(await _read(service, task))


@router.post(
    "",
    response_model=TaskCreated,
    status_code=status.HTTP_201_CREATED,
    summary="Create a task (200 with duplicate=true when it already exists)",
)
async def create_task(body: TaskCreate, service: Service, response: Response) -> TaskCreated:
    outcome = await service.create(
        TaskCreateSpec(
            title=body.title,
            description=body.description,
            kind=body.kind,
            category=body.category,
            priority=body.priority,
            due_at=body.due_at,
            estimated_minutes=body.estimated_minutes,
            not_before=body.not_before,
            project_id=body.project_id,
            parent_task_id=body.parent_task_id,
            schedule_item_id=body.schedule_item_id,
            external_record_id=body.external_record_id,
            recurrence_rule=body.recurrence_rule,
            depends_on=tuple(body.depends_on),
            source=DataSource.MANUAL,
        ),
        commit=True,
    )
    if not outcome.created:
        response.status_code = status.HTTP_200_OK
    data = await _read(service, outcome.task)
    return TaskCreated.model_validate({**data, "duplicate": not outcome.created})


@router.get("", response_model=Page[TaskRead], summary="List tasks, soonest due first")
async def list_tasks(
    service: Service,
    page: Annotated[PageParams, Depends(page_params)],
    task_status: Annotated[TaskStatus | None, Query(alias="status")] = None,
    kind: Annotated[TaskKind | None, Query()] = None,
    category: Annotated[TaskCategory | None, Query()] = None,
    pending: Annotated[bool, Query(description="Only unfinished tasks")] = False,
) -> Page[TaskRead]:
    tasks, total = await service.list_page(
        status=task_status,
        pending=pending,
        kind=kind,
        category=category,
        limit=page.limit,
        offset=page.offset,
    )
    return Page[TaskRead](
        items=[await _task_read(service, t) for t in tasks],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/upcoming", response_model=ItemList[TaskRead], summary="Unfinished tasks due soon")
async def upcoming_tasks(
    service: Service, days: Annotated[int, Query(ge=1, le=30)] = 7
) -> ItemList[TaskRead]:
    tasks = await service.upcoming(days, limit=100)
    return ItemList[TaskRead].of([await _task_read(service, t) for t in tasks])


@router.get("/overdue", response_model=ItemList[TaskRead], summary="Unfinished tasks past due")
async def overdue_tasks(service: Service) -> ItemList[TaskRead]:
    tasks = await service.overdue(limit=100)
    return ItemList[TaskRead].of([await _task_read(service, t) for t in tasks])


@router.post(
    "/reschedule-unfinished",
    response_model=CarryOverRead,
    summary="Carry unfinished plan blocks over (planning service)",
)
async def reschedule_unfinished(
    service: Service,
    body: Annotated[CarryOverRequest, Body()] = CarryOverRequest(),  # noqa: B008
) -> CarryOverRead:
    """Delegates to ``PlanningService.carry_over_unfinished``: due dates never change; only
    plan blocks move and carried tasks are re-planned."""
    planning = PlanningService(service.session, service.settings, service.user_id, now=service.now)
    from_day = body.from_date or await service.today()
    result = await planning.carry_over_unfinished(from_day, body.to)
    await service.session.commit()
    plan = result.plan
    return CarryOverRead(
        from_date=result.from_date,
        to=body.to,
        carried_block_ids=list(result.carried_block_ids),
        task_ids=list(result.task_ids),
        plan_changed=plan.changed if plan is not None else None,
        plan_ids=list(plan.plan_ids) if plan is not None else [],
        warnings=[
            PlanWarningRead(code=w.code, date=w.date, task_id=w.task_id, detail=dict(w.detail))
            for w in (plan.result.warnings if plan is not None else ())
        ],
    )


@router.get("/{task_id}", response_model=TaskDetail, summary="One task with links")
async def get_task(task_id: uuid.UUID, service: Service) -> TaskDetail:
    task = await service.get(task_id)
    data = await _read(service, task)
    deps = await service.dependencies(task_id)
    subtasks = [await _read(service, t) for t in await service.subtasks(task_id)]
    return TaskDetail.model_validate(
        {**data, "depends_on": [d.depends_on_task_id for d in deps], "subtasks": subtasks}
    )


@router.patch("/{task_id}", response_model=TaskRead, summary="Update a task")
async def update_task(task_id: uuid.UUID, body: TaskUpdate, service: Service) -> TaskRead:
    patch: dict[str, Any] = {}
    for name in body.model_fields_set - {"status"}:
        value = getattr(body, name)
        if value is None and name not in _NULLABLE:
            continue
        patch[name] = value
    task = await service.get(task_id)
    if patch:
        task = await service.update(task_id, commit=body.status is None, **patch)
    if body.status is not None:
        task = await service.set_status(task_id, body.status, commit=True)
    return await _task_read(service, task)


@router.post("/{task_id}/complete", response_model=TaskRead, summary="Mark a task done")
async def complete_task(task_id: uuid.UUID, service: Service) -> TaskRead:
    task = await service.set_status(task_id, TaskStatus.DONE, commit=True)
    return await _task_read(service, task)


@router.post("/{task_id}/progress", response_model=TaskRead, summary="Record partial progress")
async def task_progress(task_id: uuid.UUID, body: TaskProgress, service: Service) -> TaskRead:
    task = await service.record_progress(
        task_id,
        progress_percent=body.progress_percent,
        spent_minutes_delta=body.spent_minutes_delta,
        commit=True,
    )
    return await _task_read(service, task)


@router.post(
    "/{task_id}/dependencies",
    response_model=DependencyRead,
    status_code=status.HTTP_201_CREATED,
    summary="Make the task wait for another (409 on a cycle)",
)
async def add_dependency(
    task_id: uuid.UUID, body: DependencyCreate, service: Service, response: Response
) -> DependencyRead:
    view, created = await service.add_dependency(task_id, body.depends_on_task_id, commit=True)
    if not created:
        response.status_code = status.HTTP_200_OK
    return DependencyRead(
        task_id=view.task_id, depends_on_task_id=view.depends_on_task_id, created=created
    )


@router.delete(
    "/{task_id}/dependencies/{depends_on_task_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a dependency (by the prerequisite's task id)",
)
async def remove_dependency(
    task_id: uuid.UUID, depends_on_task_id: uuid.UUID, service: Service
) -> Response:
    removed = await service.remove_dependency(task_id, depends_on_task_id, commit=True)
    if not removed:
        raise NotFoundError("Dependency not found.")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{task_id}/breakdown",
    response_model=list[TaskRead],
    status_code=status.HTTP_201_CREATED,
    summary="Split a task into subtasks",
)
async def break_down(
    task_id: uuid.UUID, body: BreakdownRequest, service: Service
) -> list[TaskRead]:
    subtasks = await service.break_down(
        task_id,
        [StepSpec(s.title, s.estimated_minutes) for s in body.steps],
        sequential=body.sequential,
        commit=True,
    )
    return [await _task_read(service, t) for t in subtasks]

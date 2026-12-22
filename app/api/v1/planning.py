"""Planning API (PLAN6 H.2): preferences, daily/weekly plans, blocks, workload.

Every route is the authenticated owner's own data (``CurrentUser``) and ``no-store``.
Dates are local calendar dates in the user's timezone; ``*_at`` fields are UTC instants.
"""

import uuid
from datetime import date, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Body, Query, status
from sqlalchemy import select

from app.api.v1.google_sync import NO_STORE, AppSettings, Clock, UserId
from app.core.config import Settings
from app.database.session import DbSession
from app.domain.contracts import DayLoad, PlanOutcome, PlanWarning, Unscheduled
from app.integrations.context.deadlines import user_timezone
from app.models import Schedule, Task
from app.models.planning import PlanBlock
from app.planning.engine import aware, zone_of
from app.planning.preferences import get_row, load_prefs, prefs_payload, update_prefs
from app.planning.service import DailyPlanView, PlanningError, PlanningService
from app.schemas.planning import (
    BlockExplanationRead,
    BlockPatch,
    BlockRead,
    CommitmentRead,
    DailyPlanRead,
    DayLoadRead,
    PlanGenerateRequest,
    PlanGenerateResponse,
    PlanningPreferencesRead,
    PlanningPreferencesUpdate,
    PlanRegenerateRequest,
    PlanWarningRead,
    ReasonRead,
    UnscheduledRead,
    WeeklyPlanRead,
)

router = APIRouter(prefix="/planning", tags=["planning"], dependencies=NO_STORE)

MAX_RANGE_DAYS = 14

DaysQuery = Annotated[int, Query(ge=1, le=MAX_RANGE_DAYS, description="Number of days")]
StartQuery = Annotated[
    date | None, Query(description="First local date (YYYY-MM-DD); default today")
]


def _service(
    session: DbSession, settings: Settings, user_id: uuid.UUID, now: Clock
) -> PlanningService:
    return PlanningService(session, settings, user_id, now=now)


def _hhmm(value: datetime, tz_name: str) -> str:
    return aware(value).astimezone(zone_of(tz_name)).strftime("%H:%M")


def _block_read(
    block: PlanBlock, plan_date: date, titles: dict[uuid.UUID, str], tz_name: str
) -> BlockRead:
    return BlockRead(
        id=block.id,
        plan_date=plan_date,
        kind=block.kind,
        status=block.status,
        source=block.source,
        task_id=block.task_id,
        task_title=titles.get(block.task_id) if block.task_id else None,
        starts_at=aware(block.starts_at),
        ends_at=aware(block.ends_at),
        start_local=_hhmm(block.starts_at, tz_name),
        end_local=_hhmm(block.ends_at, tz_name),
        planned_minutes=block.planned_minutes,
        position=block.position,
        pinned=block.pinned,
        reason_codes=list(block.reason_codes or []),
        explanation=block.explanation,
        moved_from_starts_at=aware(block.moved_from_starts_at)
        if block.moved_from_starts_at
        else None,
        move_count=block.move_count,
        actual_minutes=block.actual_minutes,
        completed_at=aware(block.completed_at) if block.completed_at else None,
    )


def _warning_read(raw: Any) -> PlanWarningRead | None:
    if isinstance(raw, PlanWarning):
        return PlanWarningRead(
            code=raw.code, date=raw.date, task_id=raw.task_id, detail=dict(raw.detail)
        )
    if isinstance(raw, dict):
        try:
            return PlanWarningRead.model_validate(raw)
        except ValueError:
            return None
    return None


def _day_read(view: DailyPlanView) -> DailyPlanRead:
    plan = view.plan
    titles = dict(view.titles)
    unscheduled: list[UnscheduledRead] = []
    for raw in view.unscheduled:
        try:
            item = UnscheduledRead.model_validate(raw)
        except ValueError:
            continue
        unscheduled.append(item.model_copy(update={"task_title": titles.get(item.task_id)}))
    return DailyPlanRead(
        date=view.date,
        timezone=view.timezone,
        exists=plan is not None and plan.generated_at is not None,
        status=plan.status if plan is not None else None,
        revision=plan.revision if plan is not None else 0,
        generated_at=aware(plan.generated_at) if plan is not None and plan.generated_at else None,
        needs_regeneration=bool(plan.needs_regeneration) if plan is not None else False,
        capacity_minutes=plan.capacity_minutes if plan is not None else None,
        planned_minutes=plan.planned_minutes if plan is not None else None,
        overload_minutes=plan.overload_minutes if plan is not None else 0,
        capacity_override_minutes=plan.capacity_override_minutes if plan is not None else None,
        blocks=[_block_read(b, view.date, titles, view.timezone) for b in view.blocks],
        commitments=[
            CommitmentRead(
                kind=iv.kind,
                starts_at=iv.start,
                ends_at=iv.end,
                start_local=_hhmm(iv.start, view.timezone),
                end_local=_hhmm(iv.end, view.timezone),
                ref_type=iv.ref_type,
                ref_id=iv.ref_id,
                label=iv.label,
            )
            for iv in view.commitments
        ],
        warnings=[w for raw in view.warnings if (w := _warning_read(raw)) is not None],
        unscheduled=unscheduled,
    )


def _load_read(load: DayLoad) -> DayLoadRead:
    return DayLoadRead(
        date=load.date,
        free_minutes=load.free_minutes,
        capacity_minutes=load.capacity_minutes,
        fixed_minutes=load.fixed_minutes,
        planned_minutes=load.planned_minutes,
        demand_due_minutes=load.demand_due_minutes,
        overload_minutes=load.overload_minutes,
    )


async def _titles(
    session: DbSession, user_id: uuid.UUID, ids: list[uuid.UUID]
) -> dict[uuid.UUID, str]:
    if not ids:
        return {}
    rows = await session.execute(
        select(Task.id, Task.title).where(Task.user_id == user_id, Task.id.in_(ids))
    )
    return {tid: title for tid, title in rows.all()}


def _unscheduled_read(u: Unscheduled, titles: dict[uuid.UUID, str]) -> UnscheduledRead:
    return UnscheduledRead(
        task_id=u.task_id, task_title=titles.get(u.task_id), minutes=u.minutes, reason=u.reason
    )


# --- preferences -----------------------------------------------------------------------------


async def _prefs_read(
    session: DbSession, settings: Settings, user_id: uuid.UUID
) -> PlanningPreferencesRead:
    prefs = await load_prefs(session, settings, user_id)
    stored = await get_row(session, user_id) is not None
    tz_name = await user_timezone(session, settings, user_id)
    return PlanningPreferencesRead.model_validate(
        {**prefs_payload(prefs), "stored": stored, "timezone": tz_name}
    )


@router.get(
    "/preferences",
    response_model=PlanningPreferencesRead,
    summary="Planning preferences (stored, or the defaults)",
)
async def get_preferences(
    user_id: UserId, session: DbSession, settings: AppSettings
) -> PlanningPreferencesRead:
    return await _prefs_read(session, settings, user_id)


@router.put(
    "/preferences",
    response_model=PlanningPreferencesRead,
    summary="Update planning preferences",
    description=(
        "Only the fields given change. `revision` must be the one last read; a stale "
        "revision gives 409 `revision_conflict`. Plans from today are marked for "
        "regeneration."
    ),
)
async def put_preferences(
    body: PlanningPreferencesUpdate,
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
) -> PlanningPreferencesRead:
    await update_prefs(session, user_id, body, body.revision, now=now())
    await session.commit()
    return await _prefs_read(session, settings, user_id)


# --- plans -----------------------------------------------------------------------------------


async def _generate_response(
    service: PlanningService,
    session: DbSession,
    user_id: uuid.UUID,
    outcome: PlanOutcome,
) -> PlanGenerateResponse:
    result = outcome.result
    views = [await service.get_day(d) for d in result.days]
    ids = [u.task_id for u in result.unscheduled]
    titles = await _titles(session, user_id, ids)
    return PlanGenerateResponse(
        changed=outcome.changed,
        days=[_day_read(v) for v in views],
        warnings=[w for raw in result.warnings if (w := _warning_read(raw)) is not None],
        unscheduled=[_unscheduled_read(u, titles) for u in result.unscheduled],
        requires_confirmation=[
            w for raw in result.requires_confirmation if (w := _warning_read(raw)) is not None
        ],
    )


@router.post(
    "/plans/generate",
    response_model=PlanGenerateResponse,
    summary="Generate (or update) the plan for one or more days",
    description=(
        "Deterministic: identical inputs give the same plan and write nothing. Blocks only "
        "move when something changed, unless `force_reshuffle`. Past days are never "
        "regenerated."
    ),
)
async def generate(
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
    body: Annotated[PlanGenerateRequest | None, Body()] = None,
) -> PlanGenerateResponse:
    request = body or PlanGenerateRequest()
    service = _service(session, settings, user_id, now)
    outcome = await service.generate(
        request.start_date,
        request.days,
        force_reshuffle=request.force_reshuffle,
        trigger="api",
        commit=True,
    )
    return await _generate_response(service, session, user_id, outcome)


@router.get(
    "/plans",
    response_model=WeeklyPlanRead,
    summary="Plans for a range of days plus the per-day workload",
)
async def get_plans(
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
    start_date: StartQuery = None,
    days: DaysQuery = 7,
) -> WeeklyPlanRead:
    service = _service(session, settings, user_id, now)
    start = start_date or await service.today()
    views = await service.get_range(start, days)
    first = max(start, await service.today())
    last = start + timedelta(days=days - 1)
    loads = await service.workload(first, (last - first).days + 1) if last >= first else []
    return WeeklyPlanRead(
        days=[_day_read(v) for v in views], workload=[_load_read(x) for x in loads]
    )


@router.get("/plans/{plan_date}", response_model=DailyPlanRead, summary="One day's plan")
async def get_plan(
    plan_date: date, user_id: UserId, session: DbSession, settings: AppSettings, now: Clock
) -> DailyPlanRead:
    view = await _service(session, settings, user_id, now).get_day(plan_date)
    return _day_read(view)


@router.post(
    "/plans/{plan_date}/regenerate",
    response_model=DailyPlanRead,
    summary="Regenerate one day's plan",
)
async def regenerate(
    plan_date: date,
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
    body: Annotated[PlanRegenerateRequest | None, Body()] = None,
) -> DailyPlanRead:
    service = _service(session, settings, user_id, now)
    if plan_date < await service.today():
        raise PlanningError("Past days are never regenerated.")
    await service.generate(
        plan_date,
        1,
        force_reshuffle=(body or PlanRegenerateRequest()).force_reshuffle,
        trigger="api",
        commit=True,
    )
    return _day_read(await service.get_day(plan_date))


# --- blocks ----------------------------------------------------------------------------------


@router.patch(
    "/blocks/{block_id}",
    response_model=BlockRead,
    summary="Change a block's status, pin, or time",
    description=(
        "A new time (`starts_at` + `ends_at`, same duration) pins the block; overlapping a "
        "commitment or another block gives 422 `block_conflict` with the items in `details`."
    ),
)
async def patch_block(
    block_id: uuid.UUID,
    body: BlockPatch,
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
) -> BlockRead:
    service = _service(session, settings, user_id, now)
    row: PlanBlock | None = None
    if body.starts_at is not None and body.ends_at is not None:
        row = await service.get_block(block_id)
        duration = aware(row.ends_at) - aware(row.starts_at)
        if body.ends_at - body.starts_at != duration:
            raise PlanningError("A moved block keeps its duration (change both times equally).")
        row = await service.move_block(block_id, to="exact", starts_at=body.starts_at)
    if body.pinned is not None:
        row = await service.pin_block(block_id, body.pinned)
    if body.status is not None:
        row = await service.set_block_status(
            block_id, body.status, actual_minutes=body.actual_minutes
        )
    if row is None:
        row = await service.get_block(block_id)
    await session.commit()
    plan = await session.get(Schedule, row.plan_id)
    plan_date = plan.plan_date if plan is not None else await service.today()
    tz_name, _ = await service.zone()
    titles = await _titles(session, user_id, [row.task_id] if row.task_id else [])
    return _block_read(row, plan_date, titles, tz_name)


@router.get(
    "/blocks/{block_id}/explanation",
    response_model=BlockExplanationRead,
    summary="Why a block is where it is",
)
async def explain(
    block_id: uuid.UUID, user_id: UserId, session: DbSession, settings: AppSettings, now: Clock
) -> BlockExplanationRead:
    reasons = await _service(session, settings, user_id, now).explain_block(block_id)
    return BlockExplanationRead(
        block_id=block_id, reasons=[ReasonRead(code=c, text=t) for c, t in reasons]
    )


@router.get(
    "/workload",
    response_model=list[DayLoadRead],
    status_code=status.HTTP_200_OK,
    summary="Per-day load over a range",
)
async def workload(
    user_id: UserId,
    session: DbSession,
    settings: AppSettings,
    now: Clock,
    start_date: StartQuery = None,
    days: DaysQuery = 7,
) -> list[DayLoadRead]:
    service = _service(session, settings, user_id, now)
    start = max(start_date or await service.today(), await service.today())
    return [_load_read(x) for x in await service.workload(start, days)]

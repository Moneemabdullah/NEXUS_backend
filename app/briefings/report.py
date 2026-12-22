"""The daily report (PLAN6 F.4): a deterministic, persistent summary of one local day.

``generate_report`` upserts the single ``daily_reports`` row of (user, day):

* planned / completed / partial / incomplete work, by plan block and by task due that day;
* minutes by task category (time allocation of completed and partial blocks);
* upcoming deadlines over the next 7 days (pending tasks, open extracted deadlines, exams);
* significant changes (``external_changes`` observed that day with importance >= normal);
* recommendation codes: ``overloaded_tomorrow``, ``carried_over_<n>``, ``moved_3_times``,
  ``overdue_<n>``, ``no_estimates_<n>``.

Idempotent per day: re-generating with unchanged data writes nothing; any change bumps
``revision``. ``status`` is ``final`` once generated after the local day ended.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.briefings.common import aware, clean_text, day_bounds, user_zone
from app.core.config import Settings
from app.domain.contracts import (
    MAX_REPORT_TITLE,
    ReportChangeJSON,
    ReportContent,
    ReportDeadlineJSON,
    ReportItemJSON,
)
from app.models import (
    IMPORTANCE_ORDER,
    ChangeImportance,
    DailyReport,
    DailyReportStatus,
    DeadlineStatus,
    DeadlineVerification,
    ExternalChange,
    ExtractedDeadline,
    PlanBlock,
    PlanBlockKind,
    PlanBlockStatus,
    Schedule,
    ScheduleItem,
    ScheduleItemKind,
    ScheduleItemStatus,
    Task,
    TaskStatus,
)
from app.models.enums import PENDING_TASK_STATUSES

INCOMPLETE_BLOCK_STATUSES = (
    PlanBlockStatus.PROPOSED,
    PlanBlockStatus.CONFIRMED,
    PlanBlockStatus.IN_PROGRESS,
    PlanBlockStatus.SKIPPED,
)
UPCOMING_DAYS = 7
MAX_LIST = 50
MAX_DEADLINES = 20
MOVED_TOO_OFTEN = 3


@dataclass(frozen=True, slots=True)
class ReportData:
    content: ReportContent
    plan_id: uuid.UUID | None
    planned_minutes: int
    completed_minutes: int
    planned_count: int
    completed_count: int
    partial_count: int
    incomplete_count: int


def _title(value: str | None) -> str:
    return clean_text(value, MAX_REPORT_TITLE) or "(untitled)"


async def compute_report(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    day: date,
    *,
    now: datetime,
) -> ReportData:
    """The report content of local ``day`` (read-only)."""
    _tz, zone = await user_zone(session, settings, user_id)
    start, end = day_bounds(day, zone)
    plan = await session.scalar(
        select(Schedule).where(Schedule.user_id == user_id, Schedule.plan_date == day)
    )
    planned: list[ReportItemJSON] = []
    completed: list[ReportItemJSON] = []
    partial: list[ReportItemJSON] = []
    incomplete: list[ReportItemJSON] = []
    by_category: dict[str, int] = {}
    seen_tasks: set[uuid.UUID] = set()
    planned_minutes = completed_minutes = 0
    if plan is not None:
        rows = await session.execute(
            select(PlanBlock, Task)
            .join(Task, Task.id == PlanBlock.task_id)
            .where(
                PlanBlock.plan_id == plan.id,
                PlanBlock.user_id == user_id,
                PlanBlock.kind == PlanBlockKind.TASK,
                PlanBlock.status.notin_((PlanBlockStatus.MOVED, PlanBlockStatus.CANCELLED)),
            )
            .order_by(PlanBlock.starts_at, PlanBlock.position, PlanBlock.id)
            .limit(MAX_LIST)
        )
        for block, task in rows.all():
            seen_tasks.add(task.id)
            item = ReportItemJSON(
                ref_kind="plan_block",
                id=block.id,
                title=_title(task.title),
                minutes=max(0, block.planned_minutes),
            )
            planned.append(item)
            planned_minutes += item.minutes
            category = task.category.value if task.category is not None else "uncategorized"
            if block.status is PlanBlockStatus.DONE or task.status is TaskStatus.DONE:
                spent = block.actual_minutes if block.actual_minutes is not None else item.minutes
                completed.append(item.model_copy(update={"minutes": max(0, spent)}))
                completed_minutes += max(0, spent)
                by_category[category] = by_category.get(category, 0) + max(0, spent)
            elif block.status is PlanBlockStatus.PARTIAL:
                spent = max(0, block.actual_minutes or 0)
                partial.append(item.model_copy(update={"minutes": spent}))
                completed_minutes += spent
                if spent:
                    by_category[category] = by_category.get(category, 0) + spent
            elif block.status is PlanBlockStatus.SKIPPED or (
                block.status in INCOMPLETE_BLOCK_STATUSES and aware(block.ends_at) <= now
            ):
                incomplete.append(item)

    # Tasks due that day or completed that day without a block.
    task_rows = await session.scalars(
        select(Task)
        .where(
            Task.user_id == user_id,
            Task.is_template.is_(False),
            (
                (Task.due_at >= start) & (Task.due_at < end)
                | (Task.completed_at >= start) & (Task.completed_at < end)
            ),
        )
        .order_by(Task.due_at, Task.created_at, Task.id)
        .limit(MAX_LIST)
    )
    for task in task_rows.all():
        if task.id in seen_tasks:
            continue
        item = ReportItemJSON(ref_kind="task", id=task.id, title=_title(task.title), minutes=0)
        done_today = (
            task.status is TaskStatus.DONE
            and task.completed_at is not None
            and start <= aware(task.completed_at) < end
        )
        if done_today:
            completed.append(item)
        elif task.status in PENDING_TASK_STATUSES and task.due_at is not None:
            due = aware(task.due_at)
            if start <= due < end:
                planned.append(item)
                if due <= now:
                    incomplete.append(item)

    upcoming = await _upcoming(session, user_id, end)
    changes = await _changes(session, user_id, start, end)
    planned_tasks = seen_tasks | {i.id for i in planned if i.ref_kind == "task"}
    recommendations = await _recommendations(session, user_id, day, end, now, planned_tasks, plan)
    content = ReportContent(
        planned=planned,
        completed=completed,
        partial=partial,
        incomplete=incomplete,
        minutes_by_category=dict(sorted(by_category.items())),
        upcoming_deadlines=upcoming,
        changes=changes,
        recommendations=recommendations,
    )
    return ReportData(
        content=content,
        plan_id=plan.id if plan is not None else None,
        planned_minutes=planned_minutes,
        completed_minutes=completed_minutes,
        planned_count=len(planned),
        completed_count=len(completed),
        partial_count=len(partial),
        incomplete_count=len(incomplete),
    )


async def _upcoming(
    session: AsyncSession, user_id: uuid.UUID, after: datetime
) -> list[ReportDeadlineJSON]:
    until = after + timedelta(days=UPCOMING_DAYS)
    items: list[ReportDeadlineJSON] = []
    tasks = await session.scalars(
        select(Task)
        .where(
            Task.user_id == user_id,
            Task.status.in_(PENDING_TASK_STATUSES),
            Task.is_template.is_(False),
            Task.due_at >= after,
            Task.due_at < until,
        )
        .order_by(Task.due_at, Task.id)
        .limit(MAX_DEADLINES)
    )
    linked_records: set[uuid.UUID] = set()
    for task in tasks.all():
        if task.due_at is None:
            continue
        if task.external_record_id is not None:
            linked_records.add(task.external_record_id)
        items.append(
            ReportDeadlineJSON(
                ref_kind="task", id=task.id, title=_title(task.title), due_at=aware(task.due_at)
            )
        )
    deadlines = await session.scalars(
        select(ExtractedDeadline)
        .where(
            ExtractedDeadline.user_id == user_id,
            ExtractedDeadline.status.in_((DeadlineStatus.OPEN, DeadlineStatus.CONFIRMED)),
            ExtractedDeadline.due_at >= after,
            ExtractedDeadline.due_at < until,
        )
        .order_by(ExtractedDeadline.due_at, ExtractedDeadline.id)
        .limit(MAX_DEADLINES)
    )
    for deadline in deadlines.all():
        if (
            deadline.external_record_id is not None
            and deadline.external_record_id in linked_records
        ):
            continue  # already listed as its assignment task
        items.append(
            ReportDeadlineJSON(
                ref_kind="deadline",
                id=deadline.id,
                title=_title(deadline.title),
                due_at=aware(deadline.due_at),
                verified=deadline.verification is DeadlineVerification.VERIFIED
                or deadline.status is DeadlineStatus.CONFIRMED,
            )
        )
    exams = await session.scalars(
        select(ScheduleItem)
        .where(
            ScheduleItem.user_id == user_id,
            ScheduleItem.kind == ScheduleItemKind.EXAM,
            ScheduleItem.status.in_((ScheduleItemStatus.TENTATIVE, ScheduleItemStatus.CONFIRMED)),
            ScheduleItem.starts_at >= after,
            ScheduleItem.starts_at < until,
        )
        .order_by(ScheduleItem.starts_at, ScheduleItem.id)
        .limit(MAX_DEADLINES)
    )
    for exam in exams.all():
        items.append(
            ReportDeadlineJSON(
                ref_kind="schedule_item",
                id=exam.id,
                title=_title(exam.title),
                due_at=aware(exam.starts_at),
                verified=exam.status is ScheduleItemStatus.CONFIRMED,
            )
        )
    items.sort(key=lambda d: (d.due_at, str(d.id)))
    return items[:MAX_DEADLINES]


async def _changes(
    session: AsyncSession, user_id: uuid.UUID, start: datetime, end: datetime
) -> list[ReportChangeJSON]:
    floor = IMPORTANCE_ORDER[ChangeImportance.NORMAL]
    allowed = [i for i, rank in IMPORTANCE_ORDER.items() if rank >= floor]
    rows = await session.scalars(
        select(ExternalChange)
        .where(
            ExternalChange.user_id == user_id,
            ExternalChange.observed_at >= start,
            ExternalChange.observed_at < end,
            ExternalChange.importance.in_(allowed),
        )
        .order_by(ExternalChange.observed_at, ExternalChange.id)
        .limit(MAX_LIST)
    )
    return [
        ReportChangeJSON(id=c.id, kind=c.change_kind, importance=c.importance) for c in rows.all()
    ]


async def _recommendations(
    session: AsyncSession,
    user_id: uuid.UUID,
    day: date,
    end: datetime,
    now: datetime,
    planned_tasks: set[uuid.UUID],
    plan: Schedule | None,
) -> list[str]:
    codes: list[str] = []
    tomorrow = await session.scalar(
        select(Schedule).where(
            Schedule.user_id == user_id, Schedule.plan_date == day + timedelta(days=1)
        )
    )
    if tomorrow is not None and (tomorrow.overload_minutes or 0) > 0:
        codes.append("overloaded_tomorrow")
    if plan is not None:
        moved = await session.scalars(
            select(PlanBlock.task_id).where(
                PlanBlock.plan_id == plan.id,
                PlanBlock.kind == PlanBlockKind.TASK,
                PlanBlock.status == PlanBlockStatus.MOVED,
            )
        )
        carried = {t for t in moved.all() if t is not None}
        if carried:
            codes.append(f"carried_over_{len(carried)}")
    pending = (
        await session.scalars(
            select(Task).where(
                Task.user_id == user_id,
                Task.status.in_(PENDING_TASK_STATUSES),
                Task.is_template.is_(False),
            )
        )
    ).all()
    if any((t.reschedule_count or 0) >= MOVED_TOO_OFTEN for t in pending):
        codes.append("moved_3_times")
    cutoff = min(now, end)
    overdue = sum(1 for t in pending if t.due_at is not None and aware(t.due_at) < cutoff)
    if overdue:
        codes.append(f"overdue_{overdue}")
    no_estimates = sum(
        1
        for t in pending
        if t.estimated_minutes is None and (t.due_at is not None or t.id in planned_tasks)
    )
    if no_estimates:
        codes.append(f"no_estimates_{no_estimates}")
    return codes


def _row_values(data: ReportData, status: DailyReportStatus, tz: str) -> dict[str, Any]:
    return {
        "plan_id": data.plan_id,
        "status": status,
        "timezone": tz,
        "planned_minutes": data.planned_minutes,
        "completed_minutes": data.completed_minutes,
        "planned_count": data.planned_count,
        "completed_count": data.completed_count,
        "partial_count": data.partial_count,
        "incomplete_count": data.incomplete_count,
        "content": data.content.model_dump(mode="json"),
    }


async def generate_report(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    day: date,
    *,
    now: datetime,
    commit: bool = True,
) -> DailyReport:
    """Upsert the report of ``day``: one row per (user, day); unchanged data writes nothing,
    otherwise ``revision`` increases. A ``final`` report never goes back to ``draft``."""
    tz, zone = await user_zone(session, settings, user_id)
    _start, end = day_bounds(day, zone)
    data = await compute_report(session, settings, user_id, day, now=now)
    status = DailyReportStatus.FINAL if now >= end else DailyReportStatus.DRAFT
    values = _row_values(data, status, tz)
    for _attempt in range(2):
        row = await session.scalar(
            select(DailyReport)
            .where(DailyReport.user_id == user_id, DailyReport.report_date == day)
            .execution_options(populate_existing=True)
        )
        if row is not None:
            if row.status is DailyReportStatus.FINAL:
                values["status"] = DailyReportStatus.FINAL
            changed = any(getattr(row, key) != value for key, value in values.items())
            if changed:
                for key, value in values.items():
                    setattr(row, key, value)
                row.revision = (row.revision or 0) + 1
                row.generated_at = now
            await session.flush()
            if commit:
                await session.commit()
            return row
        row = DailyReport(user_id=user_id, report_date=day, generated_at=now, revision=1, **values)
        try:
            async with session.begin_nested():
                session.add(row)
                await session.flush()
        except IntegrityError:
            continue  # created concurrently: update the winner's row
        if commit:
            await session.commit()
        return row
    raise RuntimeError("daily report upsert failed twice")  # pragma: no cover


async def get_report(session: AsyncSession, user_id: uuid.UUID, day: date) -> DailyReport | None:
    return await session.scalar(
        select(DailyReport).where(DailyReport.user_id == user_id, DailyReport.report_date == day)
    )


async def list_reports(
    session: AsyncSession, user_id: uuid.UUID, *, limit: int, offset: int
) -> tuple[list[DailyReport], int]:
    from sqlalchemy import func

    total = await session.scalar(
        select(func.count()).select_from(DailyReport).where(DailyReport.user_id == user_id)
    )
    rows = await session.scalars(
        select(DailyReport)
        .where(DailyReport.user_id == user_id)
        .order_by(DailyReport.report_date.desc(), DailyReport.id)
        .limit(limit)
        .offset(offset)
    )
    return list(rows.all()), int(total or 0)

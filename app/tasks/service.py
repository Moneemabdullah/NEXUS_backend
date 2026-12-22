"""Task management: idempotent creation, progress, dependencies, breakdown, recurrence and
Classroom assignment tracking.

Every query is scoped to the service's ``user_id``. Methods never commit unless called with
``commit=True`` (jobs and the API do; agent tools run inside the turn's savepoint and do not).
Any change that can affect a plan marks the user's plans dirty (``app.planning.dirty``); due
date and status changes notify the reminder engine (``app.reminders.hooks``), which cancels the
pending reminders of a finished task and recomputes the others.
"""

from __future__ import annotations

import hashlib
import itertools
import math
import re
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import Select, delete, func, or_, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError
from app.core.logging import get_logger
from app.domain.contracts import PlanningPrefs, StepSpec, TargetRef, TaskCreate, TaskCreateResult
from app.models import (
    DataSource,
    ExternalRecord,
    ExternalRecordType,
    PlanBlock,
    PlanBlockStatus,
    PlanningPreferences,
    Priority,
    Project,
    ReminderKind,
    ReminderTargetType,
    ScheduleItem,
    Task,
    TaskCategory,
    TaskDependency,
    TaskKind,
    TaskStatus,
    UserProfile,
)
from app.models.enums import PENDING_TASK_STATUSES
from app.planning.dirty import mark_plans_dirty
from app.reminders import hooks as reminder_hooks
from app.reminders.service import ReminderService
from app.scheduling import dates as sched_dates
from app.scheduling.dates import RRule, RRuleError, parse_rrule
from app.utils.time import ensure_aware

logger = get_logger(__name__)

# The shared pending set (app.models.enums), as a stable tuple for queries.
PENDING_STATUSES: tuple[TaskStatus, ...] = tuple(sorted(PENDING_TASK_STATUSES))
FINISHED_STATUSES: tuple[TaskStatus, ...] = (TaskStatus.DONE, TaskStatus.CANCELLED)
MAX_DEPENDS_ON = 5
MAX_BREAKDOWN_STEPS = 12
MAX_DEPENDENCY_GRAPH = 200  # nodes visited by the cycle check before refusing
MAX_OCCURRENCES_PER_RUN = 60  # per template per materialization
MAX_RECURRENCE_SCAN_DAYS = 3 * 366  # how far past DTSTART occurrences are enumerated
END_OF_DAY = time(23, 59)
# Coursework whose due date passed longer ago than this is not turned into a new task.
ASSIGNMENT_LOOKBACK = timedelta(days=7)
# Only TURNED_IN means the student handed the work in: a teacher can return (RETURNED) work
# that was never submitted.
_TURNED_IN = frozenset({"TURNED_IN"})
_RECLAIMED = "RECLAIMED_BY_STUDENT"
# Marker in ``Task.dedupe_key`` of a Classroom task completed by the sync:
# ``<prefix><task id hex>:<completed_at epoch seconds>`` (at most 63 characters). A finished
# task gives up its dedupe key anyway (see ``create``), so the column is free; the task id
# keeps the (user_id, dedupe_key) unique constraint satisfied.
_AUTO_DONE_PREFIX = "classroom-auto-done:"
_OPEN_BLOCK_STATUSES = (
    PlanBlockStatus.PROPOSED,
    PlanBlockStatus.CONFIRMED,
    PlanBlockStatus.IN_PROGRESS,
    PlanBlockStatus.PARTIAL,
)
UPDATABLE_FIELDS = frozenset(
    {
        "title",
        "description",
        "priority",
        "due_at",
        "estimated_minutes",
        "category",
        "kind",
        "not_before",
        "project_id",
    }
)


# --- errors --------------------------------------------------------------------------------


class TaskServiceError(AppError):
    """A refused task operation. ``message`` is safe to show to the user and the model."""

    status_code = 422
    code = "task_invalid"


class TaskNotFoundError(TaskServiceError):
    status_code = 404
    code = "not_found"


class DependencyCycleError(TaskServiceError):
    status_code = 409
    code = "dependency_cycle"


class ClassroomDueDateError(TaskServiceError):
    status_code = 409
    code = "due_date_from_classroom"


class InvalidRecurrenceError(TaskServiceError):
    code = "invalid_recurrence"


# --- recurrence (RRULE subset) --------------------------------------------------------------
# The one parser is ``app.scheduling.dates.parse_rrule``; tasks narrow it to FREQ=DAILY|WEEKLY,
# INTERVAL 1..52, BYDAY with WEEKLY only, COUNT 1..1000 or UNTIL. A date-only UNTIL is the end
# of that local day (inclusive); UNTIL=...T...Z is a UTC instant compared with the due time.

MAX_TASK_INTERVAL = 52
Recurrence = RRule


def parse_recurrence(rule: str) -> RRule:
    """Parse and validate a rule such as ``FREQ=WEEKLY;BYDAY=MO,WE;COUNT=10``.
    Raises ``InvalidRecurrenceError`` with a user-facing message."""
    try:
        return parse_rrule(
            rule,
            freqs=("DAILY", "WEEKLY"),
            max_interval=MAX_TASK_INTERVAL,
            allow_count=True,
            byday_freqs=("WEEKLY",),
        )
    except RRuleError as exc:
        raise InvalidRecurrenceError(str(exc)) from None


def recurrence_dates(
    rec: RRule,
    start: date,
    *,
    window_start: date,
    window_end: date,
    tz: str | ZoneInfo = "UTC",
    at: time = time(0),
) -> list[date]:
    """Occurrence dates of ``rec`` anchored at ``start`` (DTSTART) that fall inside
    [window_start, window_end]. COUNT is counted from ``start``. An occurrence on ``day`` is
    at local ``at`` in ``tz`` (the due time) when checked against UNTIL. Pure."""
    zone = sched_dates.zone(tz)
    last = window_end if rec.until is None else min(window_end, rec.until)
    last = min(last, start + timedelta(days=MAX_RECURRENCE_SCAN_DAYS))
    result: list[date] = []
    emitted = 0

    def candidates() -> Iterable[date]:
        if rec.freq == "DAILY":
            day = start
            while day <= last:
                yield day
                day += timedelta(days=rec.interval)
            return
        weekdays = rec.byday or (start.weekday(),)
        week = start - timedelta(days=start.weekday())
        while week <= last:
            for weekday in weekdays:
                day = week + timedelta(days=weekday)
                if start <= day <= last:
                    yield day
            week += timedelta(weeks=rec.interval)

    for day in candidates():
        if not rec.allows(sched_dates.local_datetime(day, at, zone), zone):
            break
        emitted += 1
        if rec.count is not None and emitted > rec.count:
            break
        if day >= window_start:
            result.append(day)
    return result


# --- helpers -------------------------------------------------------------------------------

_SPACES = re.compile(r"\s+")
_TRAILING_PUNCT = re.compile(r"[\s.!?,;:]+$")


def normalize_title(title: str) -> str:
    """Casefolded, whitespace-collapsed title without trailing punctuation (dedupe only)."""
    return _TRAILING_PUNCT.sub("", _SPACES.sub(" ", title.strip()).casefold())


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@dataclass(frozen=True, slots=True)
class DependencyView:
    """One prerequisite of a task (``depends_on_task_id`` must be done first)."""

    task_id: uuid.UUID
    depends_on_task_id: uuid.UUID
    created_at: datetime | None


class TaskService:
    """Task operations for one user. ``now`` is a clock (or a fixed datetime)."""

    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        user_id: uuid.UUID,
        *,
        now: Callable[[], datetime] | datetime | None = None,
        timezone: str | None = None,
    ) -> None:
        self.session = session
        self.settings = settings
        self.user_id = user_id
        if isinstance(now, datetime):
            fixed = ensure_aware(now)
            self._clock: Callable[[], datetime] = lambda: fixed
        else:
            self._clock = now or (lambda: datetime.now(UTC))
        self._timezone = timezone
        self._prefs: PlanningPrefs | None = None

    # --- context ----------------------------------------------------------------------------

    def now(self) -> datetime:
        return ensure_aware(self._clock())

    async def timezone(self) -> str:
        if self._timezone is None:
            tz = await self.session.scalar(
                select(UserProfile.timezone).where(UserProfile.user_id == self.user_id)
            )
            name = tz or self.settings.default_timezone
            try:
                ZoneInfo(name)
            except (ZoneInfoNotFoundError, ValueError):
                name = self.settings.default_timezone
            self._timezone = name
        return self._timezone

    async def zone(self) -> ZoneInfo:
        return _zone(await self.timezone())

    async def today(self) -> date:
        return self.now().astimezone(await self.zone()).date()

    async def prefs(self) -> PlanningPrefs:
        """The user's planning preferences (defaults seeded by the profile workday)."""
        if self._prefs is None:
            row = await self.session.scalar(
                select(PlanningPreferences).where(PlanningPreferences.user_id == self.user_id)
            )
            prefs: PlanningPrefs | None = None
            if row is not None:
                try:
                    prefs = PlanningPrefs.from_row(row)
                except ValueError:
                    prefs = None
            if prefs is None:
                profile = await self.session.scalar(
                    select(UserProfile).where(UserProfile.user_id == self.user_id)
                )
                prefs = PlanningPrefs.defaults(
                    profile.workday_start if profile else None,
                    profile.workday_end if profile else None,
                )
            self._prefs = prefs
        return self._prefs

    async def _finish(self, commit: bool) -> None:
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()

    async def _dirty(self) -> None:
        await mark_plans_dirty(
            self.session, self.user_id, from_day=await self.today(), now=self.now()
        )

    async def _target_changed(self, task_id: uuid.UUID) -> None:
        await reminder_hooks.on_target_changed(
            self.session,
            self.settings,
            self.user_id,
            TargetRef(ReminderTargetType.TASK, task_id),
            now=self.now(),
        )

    # --- static helpers ---------------------------------------------------------------------

    @staticmethod
    def dedupe_key(
        title: str, kind: TaskKind, due_local: date | None, link_id: uuid.UUID | None
    ) -> str:
        """sha256(kind | normalized title | local due date or "-" | link id or "-")."""
        raw = "|".join(
            (
                kind.value,
                normalize_title(title),
                due_local.isoformat() if due_local else "-",
                str(link_id) if link_id else "-",
            )
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def remaining_minutes(task: Task, prefs: PlanningPrefs) -> tuple[int, bool]:
        """(minutes still needed, estimate_assumed). Finished tasks need 0.

        With an estimate: estimate - spent, further capped by the reported progress
        (estimate * (100 - progress)%). Without one: the default for the kind
        (exam prep or ordinary task) scaled by progress, flagged as assumed."""
        if task.status in FINISHED_STATUSES or task.progress_percent >= 100:
            return 0, False
        progress = max(0, task.progress_percent)
        if task.estimated_minutes:
            estimate = task.estimated_minutes
            remaining = estimate - task.spent_minutes if task.spent_minutes else estimate
            if progress:
                remaining = min(remaining, math.ceil(estimate * (100 - progress) / 100))
            return max(0, remaining), False
        default = (
            prefs.exam_prep_default_minutes
            if task.kind == TaskKind.EXAM_PREP
            else prefs.default_task_minutes
        )
        return max(0, math.ceil(default * (100 - progress) / 100)), True

    def is_overdue(self, task: Task) -> bool:
        return (
            task.status in PENDING_STATUSES
            and not task.is_template
            and task.due_at is not None
            and ensure_aware(task.due_at) < self.now()
        )

    # --- reads ------------------------------------------------------------------------------

    def _owned(self) -> Select[Task]:
        return select(Task).where(Task.user_id == self.user_id)

    async def get(self, task_id: uuid.UUID) -> Task:
        task = await self.session.scalar(self._owned().where(Task.id == task_id))
        if task is None:  # also the answer for another user's task: no existence leak
            raise TaskNotFoundError("Task not found.")
        return task

    async def list_page(
        self,
        *,
        status: TaskStatus | None = None,
        pending: bool = False,
        kind: TaskKind | None = None,
        category: TaskCategory | None = None,
        overdue: bool = False,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[Task], int]:
        """Non-template tasks, soonest due first. ``overdue`` implies pending."""
        query = self._owned().where(Task.is_template.is_(False))
        if status is not None:
            query = query.where(Task.status == status)
        elif pending or overdue:
            query = query.where(Task.status.in_(PENDING_STATUSES))
        if overdue:
            query = query.where(Task.due_at.is_not(None), Task.due_at < self.now())
        if kind is not None:
            query = query.where(Task.kind == kind)
        if category is not None:
            query = query.where(Task.category == category)
        total = await self.session.scalar(select(func.count()).select_from(query.subquery()))
        rows = await self.session.scalars(
            query.order_by(Task.due_at.asc().nulls_last(), Task.created_at.desc(), Task.id)
            .limit(limit)
            .offset(offset)
        )
        return list(rows.all()), int(total or 0)

    async def upcoming(self, days: int = 7, limit: int = 50) -> list[Task]:
        """Pending tasks due between now and now + ``days``."""
        now = self.now()
        rows = await self.session.scalars(
            self._owned()
            .where(
                Task.is_template.is_(False),
                Task.status.in_(PENDING_STATUSES),
                Task.due_at >= now,
                Task.due_at <= now + timedelta(days=days),
            )
            .order_by(Task.due_at.asc(), Task.id)
            .limit(limit)
        )
        return list(rows.all())

    async def overdue(self, limit: int = 50) -> list[Task]:
        """Pending non-template tasks whose due date has passed, oldest due first."""
        rows = await self.session.scalars(
            self._owned()
            .where(
                Task.is_template.is_(False),
                Task.status.in_(PENDING_STATUSES),
                Task.due_at.is_not(None),
                Task.due_at < self.now(),
            )
            .order_by(Task.due_at.asc(), Task.id)
            .limit(limit)
        )
        return list(rows.all())

    async def search(
        self,
        query: str | None = None,
        *,
        kind: TaskKind | None = None,
        status: TaskStatus | None = None,
        due_before: datetime | None = None,
        overdue: bool = False,
        include_templates: bool = False,
        limit: int = 10,
    ) -> list[Task]:
        """Title search (case-insensitive substring) with filters. Without a status filter
        unfinished tasks come first."""
        stmt = self._owned()
        if not include_templates:
            stmt = stmt.where(Task.is_template.is_(False))
        if query and query.strip():
            pattern = f"%{_escape_like(query.strip())}%"
            stmt = stmt.where(Task.title.ilike(pattern, escape="\\"))
        if kind is not None:
            stmt = stmt.where(Task.kind == kind)
        if status is not None:
            stmt = stmt.where(Task.status == status)
        if overdue:
            stmt = stmt.where(
                Task.status.in_(PENDING_STATUSES),
                Task.due_at.is_not(None),
                Task.due_at < self.now(),
            )
        if due_before is not None:
            stmt = stmt.where(Task.due_at.is_not(None), Task.due_at < due_before)
        finished_last = Task.status.in_(FINISHED_STATUSES)
        rows = await self.session.scalars(
            stmt.order_by(
                finished_last, Task.due_at.asc().nulls_last(), Task.created_at.desc()
            ).limit(limit)
        )
        return list(rows.all())

    async def dependencies(self, task_id: uuid.UUID) -> list[DependencyView]:
        rows = await self.session.scalars(
            select(TaskDependency)
            .where(TaskDependency.user_id == self.user_id, TaskDependency.task_id == task_id)
            .order_by(TaskDependency.created_at, TaskDependency.id)
        )
        return [DependencyView(r.task_id, r.depends_on_task_id, r.created_at) for r in rows.all()]

    async def subtasks(self, task_id: uuid.UUID) -> list[Task]:
        rows = await self.session.scalars(
            self._owned().where(Task.parent_task_id == task_id).order_by(Task.created_at, Task.id)
        )
        return list(rows.all())

    # --- create -----------------------------------------------------------------------------

    async def _validate_links(self, spec: TaskCreate) -> ExternalRecord | None:
        if spec.project_id is not None:
            owned = await self.session.scalar(
                select(Project.id).where(
                    Project.id == spec.project_id, Project.user_id == self.user_id
                )
            )
            if owned is None:
                raise TaskNotFoundError("Project not found.")
        if spec.parent_task_id is not None:
            parent = await self.session.scalar(
                select(Task.id).where(Task.id == spec.parent_task_id, Task.user_id == self.user_id)
            )
            if parent is None:
                raise TaskNotFoundError("Parent task not found.")
        if spec.schedule_item_id is not None:
            item = await self.session.scalar(
                select(ScheduleItem.id).where(
                    ScheduleItem.id == spec.schedule_item_id,
                    ScheduleItem.user_id == self.user_id,
                )
            )
            if item is None:
                raise TaskNotFoundError("Schedule item not found.")
        record: ExternalRecord | None = None
        if spec.external_record_id is not None:
            record = await self.session.scalar(
                select(ExternalRecord).where(
                    ExternalRecord.id == spec.external_record_id,
                    ExternalRecord.user_id == self.user_id,
                    ExternalRecord.record_type == ExternalRecordType.COURSEWORK,
                )
            )
            if record is None:
                raise TaskNotFoundError("Classroom assignment not found.")
        if len(spec.depends_on) > MAX_DEPENDS_ON:
            raise TaskServiceError(f"A task can list at most {MAX_DEPENDS_ON} prerequisites.")
        if spec.recurrence_rule is not None:
            parse_recurrence(spec.recurrence_rule)
        return record

    async def _find_by_dedupe(self, key: str) -> Task | None:
        return await self.session.scalar(
            self._owned().where(Task.dedupe_key == key).execution_options(populate_existing=True)
        )

    async def create(self, spec: TaskCreate, *, commit: bool = False) -> TaskCreateResult:
        """Create a task, or return the existing one with the same dedupe key
        (``created=False``), so a repeated request never makes two tasks. Concurrent creates
        with one key produce one row: the loser's insert fails on the unique index inside a
        savepoint and it returns the winner's row."""
        title = spec.title.strip()
        if not title:
            raise TaskServiceError("A task needs a title.")
        record = await self._validate_links(spec)
        if record is not None and spec.due_at is None and record.due_at is not None:
            spec = replace(spec, due_at=ensure_aware(record.due_at))
        zone = await self.zone()
        due_local = ensure_aware(spec.due_at).astimezone(zone).date() if spec.due_at else None
        link = spec.parent_task_id or spec.schedule_item_id or spec.external_record_id
        key = self.dedupe_key(title, spec.kind, due_local, link)

        existing = await self._find_by_dedupe(key)
        if existing is not None and existing.status in FINISHED_STATUSES:
            # A finished task gives up its key: asking again later means a new task.
            existing.dedupe_key = None
            await self.session.flush()
            existing = None
        if existing is not None:
            await self._finish(commit)
            return TaskCreateResult(existing, created=False)

        task = Task(
            user_id=self.user_id,
            title=title[:300],
            description=spec.description,
            kind=spec.kind,
            category=spec.category,
            priority=spec.priority,
            due_at=spec.due_at,
            original_due_at=spec.due_at,
            estimated_minutes=spec.estimated_minutes,
            not_before=spec.not_before,
            project_id=spec.project_id,
            parent_task_id=spec.parent_task_id,
            schedule_item_id=spec.schedule_item_id,
            external_record_id=spec.external_record_id,
            recurrence_rule=spec.recurrence_rule.strip() if spec.recurrence_rule else None,
            is_template=spec.recurrence_rule is not None,
            source=spec.source,
            dedupe_key=key,
        )
        try:
            async with self.session.begin_nested():
                self.session.add(task)
                await self.session.flush()
        except IntegrityError:
            winner = await self._find_by_dedupe(key)
            if winner is None:
                raise
            await self._finish(commit)
            return TaskCreateResult(winner, created=False)
        await self.session.refresh(task)  # load server defaults (created_at) before use

        for prerequisite in dict.fromkeys(spec.depends_on):
            await self._add_dependency(task.id, prerequisite)
        if task.is_template:
            await self._materialize_template(task, until=await self._horizon_end())
        if task.kind == TaskKind.ASSIGNMENT and task.due_at is not None:
            await self._apply_assignment_reminders(task.id)
        await self._dirty()
        await self._finish(commit)
        await self.session.refresh(task)
        return TaskCreateResult(task, created=True)

    async def _apply_assignment_reminders(self, task_id: uuid.UUID) -> None:
        """Default assignment reminders (D.2) through the reminder service. Reminder
        problems never block the task itself (savepoint)."""
        service = ReminderService(self.session, self.settings, self.user_id, now=self.now())
        try:
            async with self.session.begin_nested():
                await service.apply_defaults(
                    TargetRef(ReminderTargetType.TASK, task_id), ReminderKind.ASSIGNMENT
                )
        except Exception as exc:  # reminders are best effort here; the task stands
            logger.warning("assignment_reminders_failed", error=type(exc).__name__)

    # --- update -----------------------------------------------------------------------------

    async def update(self, task_id: uuid.UUID, *, commit: bool = False, **patch: Any) -> Task:
        """Change fields (see ``UPDATABLE_FIELDS``). Only the keys passed are touched; a
        ``due_at=None`` clears the due date. A Classroom-linked task's due date comes from
        Classroom and cannot be changed here. ``original_due_at`` keeps the first due date."""
        unknown = set(patch) - UPDATABLE_FIELDS
        if unknown:
            raise TaskServiceError(f"Unknown task fields: {', '.join(sorted(unknown))}.")
        task = await self.get(task_id)
        if "title" in patch:
            title = str(patch["title"] or "").strip()
            if not title:
                raise TaskServiceError("A task needs a title.")
            patch["title"] = title[:300]
        if "project_id" in patch and patch["project_id"] is not None:
            await self._validate_links(TaskCreate(title=task.title, project_id=patch["project_id"]))
        due_changed = False
        if "due_at" in patch:
            new_due = patch.pop("due_at")
            new_due = ensure_aware(new_due) if new_due is not None else None
            old_due = ensure_aware(task.due_at) if task.due_at is not None else None
            if new_due != old_due:
                if self._classroom_linked(task):
                    raise ClassroomDueDateError(
                        "This assignment's due date comes from Google Classroom and can't be "
                        "changed here."
                    )
                self._set_due(task, new_due)
                due_changed = True
        for name, value in patch.items():
            setattr(task, name, value)
        await self.session.flush()
        if due_changed:
            await self._target_changed(task.id)
        await self._dirty()
        await self._finish(commit)
        await self.session.refresh(task)
        return task

    @staticmethod
    def _classroom_linked(task: Task) -> bool:
        return task.external_record_id is not None or task.source == DataSource.GOOGLE_CLASSROOM

    @staticmethod
    def _set_due(task: Task, new_due: datetime | None) -> None:
        if task.original_due_at is None:
            task.original_due_at = task.due_at if task.due_at is not None else new_due
        task.due_at = new_due

    async def reschedule(
        self, task_id: uuid.UUID, due_at: datetime | None, *, commit: bool = False
    ) -> Task:
        return await self.update(task_id, due_at=due_at, commit=commit)

    async def set_status(
        self, task_id: uuid.UUID, status: TaskStatus, *, commit: bool = False
    ) -> Task:
        """Done sets completed_at (first completion kept), progress 100 and marks today's
        open plan blocks of the task done. Done and cancelled cancel pending reminders
        (reminder hook). Reopening clears completed_at."""
        task = await self.get(task_id)
        previous = task.status
        task.status = status
        now = self.now()
        if status == TaskStatus.DONE:
            if task.completed_at is None:
                task.completed_at = now
            task.progress_percent = 100
            await self._close_todays_blocks(task.id)
        else:
            task.completed_at = None
            if previous == TaskStatus.DONE and task.progress_percent >= 100:
                task.progress_percent = 0
        await self.session.flush()
        if previous != status:
            await self._target_changed(task.id)
            if task.parent_task_id is not None:
                await self._roll_up_parent(task.parent_task_id)
        await self._dirty()
        await self._finish(commit)
        await self.session.refresh(task)
        return task

    async def _close_todays_blocks(self, task_id: uuid.UUID) -> None:
        zone = await self.zone()
        today = await self.today()
        start = datetime.combine(today, time.min, tzinfo=zone).astimezone(UTC)
        end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=zone).astimezone(UTC)
        await self.session.execute(
            update(PlanBlock)
            .where(
                PlanBlock.user_id == self.user_id,
                PlanBlock.task_id == task_id,
                PlanBlock.starts_at >= start,
                PlanBlock.starts_at < end,
                PlanBlock.status.in_(_OPEN_BLOCK_STATUSES),
            )
            .values(status=PlanBlockStatus.DONE, completed_at=self.now())
            .execution_options(synchronize_session=False)
        )

    async def _roll_up_parent(self, parent_id: uuid.UUID) -> None:
        """A parent's progress follows the share of its subtasks that are done."""
        rows = (
            await self.session.execute(
                select(Task.status).where(
                    Task.user_id == self.user_id,
                    Task.parent_task_id == parent_id,
                    Task.status != TaskStatus.CANCELLED,
                )
            )
        ).all()
        if not rows:
            return
        done = sum(1 for (status,) in rows if status == TaskStatus.DONE)
        parent = await self.session.get(Task, parent_id)
        if parent is None or parent.user_id != self.user_id or parent.status in FINISHED_STATUSES:
            return
        parent.progress_percent = min(99, round(100 * done / len(rows)))
        await self.session.flush()

    async def record_progress(
        self,
        task_id: uuid.UUID,
        *,
        progress_percent: int | None = None,
        spent_minutes: int | None = None,
        spent_minutes_delta: int | None = None,
        commit: bool = False,
    ) -> Task:
        """Partial progress. ``spent_minutes`` sets the total, ``spent_minutes_delta`` adds.
        Progress 100 completes the task; any progress on a todo task starts it."""
        if progress_percent is None and spent_minutes is None and spent_minutes_delta is None:
            raise TaskServiceError("Give a progress percentage or minutes spent.")
        if progress_percent is not None and not 0 <= progress_percent <= 100:
            raise TaskServiceError("Progress must be between 0 and 100 percent.")
        if spent_minutes is not None and spent_minutes < 0:
            raise TaskServiceError("Minutes spent cannot be negative.")
        task = await self.get(task_id)
        if task.is_template:
            raise TaskServiceError("A repeating task's series has no progress of its own.")
        if task.status in FINISHED_STATUSES:
            raise TaskServiceError(f"This task is already {task.status.value}.")
        if spent_minutes is not None:
            task.spent_minutes = spent_minutes
        if spent_minutes_delta is not None:
            task.spent_minutes = max(0, task.spent_minutes + spent_minutes_delta)
        if progress_percent is not None:
            task.progress_percent = progress_percent
        await self.session.flush()
        if task.progress_percent >= 100:
            return await self.set_status(task.id, TaskStatus.DONE, commit=commit)
        if task.status == TaskStatus.TODO and (task.progress_percent > 0 or task.spent_minutes):
            task.status = TaskStatus.IN_PROGRESS
        await self.session.flush()
        await self._dirty()
        await self._finish(commit)
        await self.session.refresh(task)
        return task

    # --- dependencies -----------------------------------------------------------------------

    async def add_dependency(
        self, task_id: uuid.UUID, depends_on_task_id: uuid.UUID, *, commit: bool = False
    ) -> tuple[DependencyView, bool]:
        """``task_id`` cannot start before ``depends_on_task_id``. Returns (dependency,
        created). Refuses self-dependencies, templates and cycles."""
        view, created = await self._add_dependency(task_id, depends_on_task_id)
        if created:
            await self._dirty()
        await self._finish(commit)
        return view, created

    async def _add_dependency(
        self, task_id: uuid.UUID, depends_on_task_id: uuid.UUID
    ) -> tuple[DependencyView, bool]:
        if task_id == depends_on_task_id:
            raise TaskServiceError("A task cannot depend on itself.")
        task = await self.get(task_id)
        try:
            prerequisite = await self.get(depends_on_task_id)
        except TaskNotFoundError:
            raise TaskNotFoundError("Prerequisite task not found.") from None
        if task.is_template or prerequisite.is_template:
            raise TaskServiceError("Repeating task series cannot have dependencies.")
        existing = await self.session.scalar(
            select(TaskDependency).where(
                TaskDependency.user_id == self.user_id,
                TaskDependency.task_id == task_id,
                TaskDependency.depends_on_task_id == depends_on_task_id,
            )
        )
        if existing is not None:
            return (
                DependencyView(existing.task_id, existing.depends_on_task_id, existing.created_at),
                False,
            )
        count = await self.session.scalar(
            select(func.count())
            .select_from(TaskDependency)
            .where(TaskDependency.user_id == self.user_id, TaskDependency.task_id == task_id)
        )
        if (count or 0) >= MAX_DEPENDS_ON * 4:
            raise TaskServiceError("This task already has too many prerequisites.")
        if await self._reaches(depends_on_task_id, task_id):
            raise DependencyCycleError(
                "That would create a circular dependency: the prerequisite already waits on "
                "this task."
            )
        row = TaskDependency(
            user_id=self.user_id, task_id=task_id, depends_on_task_id=depends_on_task_id
        )
        try:
            async with self.session.begin_nested():
                self.session.add(row)
                await self.session.flush()
        except IntegrityError:  # added concurrently
            return DependencyView(task_id, depends_on_task_id, None), False
        await self.session.refresh(row)
        return DependencyView(row.task_id, row.depends_on_task_id, row.created_at), True

    async def _reaches(self, start: uuid.UUID, target: uuid.UUID) -> bool:
        """True when ``target`` is a (transitive) prerequisite of ``start``. Depth-first
        over the user's dependency edges, visiting at most MAX_DEPENDENCY_GRAPH tasks."""
        seen: set[uuid.UUID] = {start}
        stack = [start]
        while stack:
            current = stack.pop()
            rows = await self.session.scalars(
                select(TaskDependency.depends_on_task_id).where(
                    TaskDependency.user_id == self.user_id, TaskDependency.task_id == current
                )
            )
            for nxt in rows.all():
                if nxt == target:
                    return True
                if nxt not in seen:
                    seen.add(nxt)
                    if len(seen) > MAX_DEPENDENCY_GRAPH:
                        raise TaskServiceError(
                            "The dependency chain is too large to check; simplify it first."
                        )
                    stack.append(nxt)
        return False

    async def remove_dependency(
        self, task_id: uuid.UUID, depends_on_task_id: uuid.UUID, *, commit: bool = False
    ) -> bool:
        """Remove one prerequisite. Returns False when there was none."""
        await self.get(task_id)
        result = await self.session.execute(
            delete(TaskDependency)
            .where(
                TaskDependency.user_id == self.user_id,
                TaskDependency.task_id == task_id,
                TaskDependency.depends_on_task_id == depends_on_task_id,
            )
            .execution_options(synchronize_session=False)
        )
        removed = bool(getattr(result, "rowcount", 0))
        if removed:
            await self._dirty()
        await self._finish(commit)
        return removed

    # --- breakdown --------------------------------------------------------------------------

    async def break_down(
        self,
        task_id: uuid.UUID,
        steps: Sequence[StepSpec],
        *,
        sequential: bool = True,
        commit: bool = False,
    ) -> list[Task]:
        """Create one subtask per step (parent_task_id = the task). Sequential steps are
        chained: each depends on the one before. Repeating the same breakdown returns the
        same subtasks (dedupe key linked to the parent)."""
        if not steps:
            raise TaskServiceError("Give at least one step.")
        if len(steps) > MAX_BREAKDOWN_STEPS:
            raise TaskServiceError(f"At most {MAX_BREAKDOWN_STEPS} steps at a time.")
        parent = await self.get(task_id)
        if parent.is_template:
            raise TaskServiceError("Break down an occurrence, not the repeating series.")
        if parent.status in FINISHED_STATUSES:
            raise TaskServiceError(f"This task is already {parent.status.value}.")
        kind = TaskKind.TASK if parent.kind == TaskKind.ASSIGNMENT else parent.kind
        created: list[Task] = []
        for step in steps:
            result = await self.create(
                TaskCreate(
                    title=step.title,
                    kind=kind,
                    category=parent.category,
                    priority=parent.priority,
                    due_at=ensure_aware(parent.due_at) if parent.due_at else None,
                    estimated_minutes=step.estimated_minutes,
                    not_before=ensure_aware(parent.not_before) if parent.not_before else None,
                    project_id=parent.project_id,
                    parent_task_id=parent.id,
                    source=parent.source
                    if parent.source in (DataSource.MANUAL, DataSource.AGENT)
                    else DataSource.AGENT,
                )
            )
            if result.created:
                # Steps share one transaction timestamp: spread created_at so listings keep
                # the step order.
                result.task.created_at = self.now() + timedelta(milliseconds=len(created))
            created.append(result.task)
        await self.session.flush()
        if sequential:
            for before, after in itertools.pairwise(created):
                if before.id != after.id:
                    await self._add_dependency(after.id, before.id)
        await self._roll_up_parent(parent.id)
        await self._dirty()
        await self._finish(commit)
        return created

    # --- recurrence -------------------------------------------------------------------------

    async def _horizon_end(self) -> date:
        prefs = await self.prefs()
        return await self.today() + timedelta(days=prefs.planning_horizon_days)

    async def materialize_recurrences(self, until: date, *, commit: bool = False) -> int:
        """Create the missing instances of every active repeating task from today through
        ``until`` (local dates). Idempotent: one instance per (template, occurrence date),
        enforced by a unique index with INSERT … ON CONFLICT DO NOTHING. Returns the number
        of instances created."""
        templates = await self.session.scalars(
            self._owned().where(
                Task.is_template.is_(True),
                Task.status.in_(PENDING_STATUSES),
                Task.recurrence_rule.is_not(None),
            )
        )
        created = 0
        for template in templates.all():
            created += await self._materialize_template(template, until=until)
        if created:
            await self._dirty()
        await self._finish(commit)
        return created

    async def _materialize_template(self, template: Task, *, until: date) -> int:
        if template.recurrence_rule is None:
            return 0
        try:
            rec = parse_recurrence(template.recurrence_rule)
        except InvalidRecurrenceError:
            logger.warning("task_recurrence_invalid", task_id=str(template.id))
            return 0
        zone = await self.zone()
        anchor_due = ensure_aware(template.due_at).astimezone(zone) if template.due_at else None
        start = (
            anchor_due.date()
            if anchor_due is not None
            else ensure_aware(template.created_at or self.now()).astimezone(zone).date()
        )
        due_time = anchor_due.timetz().replace(tzinfo=None) if anchor_due else END_OF_DAY
        today = await self.today()
        dates = recurrence_dates(
            rec, start, window_start=max(start, today), window_end=until, tz=zone, at=due_time
        )
        dates = dates[:MAX_OCCURRENCES_PER_RUN]
        if not dates:
            return 0
        rows = [
            {
                "id": uuid.uuid4(),
                "user_id": self.user_id,
                "title": template.title,
                "description": template.description,
                "kind": template.kind,
                "category": template.category,
                "priority": template.priority,
                "estimated_minutes": template.estimated_minutes,
                "project_id": template.project_id,
                "source": template.source,
                "status": TaskStatus.TODO,
                "due_at": datetime.combine(day, due_time, tzinfo=zone).astimezone(UTC),
                "original_due_at": datetime.combine(day, due_time, tzinfo=zone).astimezone(UTC),
                "not_before": datetime.combine(day, time.min, tzinfo=zone).astimezone(UTC),
                "recurrence_parent_id": template.id,
                "occurrence_date": day,
                "is_template": False,
            }
            for day in dates
        ]
        dialect = self.session.get_bind().dialect.name
        insert_fn: Any = postgresql.insert if dialect == "postgresql" else sqlite.insert
        stmt = insert_fn(Task).values(rows)
        stmt = stmt.on_conflict_do_nothing(
            index_elements=[Task.recurrence_parent_id, Task.occurrence_date]
        )
        inserted = (await self.session.execute(stmt.returning(Task.id))).all()
        return len(inserted)

    # --- Classroom ----------------------------------------------------------------------------

    async def ensure_assignment_tasks(self, *, commit: bool = False) -> list[uuid.UUID]:
        """Track Classroom coursework as ``kind=assignment`` tasks. Idempotent: one task per
        coursework (unique source/external_id, plus the external_record_id link). Existing
        tasks follow Classroom's due date (original_due_at kept) and are completed when the
        work is turned in. Respects ``auto_track_classroom_assignments``. Returns the ids of
        tasks created by this call."""
        prefs = await self.prefs()
        if not prefs.auto_track_classroom_assignments:
            return []
        now = self.now()
        records = (
            await self.session.scalars(
                select(ExternalRecord).where(
                    ExternalRecord.user_id == self.user_id,
                    ExternalRecord.source == DataSource.GOOGLE_CLASSROOM,
                    ExternalRecord.record_type == ExternalRecordType.COURSEWORK,
                    ExternalRecord.removed_at.is_(None),
                )
            )
        ).all()
        if not records:
            await self._finish(commit)
            return []
        linked = (
            await self.session.scalars(
                self._owned().where(
                    or_(
                        Task.external_record_id.in_([r.id for r in records]),
                        (Task.source == DataSource.GOOGLE_CLASSROOM)
                        & Task.external_id.in_([r.external_id for r in records]),
                    )
                )
            )
        ).all()
        by_record: dict[uuid.UUID, Task] = {}
        by_external: dict[str, Task] = {}
        for task in linked:
            if task.external_record_id is not None:
                by_record.setdefault(task.external_record_id, task)
            if task.source == DataSource.GOOGLE_CLASSROOM and task.external_id:
                by_external.setdefault(task.external_id, task)

        created: list[uuid.UUID] = []
        changed = False
        for record in records:
            data = record.data if isinstance(record.data, dict) else {}
            state = str(data.get("submission_state") or "")
            turned_in = state in _TURNED_IN
            due = ensure_aware(record.due_at) if record.due_at is not None else None
            existing = by_record.get(record.id) or by_external.get(record.external_id)
            if existing is not None:
                changed |= await self._sync_assignment(existing, record, due, state)
                continue
            if turned_in or (due is not None and due < now - ASSIGNMENT_LOOKBACK):
                continue
            if record.state not in (None, "PUBLISHED"):
                continue
            new_task = Task(
                user_id=self.user_id,
                title=(record.title or "(untitled assignment)")[:300],
                kind=TaskKind.ASSIGNMENT,
                category=TaskCategory.STUDY,
                priority=Priority.MEDIUM,
                due_at=due,
                original_due_at=due,
                source=DataSource.GOOGLE_CLASSROOM,
                external_id=record.external_id,
                external_record_id=record.id,
            )
            try:
                async with self.session.begin_nested():
                    self.session.add(new_task)
                    await self.session.flush()
            except IntegrityError:  # created concurrently by another run
                continue
            created.append(new_task.id)
            changed = True
            if due is not None:
                await self._apply_assignment_reminders(new_task.id)
        if changed:
            await self._dirty()
        await self._finish(commit)
        return created

    @staticmethod
    def _auto_done_marker(task: Task, completed_at: datetime) -> str:
        return f"{_AUTO_DONE_PREFIX}{task.id.hex}:{int(ensure_aware(completed_at).timestamp())}"

    @staticmethod
    def _auto_done_epoch(task: Task) -> int | None:
        """The completion time recorded when the sync completed ``task``, else None."""
        key = task.dedupe_key or ""
        if not key.startswith(f"{_AUTO_DONE_PREFIX}{task.id.hex}:"):
            return None
        try:
            return int(key.rsplit(":", 1)[1])
        except ValueError:
            return None

    async def _sync_assignment(
        self, task: Task, record: ExternalRecord, due: datetime | None, state: str
    ) -> bool:
        """Follow Classroom's due date and submission state.

        TURNED_IN completes a pending task once per hand-in (marked in ``dedupe_key``): if
        the user reopens it afterwards, later syncs leave it open. RECLAIMED_BY_STUDENT
        reopens the task only when it is still the sync's completion (same completed_at),
        and clears the marker so the next hand-in completes it again."""
        changed = False
        if task.external_record_id is None:
            task.external_record_id = record.id
            changed = True
        current = ensure_aware(task.due_at) if task.due_at is not None else None
        if due != current and task.status in PENDING_STATUSES:
            self._set_due(task, due)
            await self.session.flush()
            await self._target_changed(task.id)
            changed = True
        auto_done = self._auto_done_epoch(task)
        if state in _TURNED_IN and task.status in PENDING_STATUSES and auto_done is None:
            completed = self.now()
            task.status = TaskStatus.DONE
            task.completed_at = completed
            task.progress_percent = 100
            task.dedupe_key = self._auto_done_marker(task, completed)
            await self.session.flush()
            await self._target_changed(task.id)
            changed = True
        elif state == _RECLAIMED and auto_done is not None:
            still_auto = (
                task.status == TaskStatus.DONE
                and task.completed_at is not None
                and int(ensure_aware(task.completed_at).timestamp()) == auto_done
            )
            task.dedupe_key = None
            if still_auto:
                task.status = TaskStatus.TODO
                task.completed_at = None
                task.progress_percent = 0
                await self.session.flush()
                await self._target_changed(task.id)
            changed = True
        if changed:
            await self.session.flush()
        return changed

    # --- maintenance ----------------------------------------------------------------------

    async def count_overdue(self) -> int:
        value = await self.session.scalar(
            select(func.count())
            .select_from(Task)
            .where(
                Task.user_id == self.user_id,
                Task.is_template.is_(False),
                Task.status.in_(PENDING_STATUSES),
                Task.due_at.is_not(None),
                Task.due_at < self.now(),
            )
        )
        return int(value or 0)

"""Schedule items: validated create/update/cancel with dedupe and the fixed-commitment rule.

A **fixed commitment** is a confirmed exam, meeting, class or work shift. ``update`` and
``cancel`` refuse to change one unless ``allow_fixed=True``; that flag is passed only by the
``change_fixed_commitment`` tool after the user approved it, and by the owner API (the
authenticated owner is acting directly). Marking a fixed commitment that has already started
as done is not a change and is allowed.

Times are given as a local date plus optional local wall times in ``timezone`` (Asia/Dhaka
unless the user names another zone) and stored in UTC. ``time_known=False`` items (date only)
start at local midnight, have no end and are never busy time. NEXUS never invents a
duration: a timed meeting or busy block needs an end time or a duration.

Methods never commit unless ``commit=True`` (tool handlers run inside the turn's savepoint;
the API passes ``commit=True``). Every change marks the affected daily plans dirty and tells
the reminder hooks that the target changed.
"""

from __future__ import annotations

import hashlib
import importlib
import re
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from fastapi import status
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError, NotFoundError
from app.core.logging import get_logger
from app.domain.contracts import Interval, TargetRef
from app.domain.dedupe import dedupe_identity, schedule_dedupe_key
from app.models.enums import (
    DataSource,
    ReminderKind,
    ReminderTargetType,
    ScheduleItemKind,
    ScheduleItemStatus,
    Verification,
)
from app.models.scheduling import FIXED_COMMITMENT_KINDS, ScheduleItem
from app.planning.dirty import mark_plans_dirty
from app.reminders import hooks as reminder_hooks
from app.scheduling.conflicts import busy_intervals
from app.scheduling.dates import as_utc, local_datetime, valid_zone, zone

logger = get_logger(__name__)

MAX_TITLE = 300
MAX_LOCATION = 300
MAX_NOTES = 2000
MAX_DURATION_MINUTES = 24 * 60
COURSE_CODE = re.compile(r"^[A-Z]{2,5}[ -]?\d{3,4}[A-Z]?$")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
# Kinds whose timed form needs a known end (meeting/busy: required facts; others optional).
END_REQUIRED_KINDS = frozenset({ScheduleItemKind.MEETING, ScheduleItemKind.BUSY})
# Reminder kind used for default reminders per item kind (None: no defaults).
REMINDER_KIND: dict[ScheduleItemKind, ReminderKind] = {
    ScheduleItemKind.EXAM: ReminderKind.EXAM,
    ScheduleItemKind.MEETING: ReminderKind.MEETING,
    ScheduleItemKind.WORK_SHIFT: ReminderKind.WORK_SHIFT,
    ScheduleItemKind.EVENT: ReminderKind.EVENT,
    ScheduleItemKind.CLASS: ReminderKind.CLASS,
}

# Kinds whose confirmed items get default reminders (ReminderService decides the offsets:
# events only when the user enabled an event preference, classes have none by default).
DEFAULT_REMINDER_KINDS = FIXED_COMMITMENT_KINDS | {ScheduleItemKind.EVENT}


def default_reminder_kind(item: ScheduleItem) -> ReminderKind | None:
    """The reminder kind whose defaults a confirmed item gets, else None (tentative, done,
    cancelled, or a kind without defaults)."""
    if item.status != ScheduleItemStatus.CONFIRMED or item.kind not in DEFAULT_REMINDER_KINDS:
        return None
    return REMINDER_KIND.get(item.kind)


class ScheduleValidationError(AppError):
    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    code = "invalid_schedule_item"


class FixedCommitmentError(AppError):
    status_code = status.HTTP_409_CONFLICT
    code = "fixed_commitment"


class DuplicateScheduleItemError(AppError):
    status_code = status.HTTP_409_CONFLICT
    code = "duplicate_schedule_item"


def fixed_commitment_message(kind: ScheduleItemKind) -> str:
    return (
        f"this is a confirmed {kind.value.replace('_', ' ')}; use change_fixed_commitment, "
        "which needs your approval"
    )


def clean_text(value: str | None, limit: int) -> str | None:
    """Strip control characters and outer whitespace; None when empty."""
    if value is None:
        return None
    text = _CONTROL.sub(" ", value).strip()
    return text[:limit] if text else None


def normalize_course_code(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    code = " ".join(value.upper().split())
    if not COURSE_CODE.match(code):
        raise ScheduleValidationError(
            "course_code must look like CSE220 or CSE 220 (2-5 letters, 3-4 digits)."
        )
    return code


def dedupe_key(
    kind: ScheduleItemKind,
    *,
    course_code: str | None,
    title: str | None,
    local_date: date,
    start_time: time | None,
) -> str:
    """The shared schedule key (``app.domain.dedupe``), the same one document imports use.

    Exams, events and shifts key on the date alone, so "my CSE220 exam on 5 Jan" told twice,
    or told once and imported from a document, is one item. Meetings, busy blocks and
    classes also key on the start time (two meetings with the same title on one day are
    different)."""
    identity = dedupe_identity(course_code, title) or "-"
    timed = kind in (ScheduleItemKind.MEETING, ScheduleItemKind.BUSY, ScheduleItemKind.CLASS)
    return schedule_dedupe_key(kind.value, identity, local_date, start_time if timed else None)


@dataclass(frozen=True, slots=True)
class ScheduleItemSpec:
    """A new item in local terms. ``title`` may be omitted when ``course_code`` or
    ``course_name`` names the item (exams)."""

    kind: ScheduleItemKind
    date: date
    title: str | None = None
    start_time: time | None = None
    end_time: time | None = None
    duration_minutes: int | None = None
    all_day: bool = False
    timezone: str | None = None
    course_code: str | None = None
    course_name: str | None = None
    location: str | None = None
    notes: str | None = None
    status: ScheduleItemStatus = ScheduleItemStatus.CONFIRMED
    source: DataSource = DataSource.AGENT
    verification: Verification = Verification.USER_STATED
    confidence: float = 1.0
    source_import_id: uuid.UUID | None = None
    calendar_event_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class ScheduleItemPatch:
    """Fields to change; None leaves a field as it is. Times are local. ``clear_times``
    turns a timed item into a date-only one."""

    title: str | None = None
    kind: ScheduleItemKind | None = None
    date: date | None = None
    start_time: time | None = None
    end_time: time | None = None
    duration_minutes: int | None = None
    all_day: bool | None = None
    clear_times: bool = False
    timezone: str | None = None
    course_code: str | None = None
    course_name: str | None = None
    location: str | None = None
    notes: str | None = None
    status: ScheduleItemStatus | None = None

    def is_empty(self) -> bool:
        return all(
            getattr(self, name) in (None, False)
            for name in (
                "title",
                "kind",
                "date",
                "start_time",
                "end_time",
                "duration_minutes",
                "all_day",
                "clear_times",
                "timezone",
                "course_code",
                "course_name",
                "location",
                "notes",
                "status",
            )
        )


@dataclass(frozen=True, slots=True)
class SaveResult:
    item: ScheduleItem
    created: bool
    # An identical item (same dedupe key) already existed and was returned unchanged.
    duplicate: bool = False
    # A cancelled item with the same key was restored with the new details.
    reactivated: bool = False
    conflicts: tuple[Interval, ...] = ()
    warnings: tuple[str, ...] = ()
    reminders_created: int = 0


@dataclass(slots=True)
class _Times:
    starts_at: datetime
    ends_at: datetime | None
    all_day: bool
    time_known: bool
    local_date: date
    start_time: time | None
    warnings: list[str] = field(default_factory=list)


def _compute_times(
    kind: ScheduleItemKind,
    day: date,
    start_time: time | None,
    end_time: time | None,
    duration_minutes: int | None,
    all_day: bool,
    tz: str,
) -> _Times:
    if duration_minutes is not None and not 1 <= duration_minutes <= MAX_DURATION_MINUTES:
        raise ScheduleValidationError("duration_minutes must be between 1 and 1440.")
    if end_time is not None and duration_minutes is not None:
        raise ScheduleValidationError("Give end_time or duration_minutes, not both.")
    if all_day:
        if start_time is not None or end_time is not None or duration_minutes is not None:
            raise ScheduleValidationError("An all-day item has no start/end time.")
        day_start = as_utc(local_datetime(day, time(0), tz))
        day_end = as_utc(local_datetime(day + timedelta(days=1), time(0), tz))
        return _Times(day_start, day_end, True, True, day, None)
    if start_time is None:
        if end_time is not None or duration_minutes is not None:
            raise ScheduleValidationError("An end time or duration needs a start time.")
        if kind in END_REQUIRED_KINDS:
            raise ScheduleValidationError(
                f"A {kind.value} needs a start time and an end time or duration."
            )
        return _Times(as_utc(local_datetime(day, time(0), tz)), None, False, False, day, None)
    starts_local = local_datetime(day, start_time, tz)
    if end_time is not None:
        if end_time <= start_time:
            raise ScheduleValidationError(
                "end_time must be after start_time on the same day; use duration_minutes "
                "for spans past midnight."
            )
        ends: datetime | None = as_utc(local_datetime(day, end_time, tz))
    elif duration_minutes is not None:
        ends = as_utc(starts_local) + timedelta(minutes=duration_minutes)
    else:
        if kind in END_REQUIRED_KINDS:
            raise ScheduleValidationError(
                f"A {kind.value} needs an end time or a duration; ask the user."
            )
        ends = None
    return _Times(as_utc(starts_local), ends, False, True, day, start_time)


def item_local_parts(item: ScheduleItem) -> tuple[date, time | None, time | None, str]:
    """(local date, local start time or None, local end time or None, tz) of an item."""
    tz = item.timezone if valid_zone(item.timezone) else "UTC"
    tzinfo = zone(tz)
    starts = as_utc(item.starts_at).astimezone(tzinfo)
    if item.all_day or not item.time_known:
        return starts.date(), None, None, tz
    ends = as_utc(item.ends_at).astimezone(tzinfo) if item.ends_at is not None else None
    return (
        starts.date(),
        starts.time().replace(tzinfo=None),
        (ends.time().replace(tzinfo=None) if ends is not None else None),
        tz,
    )


class ScheduleItemService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        user_id: uuid.UUID,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.session = session
        self.settings = settings
        self.user_id = user_id
        self.now = now

    # --- reads -------------------------------------------------------------------------------

    async def get(self, item_id: uuid.UUID) -> ScheduleItem:
        """NotFoundError for unknown ids and other users' items."""
        item = await self.session.scalar(
            select(ScheduleItem).where(
                ScheduleItem.id == item_id, ScheduleItem.user_id == self.user_id
            )
        )
        if item is None:
            raise NotFoundError("Schedule item not found.")
        return item

    async def search(
        self,
        *,
        query: str | None = None,
        kinds: Sequence[ScheduleItemKind] | None = None,
        statuses: Sequence[ScheduleItemStatus] | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> tuple[list[ScheduleItem], int]:
        """Items matching every given filter, ordered by start; (page, total)."""
        conditions: list[Any] = [ScheduleItem.user_id == self.user_id]
        if query:
            words = [w for w in query.split() if w][:5]
            for word in words:
                pattern = "%" + word.replace("\\", "").replace("%", "").replace("_", "") + "%"
                conditions.append(
                    or_(
                        ScheduleItem.title.ilike(pattern),
                        ScheduleItem.course_code.ilike(pattern),
                        ScheduleItem.course_name.ilike(pattern),
                        ScheduleItem.location.ilike(pattern),
                    )
                )
        if kinds:
            conditions.append(ScheduleItem.kind.in_(list(kinds)))
        if statuses:
            conditions.append(ScheduleItem.status.in_(list(statuses)))
        if start is not None:
            conditions.append(
                or_(ScheduleItem.ends_at > as_utc(start), ScheduleItem.starts_at >= as_utc(start))
            )
        if end is not None:
            conditions.append(ScheduleItem.starts_at < as_utc(end))
        total = await self.session.scalar(
            select(func.count()).select_from(ScheduleItem).where(*conditions)
        )
        rows = await self.session.scalars(
            select(ScheduleItem)
            .where(*conditions)
            .order_by(ScheduleItem.starts_at, ScheduleItem.id)
            .limit(limit)
            .offset(offset)
        )
        return list(rows.all()), int(total or 0)

    # --- create ------------------------------------------------------------------------------

    async def save(self, spec: ScheduleItemSpec, *, commit: bool = False) -> SaveResult:
        """Validate and insert ``spec``; return the existing item when its dedupe key is
        taken (``duplicate=True``), or restore a cancelled one (``reactivated=True``)."""
        tz = spec.timezone or await self._user_timezone()
        if not valid_zone(tz):
            raise ScheduleValidationError("Unknown time zone; use an IANA name like Asia/Dhaka.")
        title = clean_text(spec.title, MAX_TITLE)
        course_code = normalize_course_code(spec.course_code)
        course_name = clean_text(spec.course_name, 200)
        if title is None:
            title = " ".join(p for p in (course_code, course_name) if p) or None
            if title is not None and spec.kind == ScheduleItemKind.EXAM:
                title = f"{title} exam"
        if title is None:
            raise ScheduleValidationError(
                "A title is required (for an exam, the subject or course code)."
            )
        if not 0.0 <= spec.confidence <= 1.0:
            raise ScheduleValidationError("confidence must be between 0 and 1.")
        times = _compute_times(
            spec.kind,
            spec.date,
            spec.start_time,
            spec.end_time,
            spec.duration_minutes,
            spec.all_day,
            tz,
        )
        status_ = spec.status
        if spec.verification == Verification.EXTRACTED and status_ == ScheduleItemStatus.CONFIRMED:
            # Extracted facts are never confirmed until the user confirms them.
            status_ = ScheduleItemStatus.TENTATIVE
        warnings = list(times.warnings)
        if (times.ends_at or times.starts_at) < self.now() - timedelta(minutes=5):
            warnings.append("past_date")
        if spec.kind == ScheduleItemKind.EXAM and not times.time_known:
            warnings.append("time_missing")
        key = dedupe_key(
            spec.kind,
            course_code=course_code,
            title=title,
            local_date=times.local_date,
            start_time=times.start_time,
        )
        existing = await self._by_key(key)
        fields: dict[str, Any] = {
            "kind": spec.kind,
            "title": title,
            "course_code": course_code,
            "course_name": course_name,
            "starts_at": times.starts_at,
            "ends_at": times.ends_at,
            "all_day": times.all_day,
            "time_known": times.time_known,
            "timezone": tz,
            "location": clean_text(spec.location, MAX_LOCATION),
            "notes": clean_text(spec.notes, MAX_NOTES),
            "status": status_,
            "source": spec.source,
            "verification": spec.verification,
            "confidence": spec.confidence,
            "source_import_id": spec.source_import_id,
            "calendar_event_id": spec.calendar_event_id,
        }
        if existing is not None and existing.status != ScheduleItemStatus.CANCELLED:
            return SaveResult(
                item=existing, created=False, duplicate=True, warnings=tuple(warnings)
            )
        reactivated = existing is not None
        if existing is not None:
            for name, value in fields.items():
                setattr(existing, name, value)
            item = existing
            await self.session.flush()
        else:
            item = ScheduleItem(user_id=self.user_id, dedupe_key=key, **fields)
            try:
                async with self.session.begin_nested():
                    self.session.add(item)
                    await self.session.flush()
            except IntegrityError:
                # A concurrent save with the same key won.
                winner = await self._by_key(key)
                if winner is None:
                    raise
                return SaveResult(item=winner, created=False, duplicate=True)
        conflicts = await self._conflicts(item)
        await self._after_change(item, {times.local_date})
        reminders_created = 0
        if default_reminder_kind(item) is not None:
            reminders_created = await self._apply_default_reminders(item)
        if commit:
            await self.session.commit()
        logger.info(
            "schedule_item.saved",
            kind=item.kind.value,
            created=not reactivated,
            reactivated=reactivated,
        )
        return SaveResult(
            item=item,
            created=not reactivated,
            reactivated=reactivated,
            conflicts=tuple(conflicts),
            warnings=tuple(warnings),
            reminders_created=reminders_created,
        )

    # --- update ------------------------------------------------------------------------------

    def preview_update(self, item: ScheduleItem, patch: ScheduleItemPatch) -> dict[str, Any]:
        """The values ``update`` would store (validated; no writes)."""
        return self._patched_fields(item, patch)

    async def update(
        self,
        item_id: uuid.UUID,
        patch: ScheduleItemPatch,
        *,
        allow_fixed: bool,
        commit: bool = False,
    ) -> ScheduleItem:
        item = await self.get(item_id)
        if patch.is_empty():
            raise ScheduleValidationError("Nothing to change.")
        self.ensure_changeable(item, patch, allow_fixed=allow_fixed)
        old_date = item_local_parts(item)[0]
        old_times = (item.starts_at, item.ends_at, item.status)
        had_defaults = default_reminder_kind(item) is not None
        values = self._patched_fields(item, patch)
        if values["dedupe_key"] != item.dedupe_key:
            clash = await self._by_key(values["dedupe_key"])
            if clash is not None and clash.id != item.id:
                if clash.status != ScheduleItemStatus.CANCELLED:
                    raise DuplicateScheduleItemError(
                        "Another schedule item with the same details already exists.",
                        details={"item_id": str(clash.id)},
                    )
                # Free the key held by a cancelled twin.
                clash.dedupe_key = hashlib.sha256(f"cancelled:{clash.id}".encode()).hexdigest()
                await self.session.flush()
        for name, value in values.items():
            setattr(item, name, value)
        await self.session.flush()
        new_date = item_local_parts(item)[0]
        changed = old_times != (item.starts_at, item.ends_at, item.status)
        await self._after_change(item, {old_date, new_date}, target_changed=changed)
        if not had_defaults and default_reminder_kind(item) is not None:
            # Confirmed now (or now a kind with defaults): add its default reminders.
            await self._apply_default_reminders(item)
        if commit:
            await self.session.commit()
        logger.info("schedule_item.updated", kind=item.kind.value, allow_fixed=allow_fixed)
        return item

    async def cancel(
        self, item_id: uuid.UUID, *, allow_fixed: bool = False, commit: bool = False
    ) -> ScheduleItem:
        return await self.update(
            item_id,
            ScheduleItemPatch(status=ScheduleItemStatus.CANCELLED),
            allow_fixed=allow_fixed,
            commit=commit,
        )

    def ensure_changeable(
        self, item: ScheduleItem, patch: ScheduleItemPatch, *, allow_fixed: bool
    ) -> None:
        """FixedCommitmentError when ``patch`` would change a fixed commitment without
        approval. Marking one done once it has started is allowed."""
        if allow_fixed or not item.is_fixed_commitment:
            return
        only_done = (
            replace(patch, status=None).is_empty() and patch.status == ScheduleItemStatus.DONE
        )
        if only_done and as_utc(item.starts_at) <= self.now():
            return
        raise FixedCommitmentError(fixed_commitment_message(item.kind))

    def _patched_fields(self, item: ScheduleItem, patch: ScheduleItemPatch) -> dict[str, Any]:
        old_date, old_start, old_end, old_tz = item_local_parts(item)
        tz = patch.timezone or old_tz
        if not valid_zone(tz):
            raise ScheduleValidationError("Unknown time zone; use an IANA name like Asia/Dhaka.")
        kind = patch.kind or item.kind
        day = patch.date or old_date
        all_day = patch.all_day if patch.all_day is not None else item.all_day
        if patch.clear_times:
            start_time: time | None = None
            end_time: time | None = None
            duration: int | None = None
        else:
            start_time = patch.start_time if patch.start_time is not None else old_start
            duration = patch.duration_minutes
            end_time = patch.end_time
            if (
                end_time is None
                and duration is None
                and start_time is not None
                and old_start is not None
                and old_end is not None
                and item.ends_at is not None
            ):
                # Moving the date or the start keeps the length.
                length = as_utc(item.ends_at) - as_utc(item.starts_at)
                duration = max(1, int(length.total_seconds() // 60))
            if all_day:
                start_time, end_time, duration = None, None, None
        times = _compute_times(kind, day, start_time, end_time, duration, all_day, tz)
        title = clean_text(patch.title, MAX_TITLE) if patch.title is not None else item.title
        course_code = (
            normalize_course_code(patch.course_code)
            if patch.course_code is not None
            else item.course_code
        )
        status_ = patch.status or item.status
        verification = item.verification
        if (
            patch.status == ScheduleItemStatus.CONFIRMED
            and item.verification == Verification.EXTRACTED
        ):
            verification = Verification.USER_CONFIRMED
        return {
            "kind": kind,
            "title": title or item.title,
            "course_code": course_code,
            "course_name": clean_text(patch.course_name, 200)
            if patch.course_name is not None
            else item.course_name,
            "starts_at": times.starts_at,
            "ends_at": times.ends_at,
            "all_day": times.all_day,
            "time_known": times.time_known,
            "timezone": tz,
            "location": clean_text(patch.location, MAX_LOCATION)
            if patch.location is not None
            else item.location,
            "notes": clean_text(patch.notes, MAX_NOTES) if patch.notes is not None else item.notes,
            "status": status_,
            "verification": verification,
            "dedupe_key": dedupe_key(
                kind,
                course_code=course_code,
                title=title or item.title,
                local_date=times.local_date,
                start_time=times.start_time,
            ),
        }

    # --- helpers -----------------------------------------------------------------------------

    async def _user_timezone(self) -> str:
        from app.scheduling.conflicts import user_timezone

        return await user_timezone(self.session, self.settings, self.user_id)

    async def _by_key(self, key: str) -> ScheduleItem | None:
        item: ScheduleItem | None = await self.session.scalar(
            select(ScheduleItem).where(
                ScheduleItem.user_id == self.user_id, ScheduleItem.dedupe_key == key
            )
        )
        return item

    async def _conflicts(self, item: ScheduleItem) -> list[Interval]:
        from app.scheduling.conflicts import item_interval

        interval = item_interval(item)
        if interval is None:
            return []
        return [
            i
            for i in await busy_intervals(
                self.session,
                self.settings,
                self.user_id,
                interval.start,
                interval.end,
                exclude=frozenset({("schedule_item", item.id)}),
            )
            if i.overlaps(interval.start, interval.end)
        ]

    async def _after_change(
        self, item: ScheduleItem, days: set[date], *, target_changed: bool = False
    ) -> None:
        await mark_plans_dirty(self.session, self.user_id, from_day=min(days), now=self.now())
        if target_changed:
            await reminder_hooks.on_target_changed(
                self.session,
                self.settings,
                self.user_id,
                TargetRef(ReminderTargetType.SCHEDULE_ITEM, item.id),
                now=self.now(),
            )

    async def _apply_default_reminders(self, item: ScheduleItem) -> int:
        """Default reminders (D.2) for an item that is newly saved or newly confirmed, when
        the reminder service is available. A failure never undoes the save or update."""
        kind = default_reminder_kind(item)
        if kind is None:
            return 0
        try:
            module = importlib.import_module("app.reminders.service")
        except ImportError:
            return 0
        service_cls = getattr(module, "ReminderService", None)
        if service_cls is None:
            return 0
        try:
            async with self.session.begin_nested():
                service = service_cls(self.session, self.settings, self.user_id, now=self.now)
                created = await service.apply_defaults(
                    TargetRef(ReminderTargetType.SCHEDULE_ITEM, item.id), kind
                )
        except Exception as exc:
            logger.warning("schedule_item.default_reminders_failed", error_type=type(exc).__name__)
            return 0
        return len(created) if isinstance(created, list | tuple) else 0

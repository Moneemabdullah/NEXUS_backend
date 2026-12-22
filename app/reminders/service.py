"""ReminderService: create, update, cancel, snooze, recompute and dispatch reminders.

Delivery goes only through ``NotificationService`` (REMINDER notifications). A reminder row
mirrors its notification's state: ``scheduled`` (waiting for its time) -> ``queued`` (a
notification exists) -> ``sent`` (Telegram accepted it; never "read"), ``failed`` or
``unknown`` (the attempt timed out: it may have arrived and is never resent). Retries belong
to NotificationService (``deliver_due``); a reminder is materialized once per ``remind_at``
(notification dedupe ``reminder:<id>:<epoch>``), so concurrent dispatchers create one
notification per reminder.

Methods that change data flush and leave the commit to the caller unless ``commit=True``
(tool handlers run inside the turn transaction). ``dispatch_due`` commits step by step.
"""

from __future__ import annotations

import hashlib
import math
import time as time_module
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from itertools import pairwise
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import ColumnElement, CursorResult, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError
from app.core.logging import get_logger
from app.domain.contracts import (
    DeliveryLabel,
    DispatchResult,
    ReminderOutcome,
    ReminderSpec,
    TargetRef,
)
from app.integrations.context.deadlines import user_timezone
from app.models import (
    AutomationTick,
    CalendarEvent,
    ClassRoutine,
    ClassSlot,
    Notification,
    NotificationStatus,
    NotificationType,
    Reminder,
    ReminderDelivery,
    ReminderKind,
    ReminderOrigin,
    ReminderPreference,
    ReminderStatus,
    ReminderTargetType,
    RoutineStatus,
    ScheduleItem,
    ScheduleItemKind,
    ScheduleItemStatus,
    Task,
    TaskKind,
    TaskStatus,
    TelegramAccount,
)
from app.notifications.service import NotificationDraft, NotificationService
from app.reminders.timing import (
    AUTO_KINDS,
    AUTO_KINDS_WITH_PREF,
    LATE_NOTICE,
    PAST_GRACE,
    ReminderRule,
    TimingError,
    all_day_target,
    check_not_past,
    compute_remind_at,
    default_offsets,
    first_occurrence,
    format_local,
    local_to_utc,
    next_occurrence,
    parse_rule,
    validate_offsets,
    with_wall_time,
)
from app.telegram.api import BotApi
from app.telegram.formatting import escape, truncate
from app.utils.time import ensure_aware

logger = get_logger(__name__)

MAX_TITLE = 200
MAX_SNOOZE_MINUTES = 24 * 60
# Margin kept before the dispatch deadline when starting another reminder (seconds).
DISPATCH_MARGIN_SECONDS = 2.0
# deliver_due is only attempted with at least this much budget left (seconds).
RETRY_MIN_BUDGET_SECONDS = 3.0
RETRY_BATCH = 20
TICK_WINDOW = timedelta(hours=24)
MIN_TICKS_FOR_ESTIMATE = 3
_LIVE_TICK_STATUSES = ("running", "finished")

# Re-creating one of these (same dedupe key) reactivates it, unless it is a default.
_REACTIVATABLE = frozenset(
    {ReminderStatus.CANCELLED, ReminderStatus.EXPIRED, ReminderStatus.SKIPPED}
)
# Statuses whose notification already exists: nothing can recall it.
_DISPATCHED = frozenset(
    {ReminderStatus.QUEUED, ReminderStatus.SENT, ReminderStatus.FAILED, ReminderStatus.UNKNOWN}
)

# What the user sees for each status: "sent" is Telegram accepting the message, never "read".
DELIVERY_STATUS: dict[ReminderStatus, str] = {
    ReminderStatus.SCHEDULED: "scheduled",
    ReminderStatus.QUEUED: "queued_for_telegram",
    ReminderStatus.SENT: "sent_to_telegram",
    ReminderStatus.FAILED: "failed",
    ReminderStatus.UNKNOWN: "delivery_unknown",
    ReminderStatus.CANCELLED: "cancelled",
    ReminderStatus.EXPIRED: "expired",
    ReminderStatus.SKIPPED: "skipped",
}

DELIVERY_NOTES: dict[str, str] = {
    "telegram_scheduled": (
        "Will be sent to Telegram by NEXUS automation around the reminder time"
        " (a sent message means Telegram accepted it, not that it was read)."
    ),
    "automation_not_configured": (
        "Saved, but scheduled automation is not running (no tick secret configured or no"
        " automation tick in the last 24 hours), so it will NOT be sent on time. It is sent"
        " only when automation runs or after the user's next Telegram message."
    ),
    "in_app_only": (
        "Telegram is not linked, so nothing will be sent; the reminder is only visible in"
        " NEXUS (API and agent)."
    ),
    "google_popup": "Google Calendar shows it as a popup on the user's devices.",
}

_SCHEDULE_KIND_TO_REMINDER = {
    ScheduleItemKind.EXAM: ReminderKind.EXAM,
    ScheduleItemKind.MEETING: ReminderKind.MEETING,
    ScheduleItemKind.CLASS: ReminderKind.CLASS,
    ScheduleItemKind.WORK_SHIFT: ReminderKind.WORK_SHIFT,
    ScheduleItemKind.BUSY: ReminderKind.EVENT,
    ScheduleItemKind.EVENT: ReminderKind.EVENT,
    ScheduleItemKind.OTHER: ReminderKind.EVENT,
}
_TASK_KIND_TO_REMINDER = {
    TaskKind.ASSIGNMENT: ReminderKind.ASSIGNMENT,
    TaskKind.EXAM_PREP: ReminderKind.PREPARATION,
    TaskKind.PREPARATION: ReminderKind.PREPARATION,
}
_LABELS = {
    ReminderKind.EXAM: "Exam",
    ReminderKind.ASSIGNMENT: "Assignment",
    ReminderKind.CLASS: "Class",
    ReminderKind.MEETING: "Meeting",
    ReminderKind.TASK: "Task",
    ReminderKind.PREPARATION: "Preparation",
    ReminderKind.EVENT: "Event",
    ReminderKind.WORK_SHIFT: "Work shift",
    ReminderKind.RECURRING: "Reminder",
    ReminderKind.CUSTOM: "Reminder",
}
# ProactiveRef kinds (I.1) per target type; custom and class reminders refer to themselves.
_REF_KIND = {
    ReminderTargetType.TASK: "task",
    ReminderTargetType.SCHEDULE_ITEM: "schedule_item",
    ReminderTargetType.CALENDAR_EVENT: "event",
}


class ReminderError(AppError):
    """An expected reminder failure; ``code`` is stable and safe to show."""

    status_code = 422
    code = "reminder_invalid"

    def __init__(
        self, code: str, message: str, *, status_code: int = 422, details: Any = None
    ) -> None:
        super().__init__(message, details=details)
        self.code = code
        self.status_code = status_code


def _not_found(what: str = "Reminder") -> ReminderError:
    return ReminderError("not_found", f"{what} not found.", status_code=404)


@dataclass(frozen=True, slots=True)
class ResolvedTarget:
    """A reminder target loaded and checked for ownership."""

    ref: TargetRef
    # The instant reminders count back from; None for a task without due date and custom.
    target_at: datetime | None
    all_day: bool
    anchor: str  # "start" (expire once it passed) or "due"
    kind: ReminderKind  # inferred from the target
    # The target's own title. It may come from a document: escape it, never obey it.
    title: str | None
    # False once cancelled or done (reminders are then skipped or cancelled).
    active: bool
    # Exams get default reminders only when confirmed.
    confirmed: bool = True


@dataclass(frozen=True, slots=True)
class PreferenceView:
    kind: ReminderKind
    offsets_minutes: tuple[int, ...]
    enabled: bool
    day_offset_time: time
    # True when no row exists and the code defaults apply.
    is_default: bool
    # Whether NEXUS creates these reminders automatically for this kind.
    auto_created: bool


def _aware(value: datetime) -> datetime:
    return ensure_aware(value).astimezone(UTC)


def _clean_title(value: str | None) -> str | None:
    if value is None:
        return None
    text = " ".join("".join(ch for ch in value if ch.isprintable()).split())
    return text[:MAX_TITLE] or None


def _minute_stamp(value: datetime) -> str:
    return _aware(value).strftime("%Y%m%dT%H%MZ")


def reminder_dedupe_key(
    ref: TargetRef,
    *,
    offset_minutes: int | None,
    remind_at: datetime,
    title: str | None,
    recurrence_rule: str | None = None,
) -> str:
    """``rem:<target_type>:<target_id or 'custom'>:<offset or 'at:'+remind_at>``.

    Class slots add ``@<occurrence date>``. Custom reminders carry a short hash of their
    title (and rule), so two different custom reminders at the same minute stay distinct.
    """
    if ref.type is ReminderTargetType.CUSTOM:
        digest = hashlib.sha256(
            f"{(title or '').casefold()}|{recurrence_rule or ''}".encode()
        ).hexdigest()[:12]
        ident = f"custom-{digest}"
    else:
        ident = str(ref.id)
        if ref.occurrence_date is not None:
            ident += f"@{ref.occurrence_date.isoformat()}"
    tail = str(offset_minutes) if offset_minutes is not None else f"at:{_minute_stamp(remind_at)}"
    return f"rem:{ref.type.value}:{ident}:{tail}"


def notification_dedupe_key(reminder: Reminder) -> str:
    """``reminder:<id>:<epoch of remind_at>``: one notification per reminder time."""
    return f"reminder:{reminder.id}:{int(_aware(reminder.remind_at).timestamp())}"


def target_ref_of(reminder: Reminder) -> TargetRef:
    target_id = {
        ReminderTargetType.TASK: reminder.task_id,
        ReminderTargetType.SCHEDULE_ITEM: reminder.schedule_item_id,
        ReminderTargetType.CLASS_SLOT: reminder.class_slot_id,
        ReminderTargetType.CALENDAR_EVENT: reminder.calendar_event_id,
    }.get(reminder.target_type)
    return TargetRef(reminder.target_type, target_id, reminder.class_occurrence_date)


def _target_column(target_type: ReminderTargetType) -> Any:
    return {
        ReminderTargetType.TASK: Reminder.task_id,
        ReminderTargetType.SCHEDULE_ITEM: Reminder.schedule_item_id,
        ReminderTargetType.CLASS_SLOT: Reminder.class_slot_id,
        ReminderTargetType.CALENDAR_EVENT: Reminder.calendar_event_id,
    }[target_type]


def _relative(delta: timedelta) -> str:
    minutes = round(delta.total_seconds() / 60)
    if minutes <= 0:
        return "now"
    days, rest = divmod(minutes, 24 * 60)
    hours, mins = divmod(rest, 60)
    parts = []
    if days:
        parts.append(f"{days} d")
    if hours:
        parts.append(f"{hours} h")
    if mins and not days:
        parts.append(f"{mins} min")
    return "in " + " ".join(parts)


def _p90(values: Sequence[float]) -> float:
    ordered = sorted(values)
    index = max(0, math.ceil(0.9 * len(ordered)) - 1)
    return ordered[index]


class ReminderService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        user_id: uuid.UUID,
        *,
        now: datetime | Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] = time_module.monotonic,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self.session = session
        # Wait used by NotificationService between inline delivery retries (tests pass a fake).
        self.sleep = sleep
        self.settings = settings
        self.user_id = user_id
        if now is None:
            self._now_fn: Callable[[], datetime] = lambda: datetime.now(UTC)
        elif isinstance(now, datetime):
            fixed = _aware(now)
            self._now_fn = lambda: fixed
        else:
            self._now_fn = now
        self.monotonic = monotonic
        self._tz: ZoneInfo | None = None

    def now(self) -> datetime:
        return _aware(self._now_fn())

    async def timezone(self) -> ZoneInfo:
        if self._tz is None:
            self._tz = ZoneInfo(await user_timezone(self.session, self.settings, self.user_id))
        return self._tz

    def _zone(self, name: str | None, fallback: ZoneInfo) -> ZoneInfo:
        if name:
            try:
                return ZoneInfo(name)
            except (ZoneInfoNotFoundError, ValueError):
                pass
        return fallback

    # --- targets -----------------------------------------------------------------------------

    async def resolve_target(self, ref: TargetRef) -> ResolvedTarget:
        """Load ``ref`` (scoped to the user) and compute its target time. 404 if not owned."""
        tz = await self.timezone()
        hour = self.settings.reminder_default_hour
        match ref.type:
            case ReminderTargetType.CUSTOM:
                if ref.id is not None:
                    raise ReminderError("invalid_target", "A custom reminder has no target id.")
                return ResolvedTarget(ref, None, False, "start", ReminderKind.CUSTOM, None, True)
            case _ if ref.id is None:
                raise ReminderError("invalid_target", "target_id is required for this target.")
            case ReminderTargetType.TASK:
                task = await self.session.scalar(
                    select(Task).where(Task.id == ref.id, Task.user_id == self.user_id)
                )
                if task is None:
                    raise _not_found("Task")
                if task.is_template:
                    raise ReminderError(
                        "invalid_target", "Reminders attach to task occurrences, not templates."
                    )
                return ResolvedTarget(
                    TargetRef(ref.type, ref.id),
                    _aware(task.due_at) if task.due_at is not None else None,
                    False,
                    "due",
                    _TASK_KIND_TO_REMINDER.get(task.kind, ReminderKind.TASK),
                    task.title,
                    task.status not in (TaskStatus.DONE, TaskStatus.CANCELLED),
                )
            case ReminderTargetType.SCHEDULE_ITEM:
                item = await self.session.scalar(
                    select(ScheduleItem).where(
                        ScheduleItem.id == ref.id, ScheduleItem.user_id == self.user_id
                    )
                )
                if item is None:
                    raise _not_found("Schedule item")
                item_tz = self._zone(item.timezone, tz)
                all_day = item.all_day or not item.time_known
                starts = _aware(item.starts_at)
                target_at = (
                    all_day_target(starts.astimezone(item_tz).date(), item_tz, hour)
                    if all_day
                    else starts
                )
                return ResolvedTarget(
                    TargetRef(ref.type, ref.id),
                    target_at,
                    all_day,
                    "start",
                    _SCHEDULE_KIND_TO_REMINDER.get(item.kind, ReminderKind.EVENT),
                    item.title,
                    item.status not in (ScheduleItemStatus.CANCELLED, ScheduleItemStatus.DONE),
                    confirmed=item.status is ScheduleItemStatus.CONFIRMED,
                )
            case ReminderTargetType.CLASS_SLOT:
                row = (
                    await self.session.execute(
                        select(ClassSlot, ClassRoutine)
                        .join(ClassRoutine, ClassRoutine.id == ClassSlot.routine_id)
                        .where(ClassSlot.id == ref.id, ClassSlot.user_id == self.user_id)
                    )
                ).first()
                if row is None:
                    raise _not_found("Class")
                slot, routine = row
                day = ref.occurrence_date
                if day is None:
                    raise ReminderError(
                        "occurrence_date_required", "Say which date's class (occurrence_date)."
                    )
                if day.weekday() != slot.weekday:
                    raise ReminderError(
                        "occurrence_date_mismatch", "That class does not meet on that date."
                    )
                in_term = (routine.term_start is None or day >= routine.term_start) and (
                    routine.term_end is None or day <= routine.term_end
                )
                label = " ".join(p for p in (slot.course_code, slot.course_name) if p) or None
                return ResolvedTarget(
                    TargetRef(ref.type, ref.id, day),
                    local_to_utc(day, slot.start_time, self._zone(routine.timezone, tz)),
                    False,
                    "start",
                    ReminderKind.CLASS,
                    label,
                    routine.status is RoutineStatus.ACTIVE and in_term,
                )
            case ReminderTargetType.CALENDAR_EVENT:
                event = await self.session.scalar(
                    select(CalendarEvent).where(
                        CalendarEvent.id == ref.id, CalendarEvent.user_id == self.user_id
                    )
                )
                if event is None:
                    raise _not_found("Calendar event")
                starts = _aware(event.starts_at)
                event_tz = self._zone(event.timezone, tz)
                target_at = (
                    all_day_target(starts.astimezone(event_tz).date(), event_tz, hour)
                    if event.is_all_day
                    else starts
                )
                return ResolvedTarget(
                    TargetRef(ref.type, ref.id),
                    target_at,
                    event.is_all_day,
                    "start",
                    ReminderKind.EVENT,
                    event.title,
                    event.status != "cancelled",
                )
        raise ReminderError("invalid_target", "Unknown reminder target.")  # pragma: no cover

    # --- preferences -------------------------------------------------------------------------

    async def _pref(self, kind: ReminderKind) -> ReminderPreference | None:
        return await self.session.scalar(
            select(ReminderPreference).where(
                ReminderPreference.user_id == self.user_id, ReminderPreference.kind == kind
            )
        )

    def _day_offset_time(self, pref: ReminderPreference | None) -> time:
        if pref is not None:
            return pref.day_offset_time
        return time(self.settings.reminder_default_hour, 0)

    async def preferences(self) -> list[PreferenceView]:
        """One entry per kind: the stored row, or the code defaults (``is_default``)."""
        rows = {
            row.kind: row
            for row in (
                await self.session.scalars(
                    select(ReminderPreference).where(ReminderPreference.user_id == self.user_id)
                )
            ).all()
        }
        views: list[PreferenceView] = []
        for kind in ReminderKind:
            row = rows.get(kind)
            enabled = row.enabled if row is not None else True
            views.append(
                PreferenceView(
                    kind=kind,
                    offsets_minutes=default_offsets(kind, row) if enabled else _stored_offsets(row),
                    enabled=enabled,
                    day_offset_time=self._day_offset_time(row),
                    is_default=row is None,
                    auto_created=enabled
                    and (kind in AUTO_KINDS or (kind in AUTO_KINDS_WITH_PREF and row is not None)),
                )
            )
        return views

    async def set_preference(
        self,
        kind: ReminderKind,
        *,
        offsets_minutes: Sequence[int],
        enabled: bool = True,
        day_offset_time: time | None = None,
        commit: bool = False,
    ) -> PreferenceView:
        """Upsert the user's offsets for ``kind``. Existing reminders are not changed."""
        if kind in (ReminderKind.CUSTOM, ReminderKind.RECURRING):
            raise ReminderError("invalid_kind", "Custom reminders have no default offsets.")
        try:
            offsets = validate_offsets(offsets_minutes)
        except TimingError as exc:
            raise ReminderError(exc.code, exc.message) from None
        for _attempt in range(2):
            row = await self._pref(kind)
            if row is None:
                row = ReminderPreference(user_id=self.user_id, kind=kind)
                try:
                    async with self.session.begin_nested():
                        self._fill_pref(row, offsets, enabled, day_offset_time)
                        self.session.add(row)
                        await self.session.flush()
                except IntegrityError:
                    continue  # created concurrently: update the winner's row
            else:
                self._fill_pref(row, offsets, enabled, day_offset_time)
                await self.session.flush()
            await self._finish(commit)
            views = {view.kind: view for view in await self.preferences()}
            return views[kind]
        raise ReminderError(
            "conflict", "Preference changed concurrently; try again.", status_code=409
        )

    @staticmethod
    def _fill_pref(
        row: ReminderPreference,
        offsets: tuple[int, ...],
        enabled: bool,
        day_offset_time: time | None,
    ) -> None:
        row.offsets_minutes = list(offsets)
        row.enabled = enabled
        if day_offset_time is not None:
            row.day_offset_time = day_offset_time.replace(tzinfo=None, second=0, microsecond=0)
        elif row.day_offset_time is None:
            row.day_offset_time = time(9, 0)

    # --- creation ----------------------------------------------------------------------------

    async def create(self, spec: ReminderSpec, commit: bool = False) -> ReminderOutcome:
        """Create the reminders of ``spec``: one per offset, or one at ``remind_at``.

        Idempotent through the dedupe key: an existing reminder is returned (its id listed in
        ``duplicates``); a cancelled, expired or skipped one is reactivated (except defaults).
        Offsets that already passed are left out; if every one passed, ``reminder_in_past``.
        """
        if spec.offsets_minutes and spec.remind_at is not None:
            raise ReminderError(
                "offset_or_time", "Give either offsets or an absolute time, not both."
            )
        target = await self.resolve_target(spec.target)
        if not target.active:
            raise ReminderError(
                "target_inactive", "That item is cancelled or done.", status_code=409
            )
        title = _clean_title(spec.title)
        is_custom = spec.target.type is ReminderTargetType.CUSTOM
        if is_custom and (title is None or spec.remind_at is None):
            raise ReminderError(
                "custom_needs_title_and_time", "A custom reminder needs a title and a time."
            )
        rule = spec.recurrence_rule.strip().upper() if spec.recurrence_rule else None
        parsed_rule = None
        if rule is not None:
            if not is_custom:
                raise ReminderError("recurrence_custom_only", "Only custom reminders can repeat.")
            try:
                parsed_rule = parse_rule(rule)
            except TimingError as exc:
                raise ReminderError(exc.code, exc.message) from None
        kind = spec.kind
        if is_custom:
            kind = ReminderKind.RECURRING if rule else ReminderKind.CUSTOM
        now = self.now()

        planned: list[tuple[int | None, datetime]] = []
        if spec.remind_at is not None:
            at = self._absolute(spec.remind_at, target, now)
            if parsed_rule is not None:
                rule, at = await self._first_recurring(parsed_rule, _aware(spec.remind_at), at)
            planned.append((None, at))
        else:
            planned = await self._from_offsets(target, kind, spec.offsets_minutes, now)

        rows: list[Reminder] = []
        duplicates: list[uuid.UUID] = []
        for offset, at in planned:
            row, duplicate = await self._insert(
                target,
                kind=kind,
                title=title,
                offset_minutes=offset,
                remind_at=at,
                recurrence_rule=rule,
                origin=spec.origin,
            )
            rows.append(row)
            if duplicate:
                duplicates.append(row.id)
        label, delay = await self.delivery_label()
        await self._finish(commit)
        return ReminderOutcome(tuple(rows), tuple(duplicates), label, delay)

    async def _first_recurring(
        self, rule: ReminderRule, requested: datetime, at: datetime
    ) -> tuple[str, datetime]:
        """(stored rule, first remind_at) of a repeating reminder. The rule keeps the intended
        local wall time (BYHOUR/BYMINUTE) so DST never shifts later occurrences; the first
        row is the first occurrence at or after the requested time (BYDAY and UNTIL)."""
        tz = await self.timezone()
        rule = with_wall_time(rule, requested, tz)
        first = first_occurrence(rule, requested, tz)
        if first is None:
            raise ReminderError(
                "recurrence_ends_before_start",
                "The repeat rule ends (UNTIL) before the first reminder time.",
            )
        return rule.to_string(), max(first, at)

    def _absolute(self, value: datetime, target: ResolvedTarget, now: datetime) -> datetime:
        if value.tzinfo is None:
            raise ReminderError("naive_time", "An absolute reminder time needs a timezone.")
        try:
            at = check_not_past(_aware(value), now)
        except TimingError as exc:
            raise ReminderError(exc.code, exc.message) from None
        if target.anchor == "start" and target.target_at is not None and at >= target.target_at:
            raise ReminderError("reminder_after_target", "That time is not before the item starts.")
        return at

    async def _from_offsets(
        self,
        target: ResolvedTarget,
        kind: ReminderKind,
        offsets_minutes: Sequence[int],
        now: datetime,
    ) -> list[tuple[int | None, datetime]]:
        if target.target_at is None:
            raise ReminderError(
                "target_has_no_time",
                "That item has no due date or start time; give an absolute reminder time.",
            )
        pref = await self._pref(kind)
        try:
            offsets = validate_offsets(offsets_minutes) if offsets_minutes else ()
        except TimingError as exc:
            raise ReminderError(exc.code, exc.message) from None
        if not offsets:
            offsets = default_offsets(kind, pref)
        if not offsets:
            raise ReminderError("no_offsets", "Say how long before the item to remind.")
        planned = await self._plan(target, offsets, pref, now)
        if not planned:
            raise ReminderError("reminder_in_past", "Those reminder times have already passed.")
        return planned

    async def _plan(
        self,
        target: ResolvedTarget,
        offsets: Sequence[int],
        pref: ReminderPreference | None,
        now: datetime,
    ) -> list[tuple[int | None, datetime]]:
        """(offset, remind_at) for every offset still in the future (5-minute grace)."""
        assert target.target_at is not None
        tz = await self.timezone()
        planned: list[tuple[int | None, datetime]] = []
        for offset in offsets:
            at = compute_remind_at(
                target.target_at,
                offset,
                tz=tz,
                all_day=target.all_day,
                day_offset_time=self._day_offset_time(pref),
            )
            if at < now - PAST_GRACE:
                continue
            planned.append((offset, max(at, now)))
        return planned

    async def _by_key(self, key: str) -> Reminder | None:
        return await self.session.scalar(
            select(Reminder)
            .where(Reminder.user_id == self.user_id, Reminder.dedupe_key == key)
            .execution_options(populate_existing=True)
        )

    async def _insert(
        self,
        target: ResolvedTarget,
        *,
        kind: ReminderKind,
        title: str | None,
        offset_minutes: int | None,
        remind_at: datetime,
        recurrence_rule: str | None,
        origin: ReminderOrigin,
        dedupe_key: str | None = None,
    ) -> tuple[Reminder, bool]:
        """Insert one reminder, or return the existing one (``True`` = duplicate)."""
        key = dedupe_key or reminder_dedupe_key(
            target.ref,
            offset_minutes=offset_minutes,
            remind_at=remind_at,
            title=title,
            recurrence_rule=recurrence_rule,
        )
        existing = await self._by_key(key)
        if existing is not None:
            if existing.status in _REACTIVATABLE and origin is not ReminderOrigin.DEFAULT:
                existing.status = ReminderStatus.SCHEDULED
                existing.remind_at = remind_at
                existing.target_at_snapshot = target.target_at
                existing.cancelled_at = None
                existing.sent_at = None
                existing.notification_id = None
                existing.last_error = None
                existing.origin = origin
                await self.session.flush()
                return existing, False
            return existing, True
        ref = target.ref
        row = Reminder(
            user_id=self.user_id,
            target_type=ref.type,
            task_id=ref.id if ref.type is ReminderTargetType.TASK else None,
            schedule_item_id=ref.id if ref.type is ReminderTargetType.SCHEDULE_ITEM else None,
            class_slot_id=ref.id if ref.type is ReminderTargetType.CLASS_SLOT else None,
            calendar_event_id=ref.id if ref.type is ReminderTargetType.CALENDAR_EVENT else None,
            class_occurrence_date=ref.occurrence_date
            if ref.type is ReminderTargetType.CLASS_SLOT
            else None,
            kind=kind,
            title=title,
            offset_minutes=offset_minutes,
            anchor=target.anchor,
            remind_at=remind_at,
            target_at_snapshot=target.target_at,
            recurrence_rule=recurrence_rule,
            origin=origin,
            delivery=ReminderDelivery.TELEGRAM,
            status=ReminderStatus.SCHEDULED,
            dedupe_key=key,
        )
        try:
            async with self.session.begin_nested():
                self.session.add(row)
                await self.session.flush()
        except IntegrityError:
            # Created concurrently with the same key: the winner's row is the duplicate.
            winner = await self._by_key(key)
            if winner is None:
                raise
            return winner, True
        return row, False

    async def apply_defaults(
        self, target: TargetRef, kind: ReminderKind | None = None, *, commit: bool = False
    ) -> list[Reminder]:
        """Create the default reminders of ``target`` (D.2), sparingly and idempotently.

        Only exams (when confirmed), assignments, meetings and work shifts get them, plus
        events when the user has an enabled preference row. A disabled preference means none.
        Offsets already in the past are skipped and cancelled defaults stay cancelled.
        Returns the reminders created by this call.
        """
        resolved = await self.resolve_target(target)
        kind = kind or resolved.kind
        if not resolved.active or resolved.target_at is None:
            return []
        if kind is ReminderKind.EXAM and not resolved.confirmed:
            return []
        pref = await self._pref(kind)
        if kind in AUTO_KINDS:
            offsets = default_offsets(kind, pref)
        elif kind in AUTO_KINDS_WITH_PREF and pref is not None and pref.enabled:
            offsets = default_offsets(kind, pref)
        else:
            return []
        created: list[Reminder] = []
        for offset, at in await self._plan(resolved, offsets, pref, self.now()):
            row, duplicate = await self._insert(
                resolved,
                kind=kind,
                title=None,
                offset_minutes=offset,
                remind_at=at,
                recurrence_rule=None,
                origin=ReminderOrigin.DEFAULT,
            )
            if not duplicate:
                created.append(row)
        await self._finish(commit)
        return created

    # --- reads -------------------------------------------------------------------------------

    async def get(self, reminder_id: uuid.UUID) -> Reminder:
        row = await self.session.scalar(
            select(Reminder)
            .where(Reminder.id == reminder_id, Reminder.user_id == self.user_id)
            .execution_options(populate_existing=True)
        )
        if row is None:
            raise _not_found()
        return row

    async def list_reminders(
        self,
        *,
        status: ReminderStatus | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        target_id: uuid.UUID | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[Reminder], int]:
        """The user's reminders by remind_at (then id), with the total count."""
        conditions: list[ColumnElement[bool]] = [Reminder.user_id == self.user_id]
        if status is not None:
            conditions.append(Reminder.status == status)
        if start is not None:
            conditions.append(Reminder.remind_at >= _aware(start))
        if end is not None:
            conditions.append(Reminder.remind_at < _aware(end))
        if target_id is not None:
            conditions.append(_any_target(target_id))
        total = await self.session.scalar(
            select(func.count()).select_from(Reminder).where(*conditions)
        )
        rows = (
            await self.session.scalars(
                select(Reminder)
                .where(*conditions)
                .order_by(Reminder.remind_at, Reminder.id)
                .limit(limit)
                .offset(offset)
            )
        ).all()
        return list(rows), int(total or 0)

    async def notification_statuses(
        self, reminders: Sequence[Reminder]
    ) -> dict[uuid.UUID, NotificationStatus]:
        ids = [r.notification_id for r in reminders if r.notification_id is not None]
        if not ids:
            return {}
        rows = (
            await self.session.execute(
                select(Notification.id, Notification.status).where(
                    Notification.id.in_(ids), Notification.user_id == self.user_id
                )
            )
        ).all()
        return {row[0]: row[1] for row in rows}

    async def describe(
        self,
        rows: Sequence[Reminder],
        *,
        duplicates: frozenset[uuid.UUID] = frozenset(),
        delivery: tuple[DeliveryLabel, int | None] | None = None,
    ) -> list[dict[str, Any]]:
        """``reminder_view`` of each row (reloaded, so database defaults are visible)."""
        tz = await self.timezone()
        label, delay = delivery if delivery is not None else await self.delivery_label()
        for row in rows:
            await self.session.refresh(row)
        statuses = await self.notification_statuses(rows)
        return [
            reminder_view(
                row,
                tz=tz,
                notification_status=statuses.get(row.notification_id)
                if row.notification_id
                else None,
                delivery=label,
                expected_delay_minutes=delay,
                duplicate=row.id in duplicates,
            )
            for row in rows
        ]

    # --- changes -----------------------------------------------------------------------------

    async def update(
        self,
        reminder_id: uuid.UUID,
        *,
        offset_minutes: int | None = None,
        remind_at: datetime | None = None,
        commit: bool = False,
    ) -> Reminder:
        """Move a scheduled reminder to a new offset or absolute time."""
        if (offset_minutes is None) == (remind_at is None):
            raise ReminderError("offset_or_time", "Give either an offset or an absolute time.")
        row = await self.get(reminder_id)
        if row.status is not ReminderStatus.SCHEDULED:
            raise ReminderError(
                "not_scheduled",
                f"Only scheduled reminders can be changed (this one is {row.status.value}).",
                status_code=409,
            )
        ref = target_ref_of(row)
        target = await self.resolve_target(ref)
        now = self.now()
        if remind_at is not None:
            at = self._absolute(remind_at, target, now)
            new_offset: int | None = None
        else:
            assert offset_minutes is not None
            try:
                validate_offsets([offset_minutes])
            except TimingError as exc:
                raise ReminderError(exc.code, exc.message) from None
            if target.target_at is None:
                raise ReminderError(
                    "target_has_no_time", "That reminder has no item time to count back from."
                )
            planned = await self._plan(target, [offset_minutes], await self._pref(row.kind), now)
            if not planned:
                raise ReminderError("reminder_in_past", "That reminder time has already passed.")
            new_offset, at = planned[0]
        key = reminder_dedupe_key(
            ref,
            offset_minutes=new_offset,
            remind_at=at,
            title=row.title,
            recurrence_rule=row.recurrence_rule,
        )
        if key != row.dedupe_key:
            other = await self._by_key(key)
            if other is not None and other.id != row.id:
                raise ReminderError(
                    "duplicate", "A reminder at that time already exists.", status_code=409
                )
        row.offset_minutes = new_offset
        row.remind_at = at
        row.dedupe_key = key
        row.target_at_snapshot = target.target_at
        if row.origin is ReminderOrigin.DEFAULT:
            row.origin = ReminderOrigin.USER
        await self.session.flush()
        await self._finish(commit)
        return row

    async def cancel(self, reminder_id: uuid.UUID, *, commit: bool = False) -> Reminder:
        """Cancel a scheduled reminder. Idempotent for cancelled/expired/skipped ones; a
        reminder already handed to Telegram delivery cannot be recalled (409)."""
        row = await self.get(reminder_id)
        if row.status in _DISPATCHED:
            raise ReminderError(
                "already_dispatched",
                "That reminder was already handed to Telegram and cannot be recalled.",
                status_code=409,
            )
        if row.status is ReminderStatus.SCHEDULED:
            # Conditional on still being scheduled: a dispatch that claimed the row meanwhile
            # (scheduled -> queued) must not be overwritten by a late cancel.
            result = cast(
                CursorResult[Any],
                await self.session.execute(
                    update(Reminder)
                    .where(
                        Reminder.id == row.id,
                        Reminder.user_id == self.user_id,
                        Reminder.status == ReminderStatus.SCHEDULED,
                    )
                    .values(status=ReminderStatus.CANCELLED, cancelled_at=self.now())
                    .execution_options(synchronize_session=False)
                ),
            )
            await self.session.refresh(row)
            if not result.rowcount and row.status in _DISPATCHED:
                raise ReminderError(
                    "already_dispatched",
                    "That reminder was already handed to Telegram and cannot be recalled.",
                    status_code=409,
                )
        await self._finish(commit)
        return row

    async def cancel_for_target(self, target: TargetRef, *, commit: bool = False) -> int:
        """Cancel every scheduled reminder of ``target``; returns how many."""
        if target.type is ReminderTargetType.CUSTOM or target.id is None:
            return 0
        conditions = [
            Reminder.user_id == self.user_id,
            _target_column(target.type) == target.id,
            Reminder.status == ReminderStatus.SCHEDULED,
        ]
        if target.occurrence_date is not None:
            conditions.append(Reminder.class_occurrence_date == target.occurrence_date)
        result = cast(
            CursorResult[Any],
            await self.session.execute(
                update(Reminder)
                .where(*conditions)
                .values(status=ReminderStatus.CANCELLED, cancelled_at=self.now())
                .execution_options(synchronize_session="fetch")
            ),
        )
        await self._finish(commit)
        return int(result.rowcount or 0)

    async def cancel_matching(self, target_id: uuid.UUID, *, commit: bool = False) -> int:
        """Cancel every scheduled reminder whose target (of any type) is ``target_id``."""
        result = cast(
            CursorResult[Any],
            await self.session.execute(
                update(Reminder)
                .where(
                    Reminder.user_id == self.user_id,
                    _any_target(target_id),
                    Reminder.status == ReminderStatus.SCHEDULED,
                )
                .values(status=ReminderStatus.CANCELLED, cancelled_at=self.now())
                .execution_options(synchronize_session="fetch")
            ),
        )
        await self._finish(commit)
        return int(result.rowcount or 0)

    async def recompute_for_target(self, target: TargetRef, *, commit: bool = False) -> int:
        """After ``target`` changed: move its scheduled offset reminders (dedupe key kept),
        or cancel them when it was cancelled or done. Sent reminders are never touched and
        nothing new is created. Returns how many reminders changed."""
        if target.type is ReminderTargetType.CUSTOM or target.id is None:
            return 0
        conditions = [
            Reminder.user_id == self.user_id,
            _target_column(target.type) == target.id,
            Reminder.status == ReminderStatus.SCHEDULED,
        ]
        if target.occurrence_date is not None:
            conditions.append(Reminder.class_occurrence_date == target.occurrence_date)
        rows = (
            await self.session.scalars(
                select(Reminder).where(*conditions).execution_options(populate_existing=True)
            )
        ).all()
        if not rows:
            return 0
        shared: ResolvedTarget | None = None
        if target.type is not ReminderTargetType.CLASS_SLOT:
            try:
                shared = await self.resolve_target(TargetRef(target.type, target.id))
            except ReminderError:
                return 0  # gone: its reminders are deleted by the FK cascade
        now = self.now()
        changed = 0
        for row in rows:
            current = shared
            if current is None:  # class slots: each reminder is its own occurrence
                try:
                    current = await self.resolve_target(target_ref_of(row))
                except ReminderError:
                    current = None
            if current is None or not current.active:
                row.status = ReminderStatus.CANCELLED
                row.cancelled_at = now
                changed += 1
                continue
            if current.target_at is None:
                if row.offset_minutes is not None:  # e.g. a task's due date was removed
                    row.status = ReminderStatus.CANCELLED
                    row.cancelled_at = now
                    row.last_error = "target_time_removed"
                    changed += 1
                continue
            if row.offset_minutes is None:
                row.target_at_snapshot = current.target_at
                continue
            pref = await self._pref(row.kind)
            at = compute_remind_at(
                current.target_at,
                row.offset_minutes,
                tz=await self.timezone(),
                all_day=current.all_day,
                day_offset_time=self._day_offset_time(pref),
            )
            if at < now - PAST_GRACE:
                row.status = ReminderStatus.EXPIRED
                row.last_error = "target_moved"
            else:
                row.remind_at = max(at, now)
            row.target_at_snapshot = current.target_at
            changed += 1
        await self.session.flush()
        await self._finish(commit)
        return changed

    async def snooze(
        self, reminder_id: uuid.UUID, minutes: int = 60, *, commit: bool = False
    ) -> Reminder:
        """A new reminder ``minutes`` from now for the same target (dedupe
        ``snooze:<id>:<minutes>``, so a repeated button press returns the same one)."""
        if not 1 <= minutes <= MAX_SNOOZE_MINUTES:
            raise ReminderError("invalid_snooze", "Snooze between 1 minute and 24 hours.")
        parent = await self.get(reminder_id)
        if parent.status is ReminderStatus.CANCELLED:
            raise ReminderError("cancelled", "That reminder was cancelled.", status_code=409)
        key = f"snooze:{parent.id}:{minutes}"
        existing = await self._by_key(key)
        if existing is not None:
            await self._finish(commit)
            return existing
        ref = target_ref_of(parent)
        target = await self.resolve_target(ref)
        if not target.active:
            raise ReminderError(
                "target_inactive", "That item is cancelled or done.", status_code=409
            )
        at = self.now() + timedelta(minutes=minutes)
        if target.anchor == "start" and target.target_at is not None and at >= target.target_at:
            raise ReminderError("snooze_after_target", "That item starts before then.")
        title = parent.title
        if ref.type is ReminderTargetType.CUSTOM and title is None:
            title = "Reminder"
        row, _duplicate = await self._insert(
            target,
            kind=parent.kind,
            title=title,
            offset_minutes=None,
            remind_at=at,
            recurrence_rule=None,
            origin=ReminderOrigin.USER,
            dedupe_key=key,
        )
        await self._finish(commit)
        return row

    async def _finish(self, commit: bool) -> None:
        if commit:
            await self.session.commit()
        else:
            await self.session.flush()

    # --- delivery label ----------------------------------------------------------------------

    async def delivery_label(self) -> tuple[DeliveryLabel, int | None]:
        """How a new Telegram reminder will actually be delivered (D.3), with the expected
        delay: the p90 gap between automation ticks in the last 24 h (None below 3 ticks)."""
        linked = await self.session.scalar(
            select(TelegramAccount.id).where(
                TelegramAccount.user_id == self.user_id, TelegramAccount.is_active.is_(True)
            )
        )
        if linked is None:
            return "in_app_only", None
        if not (self.settings.automation_enabled and self.settings.automation_configured):
            return "automation_not_configured", None
        now = self.now()
        starts = [
            _aware(value)
            for value in (
                await self.session.scalars(
                    select(AutomationTick.started_at)
                    .where(
                        AutomationTick.started_at >= now - TICK_WINDOW,
                        AutomationTick.status.in_(_LIVE_TICK_STATUSES),
                    )
                    .order_by(AutomationTick.started_at)
                )
            ).all()
        ]
        if not starts:
            return "automation_not_configured", None
        if len(starts) < MIN_TICKS_FOR_ESTIMATE:
            return "telegram_scheduled", None
        gaps = [(b - a).total_seconds() for a, b in pairwise(starts)]
        gaps.append(max(0.0, (now - starts[-1]).total_seconds()))
        return "telegram_scheduled", max(1, math.ceil(_p90(gaps) / 60))

    # --- dispatch ----------------------------------------------------------------------------

    async def dispatch_due(self, bot: BotApi, *, deadline: float, limit: int) -> DispatchResult:
        """Send the user's due reminders through NotificationService (D.3). Commits.

        Per reminder: skip when the target is cancelled/done, expire when too late or the
        target already started, else mark the reminder queued with a conditional UPDATE and
        create the notification (dedupe per remind_at) in the same transaction, then
        deliver. Then retry due notifications (``deliver_due``) and mirror notification
        statuses onto reminders.
        """
        await self.session.commit()
        notifications = (
            NotificationService(self.session, self.settings, bot, self._now_fn, sleep=self.sleep)
            if self.sleep is not None
            else NotificationService(self.session, self.settings, bot, self._now_fn)
        )
        counts = {"materialized": 0, "expired": 0, "skipped": 0}
        now = self.now()
        query = (
            select(Reminder.id)
            .where(
                Reminder.user_id == self.user_id,
                Reminder.status == ReminderStatus.SCHEDULED,
                Reminder.delivery == ReminderDelivery.TELEGRAM,
                Reminder.remind_at <= now,
            )
            .order_by(Reminder.remind_at, Reminder.id)
            .limit(limit)
        )
        if self.session.get_bind().dialect.name == "postgresql":
            query = query.with_for_update(skip_locked=True)
        ids = list((await self.session.scalars(query)).all())
        await self.session.commit()
        for reminder_id in ids:
            if deadline - self.monotonic() <= DISPATCH_MARGIN_SECONDS:
                break
            outcome = await self._dispatch_one(notifications, reminder_id)
            if outcome is not None:
                counts[outcome] += 1
        retried = 0
        if deadline - self.monotonic() > RETRY_MIN_BUDGET_SECONDS:
            retried = await notifications.deliver_due(limit=RETRY_BATCH)
        mirrored = await self._sync_statuses()
        await self.session.commit()
        return DispatchResult(
            materialized=counts["materialized"],
            sent=mirrored[ReminderStatus.SENT],
            failed=mirrored[ReminderStatus.FAILED],
            expired=counts["expired"],
            skipped=counts["skipped"],
            retried=retried,
        )

    async def _transition(
        self, reminder_id: uuid.UUID, status: ReminderStatus, **values: Any
    ) -> bool:
        """``scheduled -> status`` only if still scheduled; True for the one winner."""
        result = cast(
            CursorResult[Any],
            await self.session.execute(
                update(Reminder)
                .where(Reminder.id == reminder_id, Reminder.status == ReminderStatus.SCHEDULED)
                .values(status=status, updated_at=self.now(), **values)
                .execution_options(synchronize_session=False)
            ),
        )
        return result.rowcount == 1

    async def _dispatch_one(
        self, notifications: NotificationService, reminder_id: uuid.UUID
    ) -> str | None:
        row = await self.get(reminder_id)
        if row.status is not ReminderStatus.SCHEDULED:
            return None
        now = self.now()
        remind_at = _aware(row.remind_at)
        ref = target_ref_of(row)
        try:
            target = await self.resolve_target(ref)
        except ReminderError:
            target = None
        if target is None or not target.active:
            won = await self._transition(
                row.id, ReminderStatus.SKIPPED, last_error="target_inactive"
            )
            await self.session.commit()
            return "skipped" if won else None
        late = now - remind_at
        started = (
            target.anchor == "start" and target.target_at is not None and target.target_at <= now
        )
        if late > timedelta(minutes=self.settings.reminder_max_lateness_minutes) or started:
            code = "target_started" if started else "too_late"
            won = await self._transition(row.id, ReminderStatus.EXPIRED, last_error=code)
            if won:
                await self._schedule_next(row)
            await self.session.commit()
            return "expired" if won else None

        draft = await self._draft(row, target, now)
        # Claim the reminder first (the conditional UPDATE also row-locks it on Postgres),
        # then store the notification in the same transaction, so both commit together. A
        # cancel/snooze that wins the race therefore never leaves a queued notification
        # behind for ``deliver_due`` to send, and a crash in between leaves neither.
        won = await self._transition(row.id, ReminderStatus.QUEUED)
        if not won:
            await self.session.commit()
            return None
        notification = await notifications.create(draft, commit=False)
        await self.session.execute(
            update(Reminder)
            .where(Reminder.id == row.id)
            .values(notification_id=notification.id)
            .execution_options(synchronize_session=False)
        )
        await self._schedule_next(row)
        await self.session.commit()
        if notification.status is NotificationStatus.QUEUED:
            try:
                await notifications.deliver(notification)
            except Exception as exc:
                # NotificationService already recorded UNKNOWN (never resent); keep going.
                await self.session.rollback()
                logger.warning("reminder_delivery_error", error_class=type(exc).__name__)
        return "materialized"

    async def _schedule_next(self, row: Reminder) -> None:
        """The next occurrence of a repeating custom reminder, as a new row."""
        if not row.recurrence_rule:
            return
        try:
            rule = parse_rule(row.recurrence_rule)
        except TimingError:
            return
        tz = await self.timezone()
        now = self.now()
        at: datetime | None = _aware(row.remind_at)
        for _ in range(1000):
            assert at is not None
            at = next_occurrence(rule, at, tz)
            if at is None or at > now:
                break
        if at is None:
            return
        target = ResolvedTarget(
            TargetRef(ReminderTargetType.CUSTOM, None),
            None,
            False,
            "start",
            row.kind,
            None,
            True,
        )
        await self._insert(
            target,
            kind=row.kind,
            title=row.title,
            offset_minutes=None,
            remind_at=at,
            recurrence_rule=row.recurrence_rule,
            origin=row.origin,
        )

    async def _draft(
        self, row: Reminder, target: ResolvedTarget, now: datetime
    ) -> NotificationDraft:
        tz = await self.timezone()
        remind_at = _aware(row.remind_at)
        lines: list[str] = []
        if now - remind_at > LATE_NOTICE:
            lines.append(f"<i>(late — was due {remind_at.astimezone(tz).strftime('%H:%M')})</i>")
        if row.target_type is ReminderTargetType.CUSTOM:
            lines.append(escape(row.title or "Reminder"))
        else:
            label = _LABELS.get(row.kind, "Reminder")
            name = escape(truncate(target.title or label, 120))
            lines.append(f"<b>{escape(label)}</b>: {name}")
            if target.target_at is not None:
                verb = "due" if target.anchor == "due" else "starts"
                when = (
                    target.target_at.astimezone(tz).strftime("%a %d %b")
                    if target.all_day
                    else format_local(target.target_at, tz)
                )
                delta = target.target_at - now
                relative = (
                    _relative(delta)
                    if delta.total_seconds() > 0
                    else ("overdue" if target.anchor == "due" else "now")
                )
                lines.append(f"{verb} {escape(when)} ({relative})")
            if row.title:
                lines.append(escape(row.title))
        ref_kind = _REF_KIND.get(row.target_type)
        ref_id = target.ref.id if ref_kind is not None else row.id
        buttons = [{"text": "⏰ 1 h", "callback_data": f"rm:s:{row.id.hex}"}]
        if row.target_type is ReminderTargetType.TASK:
            buttons.append({"text": "✅ Done", "callback_data": f"rm:d:{row.id.hex}"})
        payload: dict[str, Any] = {
            "proactive": True,
            "kind": "reminder",
            "date": remind_at.astimezone(tz).date().isoformat(),
            "refs": [{"n": 1, "kind": ref_kind or "reminder", "id": str(ref_id)}],
            "reminder_id": str(row.id),
            "reply_markup": {"inline_keyboard": [buttons]},
        }
        return NotificationDraft(
            user_id=self.user_id,
            notification_type=NotificationType.REMINDER,
            title="⏰ Reminder",
            message="\n".join(lines),
            payload=payload,
            dedupe_key=notification_dedupe_key(row),
        )

    async def sync_statuses(self) -> int:
        """Mirror notification states onto queued reminders; returns how many changed."""
        counts = await self._sync_statuses()
        await self.session.commit()
        return sum(counts.values())

    async def _sync_statuses(self) -> dict[ReminderStatus, int]:
        counts = {ReminderStatus.SENT: 0, ReminderStatus.FAILED: 0, ReminderStatus.UNKNOWN: 0}
        rows = (
            await self.session.execute(
                select(Reminder, Notification)
                .join(Notification, Notification.id == Reminder.notification_id, isouter=True)
                .where(
                    Reminder.user_id == self.user_id,
                    Reminder.status == ReminderStatus.QUEUED,
                )
                .execution_options(populate_existing=True)
            )
        ).all()
        for reminder, notification in rows:
            if notification is None:
                reminder.status = ReminderStatus.UNKNOWN
                reminder.last_error = "notification_missing"
                counts[ReminderStatus.UNKNOWN] += 1
            elif notification.status is NotificationStatus.SENT:
                reminder.status = ReminderStatus.SENT
                reminder.sent_at = notification.sent_at
                reminder.last_error = None
                counts[ReminderStatus.SENT] += 1
            elif notification.status is NotificationStatus.FAILED:
                reminder.status = ReminderStatus.FAILED
                reminder.last_error = _error_code(notification.error_summary)
                counts[ReminderStatus.FAILED] += 1
            elif notification.status is NotificationStatus.UNKNOWN:
                reminder.status = ReminderStatus.UNKNOWN
                reminder.last_error = _error_code(notification.error_summary)
                counts[ReminderStatus.UNKNOWN] += 1
            # QUEUED (waiting for a retry) and SENDING keep the reminder queued.
        await self.session.flush()
        return counts


def _stored_offsets(row: ReminderPreference | None) -> tuple[int, ...]:
    if row is None:
        return ()
    try:
        return validate_offsets([int(v) for v in row.offsets_minutes or []])
    except (TimingError, TypeError, ValueError):
        return ()


def _error_code(summary: str | None) -> str:
    """The leading code of a notification error summary (never provider text)."""
    if not summary:
        return "unknown_error"
    return summary.split(":", 1)[0].strip()[:64] or "unknown_error"


def _any_target(target_id: uuid.UUID) -> ColumnElement[bool]:
    return or_(
        Reminder.task_id == target_id,
        Reminder.schedule_item_id == target_id,
        Reminder.class_slot_id == target_id,
        Reminder.calendar_event_id == target_id,
    )


def reminder_view(
    row: Reminder,
    *,
    tz: ZoneInfo,
    notification_status: NotificationStatus | None,
    delivery: DeliveryLabel,
    expected_delay_minutes: int | None,
    duplicate: bool = False,
) -> dict[str, Any]:
    """The API/tool representation of a reminder. No target titles (they may be untrusted
    document text); ``title`` is the reminder's own user-given text."""
    ref = target_ref_of(row)
    remind_at = _aware(row.remind_at)
    return {
        "id": row.id,
        "target_type": row.target_type,
        "target_id": ref.id,
        "occurrence_date": row.class_occurrence_date,
        "kind": row.kind,
        "title": row.title,
        "offset_minutes": row.offset_minutes,
        "anchor": row.anchor,
        "remind_at": remind_at,
        "remind_at_local": format_local(remind_at, tz),
        "timezone": tz.key,
        "target_at": _aware(row.target_at_snapshot) if row.target_at_snapshot else None,
        "recurrence_rule": row.recurrence_rule,
        "origin": row.origin,
        "channel": row.delivery.value,
        "status": row.status,
        "delivery_status": DELIVERY_STATUS[row.status],
        "notification_id": row.notification_id,
        "notification_status": notification_status,
        "sent_at": _aware(row.sent_at) if row.sent_at else None,
        "cancelled_at": _aware(row.cancelled_at) if row.cancelled_at else None,
        "last_error": row.last_error,
        "delivery": "google_popup" if row.delivery is ReminderDelivery.GOOGLE_POPUP else delivery,
        "expected_delay_minutes": expected_delay_minutes,
        "duplicate": duplicate,
        "created_at": _aware(row.created_at),
        "updated_at": _aware(row.updated_at),
    }

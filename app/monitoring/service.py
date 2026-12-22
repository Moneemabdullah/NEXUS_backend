"""Proactive monitoring: turn sync results and stored state into ``external_changes`` rows,
then notify each change at most once (PLAN6 section G). (Workstream WS10)

Contract:
- ``observe_sync(report)``: candidates from a SyncReport (Calendar new/changed/cancelled events
  and conflicts with commitments, Classroom new coursework / due changes / announcements, Gmail
  important and needs-reply messages, new extracted deadlines). Calendar or coursework changes
  mark plans dirty (``mark_plans_dirty``); changed events with reminders call
  ``on_target_changed``; Classroom changes call ``TaskService.ensure_assignment_tasks`` when
  that service exists. Commits.
- ``scan(now)``: overdue pending tasks (once per task and due), high/urgent tasks due within
  24 h (once per task, due and "24h"), overlapping commitments in the next 7 days (entity
  ``pair:<min>:<max>``) and pinned plan blocks that overlap a commitment. Commits.
- ``observe_weather()``: for today and tomorrow with outdoor plans, a ``weather_change`` when
  the rain-probability bucket reaches >= 60 % and is higher than any bucket recorded for that
  date. Commits.
- ``notify_pending(bot, deadline=...)``: sends pending changes. Rules: importance >=
  ``monitoring_min_importance`` (else recorded as ``ignored`` at insert); quiet hours hold
  everything below critical as ``pending``; at most MONITOR_MAX_NOTIFICATIONS_PER_RUN individual
  messages per run, the rest in one digest (type DIGEST, dedupe ``digest:<sha16 of keys>``); at
  most ``max_proactive_per_day`` proactive messages a day (critical changes are exempt), the rest
  ``suppressed`` (shown in the next briefing). Pending changes older than 24 h are suppressed.
- ``pending_for_briefing(day)`` / ``mark_digested(ids)``: the backlog the morning briefing folds in.

Dedupe (never notify the same thing twice):
- Rows are inserted with ``INSERT .. ON CONFLICT DO NOTHING`` on (user_id, entity_key,
  change_kind, fingerprint) and only inserted rows are new.
- Notification dedupe keys reuse SyncCoordinator's formats ("assignment:<record>",
  "email:<record>", ``calendar_change_key``, "deadline:<id>"); others use "change:<row id>".
  Before sending, a change whose key already has a notification (e.g. a manual /sync?notify) or
  is covered by a sync summary or digest is marked notified/digested without sending. The digest
  lists its covered keys under ``covered_dedupe_keys``, which SyncCoordinator honours too.
- Concurrent runs converge: individual notifications share the deterministic key (one row, one
  send through NotificationService's claim); digest rows are claimed with a conditional UPDATE.

Summaries hold titles (<= 120 chars), local times, status and course names only: never email
bodies, announcement text or descriptions. Rendered text is HTML-escaped.
"""

import hashlib
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

from sqlalchemy import CursorResult, and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.logging import get_logger
from app.domain.contracts import ChangeCandidate, PlanningPrefs, TargetRef
from app.integrations.context.deadlines import (
    TURNED_IN_STATES,
    safe_zone,
    submission_state,
    user_timezone,
)
from app.integrations.errors import IntegrationError
from app.integrations.sync import DIGEST_PREFIX, SUMMARY_COVERS, calendar_change_key
from app.integrations.sync import covered_dedupe_keys as sync_covered_keys
from app.integrations.types import SyncReport
from app.integrations.weather.service import WeatherService
from app.models import (
    CalendarEvent,
    ChangeImportance,
    ChangeKind,
    ChangeNotifyStatus,
    ChangeSource,
    ClassRoutine,
    ClassSlot,
    DataSource,
    DeadlineStatus,
    DeadlineVerification,
    ExternalChange,
    ExternalRecord,
    ExternalRecordType,
    ExtractedDeadline,
    Notification,
    NotificationStatus,
    NotificationType,
    PlanBlock,
    PlanBlockKind,
    PlanBlockStatus,
    PlanningPreferences,
    Reminder,
    ReminderStatus,
    ReminderTargetType,
    RoutineStatus,
    ScheduleItem,
    ScheduleItemKind,
    ScheduleItemStatus,
    Task,
    TaskCategory,
    TaskStatus,
)
from app.models.scheduling import FIXED_COMMITMENT_KINDS
from app.monitoring import importance as rules
from app.notifications.service import (
    ChannelNotLinkedError,
    NotificationDraft,
    NotificationService,
)
from app.planning.dirty import mark_plans_dirty
from app.reminders.hooks import on_target_changed
from app.tasks.service import TaskService
from app.telegram.api import BotApi
from app.telegram.formatting import escape, truncate
from app.utils.time import ensure_aware

logger = get_logger(__name__)

TITLE_LIMIT = 120
SCAN_DAYS = 7
OVERDUE_LOOKBACK = timedelta(days=7)
WEATHER_DAYS = 2
MAX_PENDING_AGE = timedelta(hours=24)
COVERED_LOOKBACK = timedelta(days=30)
MAX_PENDING_BATCH = 200
MAX_DIGEST_LINES = 10
SEND_MARGIN_SECONDS = 2.0
EXAM_CODE_LOOKAHEAD = timedelta(days=21)
INSERT_CHUNK = 100

CHANGE_KEY_PREFIX = "change:"

# Proactive notification types counted against ``max_proactive_per_day`` (reminders exempt).
PROACTIVE_TYPES: tuple[NotificationType, ...] = (
    NotificationType.BRIEFING,
    NotificationType.CHECK_IN,
    NotificationType.CALENDAR_CHANGE,
    NotificationType.ASSIGNMENT,
    NotificationType.EMAIL,
    NotificationType.DEADLINE,
    NotificationType.CONFLICT,
    NotificationType.OVERDUE,
    NotificationType.WEATHER,
    NotificationType.DIGEST,
)
# SYSTEM notifications that are proactive too: monitoring announcements and sync summaries.
_PROACTIVE_SYSTEM_PREFIXES = (CHANGE_KEY_PREFIX, "sync_summary:")

_PENDING_TASK = (TaskStatus.TODO, TaskStatus.IN_PROGRESS)
_ACTIVE_BLOCK = (PlanBlockStatus.PROPOSED, PlanBlockStatus.CONFIRMED, PlanBlockStatus.IN_PROGRESS)
_SOURCE_OF_DATA: dict[DataSource, ChangeSource] = {
    DataSource.GOOGLE_CLASSROOM: ChangeSource.GOOGLE_CLASSROOM,
    DataSource.GMAIL: ChangeSource.GMAIL,
    DataSource.GOOGLE_CALENDAR: ChangeSource.GOOGLE_CALENDAR,
}


def fingerprint(*parts: object) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:32]


def _iso(value: datetime | None) -> str | None:
    return ensure_aware(value).astimezone(UTC).isoformat() if value is not None else None


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return ensure_aware(datetime.fromisoformat(value))
    except ValueError:
        return None


def _title(value: str | None, fallback: str = "(untitled)") -> str:
    return truncate((value or fallback).strip() or fallback, TITLE_LIMIT)


def _local(value: datetime, zone: ZoneInfo, has_time: bool = True) -> str:
    local = ensure_aware(value).astimezone(zone)
    return f"{local:%a %d %b %H:%M}" if has_time else f"{local:%a %d %b}"


def _day_bounds(day: date, zone: ZoneInfo) -> tuple[datetime, datetime]:
    start = datetime.combine(day, datetime.min.time(), zone).astimezone(UTC)
    end = datetime.combine(day + timedelta(days=1), datetime.min.time(), zone).astimezone(UTC)
    return start, end


@dataclass(frozen=True, slots=True)
class Commitment:
    """A fixed span used for conflict detection (timed events, fixed schedule items, class
    meetings, pinned plan blocks)."""

    start: datetime
    end: datetime
    ref_type: str  # event | schedule_item | class_slot | plan_block
    ref_id: uuid.UUID
    label: str
    linked_event_id: uuid.UUID | None = None  # a schedule item mirrored by a calendar event

    def same_thing(self, other: "Commitment") -> bool:
        if self.ref_id == other.ref_id:
            return True
        return (self.linked_event_id is not None and self.linked_event_id == other.ref_id) or (
            other.linked_event_id is not None and other.linked_event_id == self.ref_id
        )


def overlapping_pairs(items: Sequence[Commitment]) -> list[tuple[Commitment, Commitment]]:
    """Pairs that overlap by more than zero time (touching intervals do not conflict)."""
    ordered = sorted(items, key=lambda c: (c.start, c.end, str(c.ref_id)))
    pairs: list[tuple[Commitment, Commitment]] = []
    active: list[Commitment] = []
    for item in ordered:
        active = [a for a in active if a.end > item.start]
        for other in active:
            if not other.same_thing(item):
                pairs.append((other, item))
        active.append(item)
    return pairs


@dataclass(frozen=True, slots=True)
class _Outgoing:
    """A pending change about to be notified (plain values, safe across rollbacks)."""

    id: uuid.UUID
    key: str
    importance: ChangeImportance
    order: tuple[int, datetime, datetime, str]
    draft: NotificationDraft
    headline: str


class MonitoringService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        user_id: uuid.UUID,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
        weather: WeatherService | None = None,
    ) -> None:
        self.session = session
        self.settings = settings
        self.user_id = user_id
        self.now = now
        self.monotonic = monotonic
        self.weather = weather
        self._prefs: PlanningPrefs | None = None
        self._zone: ZoneInfo | None = None

    # --- context ---------------------------------------------------------------------------------

    async def prefs(self) -> PlanningPrefs:
        if self._prefs is None:
            row = await self.session.scalar(
                select(PlanningPreferences).where(PlanningPreferences.user_id == self.user_id)
            )
            prefs = PlanningPrefs.defaults()
            if row is not None:
                try:
                    prefs = PlanningPrefs.from_row(row)
                except ValueError:
                    logger.warning("monitoring_prefs_invalid")
            self._prefs = prefs
        return self._prefs

    async def zone(self) -> ZoneInfo:
        if self._zone is None:
            name = await user_timezone(self.session, self.settings, self.user_id)
            self._zone = safe_zone(name, self.settings.default_timezone)
        return self._zone

    # --- recording -------------------------------------------------------------------------------

    async def record(
        self,
        candidates: Iterable[ChangeCandidate],
        *,
        force_ignored: frozenset[int] = frozenset(),
        commit: bool = True,
    ) -> list[ExternalChange]:
        """Insert candidates (ON CONFLICT DO NOTHING); returns only the rows inserted now.

        A row whose importance is below ``monitoring_min_importance`` (or with monitoring
        disabled, or whose index is in ``force_ignored``) is stored as ``ignored``.
        """
        prefs = await self.prefs()
        now = self.now()
        seen: set[tuple[str, str, str]] = set()
        values: list[dict[str, Any]] = []
        for index, c in enumerate(candidates):
            unique = (c.entity_key, c.change_kind.value, c.fingerprint)
            if unique in seen:
                continue
            seen.add(unique)
            notify = (
                prefs.monitoring_enabled
                and index not in force_ignored
                and rules.at_least(c.importance, prefs.monitoring_min_importance)
            )
            values.append(
                {
                    "id": uuid.uuid4(),
                    "user_id": self.user_id,
                    "source": c.source,
                    "entity_type": c.entity_type[:32],
                    "entity_key": c.entity_key[:255],
                    "entity_id": c.entity_id,
                    "change_kind": c.change_kind,
                    "fingerprint": c.fingerprint[:64],
                    "importance": c.importance,
                    "observed_at": now,
                    "notify_status": (
                        ChangeNotifyStatus.PENDING if notify else ChangeNotifyStatus.IGNORED
                    ),
                    "summary": dict(c.summary),
                }
            )
        inserted: list[uuid.UUID] = []
        for start in range(0, len(values), INSERT_CHUNK):
            inserted.extend(await self._insert(values[start : start + INSERT_CHUNK]))
        rows: list[ExternalChange] = []
        if inserted:
            found = await self.session.scalars(
                select(ExternalChange).where(ExternalChange.id.in_(inserted))
            )
            by_id = {r.id: r for r in found.all()}
            rows = [by_id[i] for i in inserted if i in by_id]
        if commit:
            await self.session.commit()
        return rows

    async def _insert(self, values: list[dict[str, Any]]) -> list[uuid.UUID]:
        if not values:
            return []
        dialect = self.session.get_bind().dialect.name
        conflict_cols = ["user_id", "entity_key", "change_kind", "fingerprint"]
        if dialect in ("postgresql", "sqlite"):
            if dialect == "postgresql":
                from sqlalchemy.dialects.postgresql import insert as pg_insert

                stmt: Any = pg_insert(ExternalChange)
            else:
                from sqlalchemy.dialects.sqlite import insert as sqlite_insert

                stmt = sqlite_insert(ExternalChange)
            stmt = (
                stmt.values(values)
                .on_conflict_do_nothing(index_elements=conflict_cols)
                .returning(ExternalChange.id)
            )
            return list((await self.session.scalars(stmt)).all())
        # Other dialects: one savepoint per row (IntegrityError = already recorded).
        ids: list[uuid.UUID] = []  # pragma: no cover - only PostgreSQL and SQLite are used
        for value in values:  # pragma: no cover
            try:
                async with self.session.begin_nested():
                    self.session.add(ExternalChange(**value))
                ids.append(value["id"])
            except IntegrityError:
                continue
        return ids  # pragma: no cover

    async def _latest(
        self, entity_keys: Iterable[str], kinds: Sequence[ChangeKind]
    ) -> dict[str, ExternalChange]:
        keys = list(dict.fromkeys(entity_keys))
        if not keys:
            return {}
        rows = await self.session.scalars(
            select(ExternalChange)
            .where(
                ExternalChange.user_id == self.user_id,
                ExternalChange.entity_key.in_(keys),
                ExternalChange.change_kind.in_(kinds),
            )
            .order_by(ExternalChange.observed_at, ExternalChange.created_at, ExternalChange.id)
        )
        latest: dict[str, ExternalChange] = {}
        for row in rows.all():
            latest[row.entity_key] = row  # ordered ascending: the last one wins
        return latest

    # --- observe_sync ----------------------------------------------------------------------------

    async def observe_sync(self, report: SyncReport) -> list[ExternalChange]:
        now = self.now()
        zone = await self.zone()
        prefs = await self.prefs()
        candidates: list[ChangeCandidate] = []
        baselines: list[ChangeCandidate] = []

        cal_candidates, affected, plan_dirty = await self._calendar_candidates(report, now, zone)
        candidates += cal_candidates
        candidates += await self._event_conflicts(affected, now, zone)

        (
            class_candidates,
            class_baselines,
            announced,
            coursework_changed,
        ) = await self._classroom_candidates(report, now, zone)
        candidates += class_candidates
        baselines += class_baselines
        candidates += await self._email_candidates(report)
        candidates += await self._deadline_candidates(report.new_deadline_ids, announced, now, zone)

        ignored = frozenset(range(len(candidates), len(candidates) + len(baselines)))
        rows = await self.record(candidates + baselines, force_ignored=ignored, commit=False)

        horizon_end = now + timedelta(days=prefs.planning_horizon_days)
        if plan_dirty(horizon_end) or coursework_changed:
            await mark_plans_dirty(
                self.session, self.user_id, from_day=now.astimezone(zone).date(), now=now
            )
        for event_id in await self._events_with_reminders([e.id for e in affected]):
            await on_target_changed(
                self.session,
                self.settings,
                self.user_id,
                TargetRef(ReminderTargetType.CALENDAR_EVENT, event_id),
                now=now,
            )
        await self.session.commit()
        if coursework_changed and prefs.auto_track_classroom_assignments:
            await self._ensure_assignment_tasks()
            for row in rows:  # a failed call rolls back, which expires loaded rows
                await self.session.refresh(row)
        logger.info("monitoring_observed_sync", candidates=len(candidates), recorded=len(rows))
        return rows

    def _ids(self, report: SyncReport, source: str, attr: str) -> list[uuid.UUID]:
        seen: list[uuid.UUID] = []
        for result in report.results:
            if result.source != source:
                continue
            for item in getattr(result, attr):
                if item not in seen:
                    seen.append(item)
        return seen

    async def _calendar_candidates(
        self, report: SyncReport, now: datetime, zone: ZoneInfo
    ) -> tuple[list[ChangeCandidate], list[CalendarEvent], Callable[[datetime], bool]]:
        new_ids = self._ids(report, "google_calendar", "new_item_ids")
        changed_ids = [
            i for i in self._ids(report, "google_calendar", "changed_item_ids") if i not in new_ids
        ]
        incremental = {
            i: r.incremental
            for r in report.results
            if r.source == "google_calendar"
            for i in r.new_item_ids
        }
        ids = new_ids + changed_ids
        if not ids:
            return [], [], lambda _end: False
        found = await self.session.scalars(
            select(CalendarEvent).where(
                CalendarEvent.user_id == self.user_id, CalendarEvent.id.in_(ids)
            )
        )
        events = {e.id: e for e in found.all()}
        previous = await self._latest(
            (str(i) for i in changed_ids),
            (ChangeKind.NEW, ChangeKind.UPDATED, ChangeKind.CANCELLED),
        )
        candidates: list[ChangeCandidate] = []
        affected: list[CalendarEvent] = []
        spans: list[tuple[datetime, datetime]] = []
        for event_id in ids:
            event = events.get(event_id)
            if event is None:
                continue
            starts, ends = ensure_aware(event.starts_at), ensure_aware(event.ends_at)
            cancelled = event.status == "cancelled"
            is_new = event_id in new_ids
            if is_new and cancelled:
                continue
            affected.append(event)
            spans.append((starts, ends))
            kind = (
                ChangeKind.NEW
                if is_new
                else (ChangeKind.CANCELLED if cancelled else ChangeKind.UPDATED)
            )
            time_changed = False
            prev = previous.get(str(event_id))
            if prev is not None:
                prev_start = _parse_iso(prev.summary.get("starts_at"))
                prev_end = _parse_iso(prev.summary.get("ends_at"))
                if prev_start is not None and prev_end is not None:
                    spans.append((prev_start, prev_end))
                    time_changed = (prev_start, prev_end) != (starts, ends)
            importance = rules.calendar_importance(
                change_kind=kind,
                starts_at=starts,
                ends_at=ends,
                now=now,
                time_changed=time_changed,
                incremental=incremental.get(event_id, True),
            )
            # Changed/cancelled rows share SyncCoordinator's "calendar:<id>:<hash>" identity.
            fp = "new" if is_new else calendar_change_key(event).rsplit(":", 1)[1]
            candidates.append(
                ChangeCandidate(
                    source=ChangeSource.GOOGLE_CALENDAR,
                    entity_type="calendar_event",
                    entity_key=str(event.id),
                    entity_id=event.id,
                    change_kind=kind,
                    fingerprint=fp,
                    importance=importance,
                    summary={
                        "title": _title(event.title, "(no title)"),
                        "when": _local(starts, zone, not event.is_all_day),
                        "until": None if event.is_all_day else f"{ends.astimezone(zone):%H:%M}",
                        "status": event.status,
                        "starts_at": _iso(starts),
                        "ends_at": _iso(ends),
                        "time_changed": int(time_changed),
                    },
                    occurs_at=starts,
                )
            )

        def plan_dirty(horizon_end: datetime) -> bool:
            return any(end > now and start < horizon_end for start, end in spans)

        return candidates, affected, plan_dirty

    async def _event_conflicts(
        self, events: Sequence[CalendarEvent], now: datetime, zone: ZoneInfo
    ) -> list[ChangeCandidate]:
        horizon = now + timedelta(days=SCAN_DAYS)
        targets = {
            e.id
            for e in events
            if e.status != "cancelled"
            and not e.is_all_day
            and ensure_aware(e.ends_at) > now
            and ensure_aware(e.starts_at) < horizon
        }
        if not targets:
            return []
        commitments = await self.commitments(now, horizon, zone)
        return [
            self._conflict_candidate(a, b, now, zone)
            for a, b in overlapping_pairs(commitments)
            if a.ref_id in targets or b.ref_id in targets
        ]

    async def _classroom_candidates(
        self, report: SyncReport, now: datetime, zone: ZoneInfo
    ) -> tuple[list[ChangeCandidate], list[ChangeCandidate], set[uuid.UUID], bool]:
        new_ids = self._ids(report, "google_classroom", "new_item_ids")
        changed_ids = [
            i for i in self._ids(report, "google_classroom", "changed_item_ids") if i not in new_ids
        ]
        records = await self._records(new_ids + changed_ids)
        candidates: list[ChangeCandidate] = []
        baselines: list[ChangeCandidate] = []
        announced: set[uuid.UUID] = set()
        changed = False
        exam_codes: frozenset[str] | None = None
        previous = await self._latest(
            (str(r.id) for r in records if r.id in changed_ids),
            (ChangeKind.NEW, ChangeKind.UPDATED, ChangeKind.DUE_CHANGED),
        )
        for record in records:
            if record.removed_at is not None:
                continue
            course = (record.data or {}).get("course_name")
            course_name = _title(str(course)) if course else None
            if record.record_type == ExternalRecordType.ANNOUNCEMENT and record.id in new_ids:
                if exam_codes is None:
                    exam_codes = await self._upcoming_exam_codes(now)
                text = f"{record.title or ''}\n{record.summary or ''}"
                candidates.append(
                    ChangeCandidate(
                        source=ChangeSource.GOOGLE_CLASSROOM,
                        entity_type="announcement",
                        entity_key=str(record.id),
                        entity_id=record.id,
                        change_kind=ChangeKind.NEW,
                        fingerprint="new",
                        importance=rules.announcement_importance(text, exam_codes),
                        # Never the announcement text (it is the body).
                        summary={"title": "New announcement", "course": course_name},
                        occurs_at=None,
                    )
                )
                continue
            if record.record_type != ExternalRecordType.COURSEWORK:
                continue
            if submission_state(record) in TURNED_IN_STATES:
                continue
            due = ensure_aware(record.due_at) if record.due_at else None
            summary: dict[str, str | int | None] = {
                "title": _title(record.title),
                "course": course_name,
                "due": _local(due, zone, record.due_has_time) if due else None,
                "due_at": _iso(due),
            }
            if record.id in new_ids:
                announced.add(record.id)
                changed = True
                candidates.append(
                    ChangeCandidate(
                        source=ChangeSource.GOOGLE_CLASSROOM,
                        entity_type="coursework",
                        entity_key=str(record.id),
                        entity_id=record.id,
                        change_kind=ChangeKind.NEW,
                        fingerprint="new",
                        importance=rules.coursework_importance(due, now),
                        summary=summary,
                        occurs_at=due,
                    )
                )
                continue
            prev = previous.get(str(record.id))
            fp = fingerprint("due", _iso(due) or "none")
            if prev is None:
                # No earlier observation: remember the current due so a later change is seen.
                baselines.append(
                    ChangeCandidate(
                        source=ChangeSource.GOOGLE_CLASSROOM,
                        entity_type="coursework",
                        entity_key=str(record.id),
                        entity_id=record.id,
                        change_kind=ChangeKind.UPDATED,
                        fingerprint=fp,
                        importance=ChangeImportance.LOW,
                        summary=summary,
                        occurs_at=due,
                    )
                )
                continue
            if _parse_iso(prev.summary.get("due_at")) == due:
                continue
            changed = True
            candidates.append(
                ChangeCandidate(
                    source=ChangeSource.GOOGLE_CLASSROOM,
                    entity_type="coursework",
                    entity_key=str(record.id),
                    entity_id=record.id,
                    change_kind=ChangeKind.DUE_CHANGED,
                    fingerprint=fp,
                    importance=rules.due_changed_importance(due, now),
                    summary={**summary, "previous_due": prev.summary.get("due")},
                    occurs_at=due,
                )
            )
        return candidates, baselines, announced, changed

    async def _email_candidates(self, report: SyncReport) -> list[ChangeCandidate]:
        candidates: list[ChangeCandidate] = []
        for record in await self._records(self._ids(report, "gmail", "new_item_ids")):
            if record.record_type != ExternalRecordType.EMAIL or record.removed_at is not None:
                continue
            data = record.data or {}
            important = bool(data.get("is_important"))
            importance = rules.email_importance(
                is_important=important, needs_response=bool(data.get("needs_response"))
            )
            if importance is None:
                continue
            candidates.append(
                ChangeCandidate(
                    source=ChangeSource.GMAIL,
                    entity_type="email",
                    entity_key=str(record.id),
                    entity_id=record.id,
                    change_kind=ChangeKind.NEW,
                    fingerprint="new",
                    importance=importance,
                    summary={
                        "title": _title(record.title, "(no subject)"),
                        "sender": _title(record.author, "(unknown sender)"),
                        "important": int(important),
                    },
                    occurs_at=None,
                )
            )
        return candidates

    async def _deadline_candidates(
        self,
        deadline_ids: Sequence[uuid.UUID],
        announced: set[uuid.UUID],
        now: datetime,
        zone: ZoneInfo,
    ) -> list[ChangeCandidate]:
        if not deadline_ids:
            return []
        rows = await self.session.scalars(
            select(ExtractedDeadline)
            .where(
                ExtractedDeadline.user_id == self.user_id,
                ExtractedDeadline.id.in_(list(deadline_ids)),
                ExtractedDeadline.status == DeadlineStatus.OPEN,
            )
            .order_by(ExtractedDeadline.due_at, ExtractedDeadline.id)
        )
        candidates: list[ChangeCandidate] = []
        for row in rows.all():
            # SyncCoordinator never announces the deadline of coursework it just announced.
            if row.external_record_id is not None and row.external_record_id in announced:
                continue
            due = ensure_aware(row.due_at)
            verified = row.verification == DeadlineVerification.VERIFIED
            importance = rules.deadline_importance(
                verified=verified, confidence=row.confidence, due_at=due, now=now
            )
            if importance is None:
                continue
            candidates.append(
                ChangeCandidate(
                    source=_SOURCE_OF_DATA.get(row.source, ChangeSource.TASKS),
                    entity_type="deadline",
                    entity_key=str(row.id),
                    entity_id=row.id,
                    change_kind=ChangeKind.NEW,
                    fingerprint="new",
                    importance=importance,
                    summary={
                        "title": _title(row.title),
                        "due": _local(due, zone, row.due_has_time),
                        "due_at": _iso(due),
                        "verified": int(verified),
                        "confidence": round(row.confidence * 100),
                    },
                    occurs_at=due,
                )
            )
        return candidates

    async def _records(self, record_ids: list[uuid.UUID]) -> list[ExternalRecord]:
        if not record_ids:
            return []
        rows = await self.session.scalars(
            select(ExternalRecord).where(
                ExternalRecord.user_id == self.user_id, ExternalRecord.id.in_(record_ids)
            )
        )
        by_id = {r.id: r for r in rows.all()}
        return [by_id[i] for i in record_ids if i in by_id]

    async def _upcoming_exam_codes(self, now: datetime) -> frozenset[str]:
        codes = await self.session.scalars(
            select(ScheduleItem.course_code).where(
                ScheduleItem.user_id == self.user_id,
                ScheduleItem.kind == ScheduleItemKind.EXAM,
                ScheduleItem.status.in_(
                    (ScheduleItemStatus.TENTATIVE, ScheduleItemStatus.CONFIRMED)
                ),
                ScheduleItem.course_code.is_not(None),
                ScheduleItem.starts_at >= now - timedelta(days=1),
                ScheduleItem.starts_at <= now + EXAM_CODE_LOOKAHEAD,
            )
        )
        return frozenset(rules.normalize_course_code(c) for c in codes.all() if c)

    async def _events_with_reminders(self, event_ids: list[uuid.UUID]) -> list[uuid.UUID]:
        if not event_ids:
            return []
        rows = await self.session.scalars(
            select(Reminder.calendar_event_id)
            .where(
                Reminder.user_id == self.user_id,
                Reminder.calendar_event_id.in_(event_ids),
                Reminder.status == ReminderStatus.SCHEDULED,
            )
            .distinct()
        )
        return [i for i in rows.all() if i is not None]

    async def _ensure_assignment_tasks(self) -> None:
        """TaskService.ensure_assignment_tasks (WS5); a failure is logged, never raised."""
        service = TaskService(self.session, self.settings, self.user_id, now=self.now)
        try:
            await service.ensure_assignment_tasks(commit=True)
        except Exception as exc:
            await self.session.rollback()
            logger.warning("monitoring_assignment_tasks_failed", error_class=type(exc).__name__)

    # --- commitments and conflicts ---------------------------------------------------------------

    async def commitments(self, start: datetime, end: datetime, zone: ZoneInfo) -> list[Commitment]:
        """Timed, non-cancelled calendar events, fixed schedule items and active class meetings
        overlapping [start, end)."""
        items: list[Commitment] = []
        events = await self.session.scalars(
            select(CalendarEvent).where(
                CalendarEvent.user_id == self.user_id,
                CalendarEvent.status != "cancelled",
                CalendarEvent.is_all_day.is_(False),
                CalendarEvent.starts_at < end,
                CalendarEvent.ends_at > start,
            )
        )
        for e in events.all():
            s, t = ensure_aware(e.starts_at), ensure_aware(e.ends_at)
            if t > s:
                items.append(Commitment(s, t, "event", e.id, _title(e.title, "(no title)")))
        schedule = await self.session.scalars(
            select(ScheduleItem).where(
                ScheduleItem.user_id == self.user_id,
                ScheduleItem.kind.in_(tuple(FIXED_COMMITMENT_KINDS)),
                ScheduleItem.status == ScheduleItemStatus.CONFIRMED,
                ScheduleItem.time_known.is_(True),
                ScheduleItem.all_day.is_(False),
                ScheduleItem.ends_at.is_not(None),
                ScheduleItem.starts_at < end,
                ScheduleItem.ends_at > start,
            )
        )
        for item in schedule.all():
            assert item.ends_at is not None
            s, t = ensure_aware(item.starts_at), ensure_aware(item.ends_at)
            if t > s:
                items.append(
                    Commitment(
                        s,
                        t,
                        "schedule_item",
                        item.id,
                        _title(item.title),
                        linked_event_id=item.calendar_event_id,
                    )
                )
        items += await self._class_meetings(start, end)
        return items

    async def _class_meetings(self, start: datetime, end: datetime) -> list[Commitment]:
        routines = (
            await self.session.scalars(
                select(ClassRoutine).where(
                    ClassRoutine.user_id == self.user_id,
                    ClassRoutine.status == RoutineStatus.ACTIVE,
                )
            )
        ).all()
        if not routines:
            return []
        slots = (
            await self.session.scalars(
                select(ClassSlot).where(
                    ClassSlot.user_id == self.user_id,
                    ClassSlot.routine_id.in_([r.id for r in routines]),
                )
            )
        ).all()
        meetings: list[Commitment] = []
        for routine in routines:
            zone = safe_zone(routine.timezone, self.settings.default_timezone)
            mine = [s for s in slots if s.routine_id == routine.id]
            day = start.astimezone(zone).date()
            last = end.astimezone(zone).date()
            while day <= last:
                in_term = (routine.term_start is None or day >= routine.term_start) and (
                    routine.term_end is None or day <= routine.term_end
                )
                if in_term:
                    for slot in mine:
                        if slot.weekday != day.weekday():
                            continue
                        s = datetime.combine(day, slot.start_time, zone).astimezone(UTC)
                        t = datetime.combine(day, slot.end_time, zone).astimezone(UTC)
                        if s < end and t > start and t > s:
                            label = slot.course_code or slot.course_name or "Class"
                            meetings.append(Commitment(s, t, "class_slot", slot.id, _title(label)))
                day += timedelta(days=1)
        return meetings

    def _conflict_candidate(
        self, a: Commitment, b: Commitment, now: datetime, zone: ZoneInfo
    ) -> ChangeCandidate:
        first, second = sorted((a, b), key=lambda c: str(c.ref_id))
        overlap_start = max(a.start, b.start)
        if "plan_block" in (a.ref_type, b.ref_type):
            source = ChangeSource.PLAN
        elif a.ref_type == b.ref_type == "event":
            source = ChangeSource.GOOGLE_CALENDAR
        else:
            source = ChangeSource.SCHEDULE
        return ChangeCandidate(
            source=source,
            entity_type="pair",
            entity_key=f"pair:{first.ref_id}:{second.ref_id}",
            entity_id=None,
            change_kind=ChangeKind.CONFLICT,
            fingerprint=fingerprint(
                _iso(first.start), _iso(first.end), _iso(second.start), _iso(second.end)
            ),
            importance=rules.conflict_importance(overlap_start, now),
            summary={
                "title": first.label,
                "when": _local(first.start, zone),
                "other_title": second.label,
                "other_when": _local(second.start, zone),
                "first_type": first.ref_type,
                "first_id": str(first.ref_id),
                "second_type": second.ref_type,
                "second_id": str(second.ref_id),
                "starts_at": _iso(overlap_start),
            },
            occurs_at=overlap_start,
        )

    # --- scan ------------------------------------------------------------------------------------

    async def scan(self, now: datetime | None = None) -> list[ExternalChange]:
        now = now or self.now()
        zone = await self.zone()
        candidates: list[ChangeCandidate] = []
        candidates += await self._task_candidates(now, zone)
        horizon = now + timedelta(days=SCAN_DAYS)
        commitments = await self.commitments(now, horizon, zone)
        candidates += [
            self._conflict_candidate(a, b, now, zone) for a, b in overlapping_pairs(commitments)
        ]
        candidates += await self._pinned_conflicts(commitments, now, horizon, zone)
        rows = await self.record(candidates)
        logger.info("monitoring_scanned", candidates=len(candidates), recorded=len(rows))
        return rows

    async def _task_candidates(self, now: datetime, zone: ZoneInfo) -> list[ChangeCandidate]:
        tasks = await self.session.scalars(
            select(Task)
            .where(
                Task.user_id == self.user_id,
                Task.status.in_(_PENDING_TASK),
                Task.is_template.is_(False),
                Task.due_at.is_not(None),
                Task.due_at >= now - OVERDUE_LOOKBACK,
                Task.due_at <= now + rules.DUE_SOON_WINDOW,
            )
            .order_by(Task.due_at, Task.id)
        )
        candidates: list[ChangeCandidate] = []
        for task in tasks.all():
            assert task.due_at is not None
            due = ensure_aware(task.due_at)
            summary: dict[str, str | int | None] = {
                "title": _title(task.title),
                "due": _local(due, zone),
                "due_at": _iso(due),
                "priority": task.priority.value,
                "progress": task.progress_percent,
            }
            if due < now:
                candidates.append(
                    ChangeCandidate(
                        source=ChangeSource.TASKS,
                        entity_type="task",
                        entity_key=str(task.id),
                        entity_id=task.id,
                        change_kind=ChangeKind.OVERDUE,
                        fingerprint=fingerprint(_iso(due)),
                        importance=rules.overdue_importance(task.priority),
                        summary=summary,
                        occurs_at=due,
                    )
                )
            elif rules.is_due_soon(
                priority=task.priority,
                due_at=due,
                progress_percent=task.progress_percent,
                now=now,
            ):
                candidates.append(
                    ChangeCandidate(
                        source=ChangeSource.TASKS,
                        entity_type="task",
                        entity_key=str(task.id),
                        entity_id=task.id,
                        change_kind=ChangeKind.DUE_SOON,
                        fingerprint=fingerprint(_iso(due), "24h"),
                        importance=ChangeImportance.HIGH,
                        summary=summary,
                        occurs_at=due,
                    )
                )
        return candidates

    async def _pinned_conflicts(
        self,
        commitments: Sequence[Commitment],
        now: datetime,
        horizon: datetime,
        zone: ZoneInfo,
    ) -> list[ChangeCandidate]:
        candidates: list[ChangeCandidate] = []
        rows = (
            await self.session.execute(
                select(PlanBlock, Task.title)
                .join(Task, Task.id == PlanBlock.task_id)
                .where(
                    PlanBlock.user_id == self.user_id,
                    PlanBlock.pinned.is_(True),
                    PlanBlock.kind == PlanBlockKind.TASK,
                    PlanBlock.status.in_(_ACTIVE_BLOCK),
                    PlanBlock.starts_at < horizon,
                    PlanBlock.ends_at > now,
                )
            )
        ).all()
        for block, title in rows:
            pinned = Commitment(
                ensure_aware(block.starts_at),
                ensure_aware(block.ends_at),
                "plan_block",
                block.id,
                _title(title),
            )
            for other in commitments:
                if other.start < pinned.end and other.end > pinned.start:
                    candidates.append(self._conflict_candidate(pinned, other, now, zone))
        return candidates

    # --- weather ---------------------------------------------------------------------------------

    async def observe_weather(self) -> list[ExternalChange]:
        if not self.settings.weather_default_location:
            return []
        now = self.now()
        zone = await self.zone()
        service = self.weather or WeatherService(self.session, self.settings, now=self.now)
        try:
            report = await service.forecast(days=WEATHER_DAYS + 1)
        except IntegrationError as exc:
            await self.session.rollback()
            logger.info("monitoring_weather_failed", error_code=exc.code)
            return []
        today = now.astimezone(zone).date()
        candidates: list[ChangeCandidate] = []
        for day in report.daily:
            if not today <= day.date < today + timedelta(days=WEATHER_DAYS):
                continue
            bucket = rules.precipitation_bucket(day.precipitation_probability_max)
            if bucket is None:
                continue
            importance = rules.weather_importance(bucket)
            if importance is None:
                continue
            entity_key = f"weather:{day.date.isoformat()}"
            recorded = await self.session.scalars(
                select(ExternalChange.summary).where(
                    ExternalChange.user_id == self.user_id,
                    ExternalChange.entity_key == entity_key,
                    ExternalChange.change_kind == ChangeKind.WEATHER_CHANGE,
                )
            )
            highest = max(
                (int(s["bucket"]) for s in recorded.all() if isinstance(s.get("bucket"), int)),
                default=-1,
            )
            if highest >= bucket:
                continue  # only a rise past the last notified bucket is news
            titles = await self._outdoor_items(day.date, zone)
            if not titles:
                continue
            candidates.append(
                ChangeCandidate(
                    source=ChangeSource.WEATHER,
                    entity_type="weather",
                    entity_key=entity_key,
                    entity_id=None,
                    change_kind=ChangeKind.WEATHER_CHANGE,
                    fingerprint=rules.bucket_label(bucket),
                    importance=importance,
                    summary={
                        "title": "Rain likely",
                        "date": day.date.isoformat(),
                        "when": f"{day.date:%a %d %b}",
                        "probability": day.precipitation_probability_max,
                        "bucket": bucket,
                        "items": len(titles),
                        **{f"item_{n}": t for n, t in enumerate(titles[:3], start=1)},
                    },
                    occurs_at=_day_bounds(day.date, zone)[0],
                )
            )
        return await self.record(candidates)

    async def _outdoor_items(self, day: date, zone: ZoneInfo) -> list[str]:
        """Titles of the day's outdoor plans: outdoor-category tasks due or planned that day,
        and schedule items or events whose title or location matches an outdoor keyword."""
        start, end = _day_bounds(day, zone)
        titles: list[str] = []
        planned = select(PlanBlock.task_id).where(
            PlanBlock.user_id == self.user_id,
            PlanBlock.status.in_(_ACTIVE_BLOCK),
            PlanBlock.starts_at < end,
            PlanBlock.ends_at > start,
        )
        tasks = await self.session.scalars(
            select(Task.title).where(
                Task.user_id == self.user_id,
                Task.category == TaskCategory.OUTDOOR,
                Task.status.in_(_PENDING_TASK),
                Task.is_template.is_(False),
                or_(
                    and_(Task.due_at >= start, Task.due_at < end),
                    Task.id.in_(planned),
                ),
            )
        )
        titles += [_title(t) for t in tasks.all()]
        items = await self.session.scalars(
            select(ScheduleItem).where(
                ScheduleItem.user_id == self.user_id,
                ScheduleItem.status.in_(
                    (ScheduleItemStatus.TENTATIVE, ScheduleItemStatus.CONFIRMED)
                ),
                ScheduleItem.starts_at >= start,
                ScheduleItem.starts_at < end,
            )
        )
        titles += [
            _title(i.title) for i in items.all() if rules.is_outdoor_text(i.title, i.location)
        ]
        events = await self.session.scalars(
            select(CalendarEvent).where(
                CalendarEvent.user_id == self.user_id,
                CalendarEvent.status != "cancelled",
                CalendarEvent.starts_at < end,
                CalendarEvent.ends_at > start,
            )
        )
        titles += [
            _title(e.title) for e in events.all() if rules.is_outdoor_text(e.title, e.location)
        ]
        return list(dict.fromkeys(titles))

    # --- notification ----------------------------------------------------------------------------

    @staticmethod
    def notify_key(row: ExternalChange) -> str:
        """The notification dedupe key of a change (SyncCoordinator's formats where they exist)."""
        if row.entity_id is not None and row.change_kind == ChangeKind.NEW:
            if row.entity_type == "coursework":
                return f"assignment:{row.entity_id}"
            if row.entity_type == "email" and row.summary.get("important"):
                return f"email:{row.entity_id}"
            if row.entity_type == "deadline":
                return f"deadline:{row.entity_id}"
        if (
            row.entity_type == "calendar_event"
            and row.change_kind in (ChangeKind.UPDATED, ChangeKind.CANCELLED)
            and row.entity_id is not None
        ):
            return f"calendar:{row.entity_id}:{row.fingerprint}"
        return f"{CHANGE_KEY_PREFIX}{row.id}"

    async def sent_today(self, now: datetime, zone: ZoneInfo) -> int:
        """Proactive notifications created since local midnight (failed ones excluded)."""
        start, _ = _day_bounds(now.astimezone(zone).date(), zone)
        system = [Notification.dedupe_key.like(p + "%") for p in _PROACTIVE_SYSTEM_PREFIXES]
        count = await self.session.scalar(
            select(func.count())
            .select_from(Notification)
            .where(
                Notification.user_id == self.user_id,
                Notification.scheduled_at >= start,
                Notification.status != NotificationStatus.FAILED,
                or_(
                    Notification.notification_type.in_(PROACTIVE_TYPES),
                    and_(Notification.notification_type == NotificationType.SYSTEM, or_(*system)),
                ),
            )
        )
        return int(count or 0)

    async def notify_pending(self, bot: BotApi, *, deadline: float) -> int:
        """Send pending changes under the rate limits; returns messages accepted by Telegram."""
        prefs = await self.prefs()
        if not prefs.monitoring_enabled:
            return 0
        notifier = NotificationService(self.session, self.settings, bot, self.now)
        if not await notifier.is_linked(self.user_id):
            return 0  # stays pending for the briefing; never sent to anyone else
        now = self.now()
        zone = await self.zone()
        await self.session.execute(
            update(ExternalChange)
            .where(
                ExternalChange.user_id == self.user_id,
                ExternalChange.notify_status == ChangeNotifyStatus.PENDING,
                ExternalChange.observed_at < now - MAX_PENDING_AGE,
            )
            .values(notify_status=ChangeNotifyStatus.SUPPRESSED)
            .execution_options(synchronize_session=False)
        )
        rows = list(
            (
                await self.session.scalars(
                    select(ExternalChange)
                    .where(
                        ExternalChange.user_id == self.user_id,
                        ExternalChange.notify_status == ChangeNotifyStatus.PENDING,
                    )
                    .order_by(ExternalChange.observed_at, ExternalChange.id)
                    .limit(MAX_PENDING_BATCH)
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        if not rows:
            await self.session.commit()
            return 0

        # Already handled by the sync path (or an earlier run): never send again.
        keys = {row.id: self.notify_key(row) for row in rows}
        existing = {
            key: nid
            for key, nid in (
                await self.session.execute(
                    select(Notification.dedupe_key, Notification.id).where(
                        Notification.user_id == self.user_id,
                        Notification.dedupe_key.in_(list(keys.values())),
                    )
                )
            ).all()
            if key is not None
        }
        covered = await sync_covered_keys(self.session, self.user_id, since=now - COVERED_LOOKBACK)
        quiet = rules.in_quiet_hours(
            now.astimezone(zone).time(), prefs.quiet_hours_start, prefs.quiet_hours_end
        )
        fresh: list[_Outgoing] = []
        for row in rows:
            key = keys[row.id]
            if key in existing:
                row.notify_status = ChangeNotifyStatus.NOTIFIED
                row.notification_id = existing[key]
            elif key in covered:
                row.notify_status = ChangeNotifyStatus.DIGESTED
            elif not quiet or row.importance == ChangeImportance.CRITICAL:
                # Quiet hours hold everything below critical as pending. Snapshot what is
                # needed now: a rollback inside NotificationService expires ORM rows.
                fresh.append(
                    _Outgoing(
                        id=row.id,
                        key=key,
                        importance=row.importance,
                        order=(
                            -rules.rank(row.importance),
                            _parse_iso(row.summary.get("starts_at") or row.summary.get("due_at"))
                            or datetime.max.replace(tzinfo=UTC),
                            ensure_aware(row.observed_at),
                            str(row.id),
                        ),
                        draft=self._draft(row, key, zone),
                        headline=self._headline(row),
                    )
                )
        await self.session.commit()
        if not fresh:
            return 0
        fresh.sort(key=lambda o: o.order)
        individual, rest, digest_ok = self._allocate(
            fresh,
            per_run=self.settings.monitor_max_notifications_per_run,
            daily_left=max(0, prefs.max_proactive_per_day - await self.sent_today(now, zone)),
        )

        sent = 0
        for out in individual:
            if deadline - self.monotonic() < SEND_MARGIN_SECONDS:
                return sent  # the rest stays pending for the next run
            try:
                notification = await notifier.notify(out.draft)
            except ChannelNotLinkedError:
                return sent
            except Exception as exc:
                await self.session.rollback()
                logger.warning("monitoring_notify_failed", error_class=type(exc).__name__)
                continue
            await self._mark([out.id], ChangeNotifyStatus.NOTIFIED, notification_id=notification.id)
            if notification.status == NotificationStatus.SENT:
                sent += 1
        if rest and digest_ok:
            if deadline - self.monotonic() < SEND_MARGIN_SECONDS:
                return sent
            sent += await self._send_digest(notifier, rest, zone)
        elif rest:
            await self._mark([r.id for r in rest], ChangeNotifyStatus.SUPPRESSED, only_pending=True)
        return sent

    @staticmethod
    def _allocate(
        rows: Sequence["_Outgoing"], *, per_run: int, daily_left: int
    ) -> tuple[list["_Outgoing"], list["_Outgoing"], bool]:
        """(individual, rest, whether one digest may carry the rest). Critical changes are
        exempt from the daily cap, not from the per-run limit."""
        individual: list[_Outgoing] = []
        rest: list[_Outgoing] = []
        left = daily_left
        for row in rows:
            critical = row.importance == ChangeImportance.CRITICAL
            if len(individual) < per_run and (critical or left > 0):
                individual.append(row)
                if not critical:
                    left -= 1
            else:
                rest.append(row)
        if rest and left <= 0:
            # Free one slot for the digest by folding the last non-critical message into it.
            for index in range(len(individual) - 1, -1, -1):
                if individual[index].importance != ChangeImportance.CRITICAL:
                    rest.insert(0, individual.pop(index))
                    left += 1
                    break
        return individual, rest, bool(rest) and left > 0

    async def _mark(
        self,
        ids: Sequence[uuid.UUID],
        status: ChangeNotifyStatus,
        *,
        notification_id: uuid.UUID | None = None,
        digest_key: str | None = None,
        only_pending: bool = False,
    ) -> list[uuid.UUID]:
        if not ids:
            return []
        values: dict[str, Any] = {"notify_status": status}
        if notification_id is not None:
            values["notification_id"] = notification_id
        if digest_key is not None:
            values["digest_key"] = digest_key
        conditions = [ExternalChange.user_id == self.user_id, ExternalChange.id.in_(list(ids))]
        if only_pending:
            conditions.append(ExternalChange.notify_status == ChangeNotifyStatus.PENDING)
        claimed = await self.session.scalars(
            update(ExternalChange)
            .where(*conditions)
            .values(**values)
            .returning(ExternalChange.id)
            .execution_options(synchronize_session=False)
        )
        result = list(claimed.all())
        await self.session.commit()
        return result

    async def _send_digest(
        self,
        notifier: NotificationService,
        rows: Sequence["_Outgoing"],
        zone: ZoneInfo,
    ) -> int:
        covered_keys = sorted(r.key for r in rows)
        digest_hash = hashlib.sha256("|".join(covered_keys).encode()).hexdigest()[:16]
        # Claim first: a concurrent run cannot digest (or send) the same rows again.
        claimed = set(
            await self._mark(
                [r.id for r in rows],
                ChangeNotifyStatus.DIGESTED,
                digest_key=digest_hash,
                only_pending=True,
            )
        )
        mine = [r for r in rows if r.id in claimed]
        if not mine:
            return 0
        lines = [f"• {escape(r.headline)}" for r in mine[:MAX_DIGEST_LINES]]
        if len(mine) > MAX_DIGEST_LINES:
            lines.append(f"…and {len(mine) - MAX_DIGEST_LINES} more")
        draft = NotificationDraft(
            user_id=self.user_id,
            notification_type=NotificationType.DIGEST,
            title=f"{len(mine)} more updates",
            message=f"<b>{len(mine)} more updates</b>\n" + "\n".join(lines),
            payload={
                "proactive": True,
                "kind": "digest",
                "date": self.now().astimezone(zone).date().isoformat(),
                "refs": [],
                SUMMARY_COVERS: [r.key for r in mine],
                "change_ids": [str(r.id) for r in mine],
            },
            dedupe_key=f"{DIGEST_PREFIX}{digest_hash}",
        )
        try:
            notification = await notifier.notify(draft)
        except Exception as exc:
            await self.session.rollback()
            logger.warning("monitoring_digest_failed", error_class=type(exc).__name__)
            return 0
        await self._mark(
            [r.id for r in mine], ChangeNotifyStatus.DIGESTED, notification_id=notification.id
        )
        return 1 if notification.status == NotificationStatus.SENT else 0

    # --- rendering -------------------------------------------------------------------------------

    @staticmethod
    def _headline(row: ExternalChange) -> str:
        """Plain one-line description (escape before use)."""
        s = row.summary
        title = str(s.get("title") or "")
        if row.change_kind == ChangeKind.CONFLICT:
            return f"Conflict: {title} overlaps {s.get('other_title')} ({s.get('when')})"
        if row.entity_type == "calendar_event":
            verb = {
                ChangeKind.NEW: "New event",
                ChangeKind.CANCELLED: "Cancelled",
                ChangeKind.UPDATED: "Changed",
            }.get(row.change_kind, "Event")
            return f"{verb}: {title} ({s.get('when')})"
        if row.entity_type == "coursework":
            prefix = "Due date changed" if row.change_kind == ChangeKind.DUE_CHANGED else "New"
            return f"{prefix}: {title}" + (f" (due {s['due']})" if s.get("due") else "")
        if row.entity_type == "announcement":
            course = s.get("course")
            return f"New announcement in {course}" if course else "New announcement"
        if row.entity_type == "email":
            return f"Email from {s.get('sender')}: {title}"
        if row.entity_type == "deadline":
            return f"Deadline: {title} (due {s.get('due')})"
        if row.change_kind == ChangeKind.OVERDUE:
            return f"Overdue: {title} (was due {s.get('due')})"
        if row.change_kind == ChangeKind.DUE_SOON:
            return f"Due soon: {title} ({s.get('due')})"
        if row.change_kind == ChangeKind.WEATHER_CHANGE:
            return f"Rain likely {s.get('when')} ({s.get('probability')}%)"
        return title or "Update"

    def _draft(self, row: ExternalChange, key: str, zone: ZoneInfo) -> NotificationDraft:
        s = row.summary
        title_html = f"<b>{escape(str(s.get('title') or ''))}</b>"
        refs: list[dict[str, Any]] = []
        ntype = NotificationType.SYSTEM
        heading = "Update"
        lines: list[str] = []
        if row.change_kind == ChangeKind.CONFLICT:
            ntype, heading = NotificationType.CONFLICT, "Schedule conflict"
            other = escape(str(s.get("other_title") or ""))
            lines = [
                f"{title_html} ({escape(str(s.get('when')))})",
                f"overlaps <b>{other}</b> ({escape(str(s.get('other_when')))})",
            ]
            for side in ("first", "second"):
                kind = str(s.get(f"{side}_type"))
                if kind in ("event", "schedule_item", "plan_block"):
                    refs.append({"n": len(refs) + 1, "kind": kind, "id": str(s.get(f"{side}_id"))})
        elif row.entity_type == "calendar_event":
            ntype = NotificationType.CALENDAR_CHANGE
            when = escape(str(s.get("when")))
            until = f" to {escape(str(s['until']))}" if s.get("until") else ""
            if row.change_kind == ChangeKind.CANCELLED:
                heading, lines = "Event cancelled", [title_html, f"Was: {when}"]
            elif row.change_kind == ChangeKind.NEW:
                heading, lines = "New event", [title_html, f"{when}{until}"]
            else:
                heading, lines = "Event changed", [title_html, f"Now: {when}{until}"]
            refs = [{"n": 1, "kind": "event", "id": str(row.entity_id)}]
        elif row.entity_type == "coursework":
            course = f"Course: {escape(str(s['course']))}" if s.get("course") else None
            due = f"Due: {escape(str(s['due']))}" if s.get("due") else "No due date"
            if row.change_kind == ChangeKind.DUE_CHANGED:
                ntype, heading = NotificationType.DEADLINE, "Due date changed"
                was = f"Was: {escape(str(s['previous_due']))}" if s.get("previous_due") else None
                lines = [x for x in (title_html, course, f"Now {due.lower()}", was) if x]
            else:
                ntype, heading = NotificationType.ASSIGNMENT, "New assignment"
                lines = [x for x in (title_html, course, due) if x]
        elif row.entity_type == "announcement":
            heading = "New announcement"
            course = escape(str(s.get("course") or "a course"))
            lines = [f"In {course}. Ask NEXUS to show Classroom announcements."]
        elif row.entity_type == "email":
            ntype = NotificationType.EMAIL
            heading = "Important email" if s.get("important") else "Email may need a reply"
            lines = [
                f"From: {escape(str(s.get('sender') or ''))}",
                f"Subject: {escape(str(s.get('title') or ''))}",
            ]
        elif row.entity_type == "deadline":
            ntype = NotificationType.DEADLINE
            verified = bool(s.get("verified"))
            heading = "Deadline soon" if verified else "Possible deadline soon"
            lines = [title_html, f"Due: {escape(str(s.get('due')))}"]
            if not verified:
                lines.append(f"(inferred, confidence {s.get('confidence')}%)")
        elif row.change_kind in (ChangeKind.OVERDUE, ChangeKind.DUE_SOON):
            if row.change_kind == ChangeKind.OVERDUE:
                ntype, heading = NotificationType.OVERDUE, "Overdue task"
                lines = [title_html, f"Was due: {escape(str(s.get('due')))}"]
            else:
                ntype, heading = NotificationType.DEADLINE, "Due within 24 h"
                lines = [
                    title_html,
                    f"Due: {escape(str(s.get('due')))} · {s.get('progress')}% done",
                ]
            refs = [{"n": 1, "kind": "task", "id": str(row.entity_id)}]
        elif row.change_kind == ChangeKind.WEATHER_CHANGE:
            ntype, heading = NotificationType.WEATHER, "Rain likely"
            items = [str(s[k]) for k in ("item_1", "item_2", "item_3") if s.get(k)]
            lines = [
                f"{escape(str(s.get('when')))}: {s.get('probability')}% chance of rain.",
                "Outdoor plans: " + ", ".join(escape(i) for i in items),
            ]
        message = f"<b>{escape(heading)}</b>\n" + "\n".join(lines)
        return NotificationDraft(
            user_id=self.user_id,
            notification_type=ntype,
            title=heading,
            message=message,
            payload={
                "proactive": True,
                "kind": "monitor",
                "date": self.now().astimezone(zone).date().isoformat(),
                "refs": refs,
                "change_id": str(row.id),
            },
            dedupe_key=key,
        )

    # --- briefing backlog ------------------------------------------------------------------------

    async def pending_for_briefing(self, day: date) -> list[ExternalChange]:
        """Changes the morning briefing of ``day`` should fold in: held (pending) or suppressed
        ones, and digested ones whose digest was never created, observed since the start of
        the previous local day, at or above ``monitoring_min_importance``."""
        prefs = await self.prefs()
        zone = await self.zone()
        start, _ = _day_bounds(day - timedelta(days=1), zone)
        _, end = _day_bounds(day, zone)
        floor = [i for i in ChangeImportance if rules.at_least(i, prefs.monitoring_min_importance)]
        rows = await self.session.scalars(
            select(ExternalChange)
            .where(
                ExternalChange.user_id == self.user_id,
                ExternalChange.observed_at >= start,
                ExternalChange.observed_at < end,
                ExternalChange.importance.in_(floor),
                or_(
                    ExternalChange.notify_status.in_(
                        (ChangeNotifyStatus.PENDING, ChangeNotifyStatus.SUPPRESSED)
                    ),
                    and_(
                        ExternalChange.notify_status == ChangeNotifyStatus.DIGESTED,
                        ExternalChange.notification_id.is_(None),
                        ExternalChange.digest_key.is_not(None),
                    ),
                ),
            )
            .order_by(ExternalChange.observed_at, ExternalChange.id)
        )
        found = list(rows.all())
        found.sort(key=lambda r: -rules.rank(r.importance))
        return found

    async def mark_digested(
        self,
        change_ids: Sequence[uuid.UUID],
        *,
        notification_id: uuid.UUID | None = None,
        commit: bool = True,
    ) -> int:
        """Mark changes folded into a briefing as ``digested`` (only the user's own rows)."""
        if not change_ids:
            return 0
        values: dict[str, Any] = {"notify_status": ChangeNotifyStatus.DIGESTED}
        if notification_id is not None:
            values["notification_id"] = notification_id
        result = cast(
            CursorResult[Any],
            await self.session.execute(
                update(ExternalChange)
                .where(
                    ExternalChange.user_id == self.user_id,
                    ExternalChange.id.in_(list(change_ids)),
                    ExternalChange.notify_status.in_(
                        (
                            ChangeNotifyStatus.PENDING,
                            ChangeNotifyStatus.SUPPRESSED,
                            ChangeNotifyStatus.DIGESTED,
                        )
                    ),
                )
                .values(**values)
                .execution_options(synchronize_session=False)
            ),
        )
        if commit:
            await self.session.commit()
        return int(result.rowcount or 0)

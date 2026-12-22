"""Explicit, on-demand synchronization of the Google sources (no background workers,
schedulers or in-memory queues). A future cron/scheduler only needs to call
``SyncCoordinator.sync``. (Workstream G)

Contract:
- ``sync``: opens one GoogleApiClient, checks granted scopes, runs Calendar, Classroom and
  Gmail (only requested + granted services; missing scope -> SyncResult outcome "skipped",
  error_code "insufficient_scope") within ``budget_seconds`` (default
  GOOGLE_SYNC_BUDGET_SECONDS) using a monotonic deadline, then DeadlineService.refresh, then
  updates Integration.last_synced_at. Not connected -> IntegrationNotConnectedError.
- Revoked token (one contract for every service): a service never raises for it; it
  returns a failed SyncResult with error_code "reauthorization_required" (REAUTH_CODE).
  After each service the coordinator checks for that code: the remaining services are not
  run (outcome "skipped", same error_code), so Google's token endpoint is not called again
  in the same run; results already committed are kept, DeadlineService.refresh still runs
  and the report is returned (the API route maps a report with no usable result to 409).
- With ``notify=True`` and a bot, sends through the existing NotificationService (Telegram,
  only if linked; skipped silently otherwise), each with a dedupe_key so a retried sync
  never repeats a message: new coursework ("assignment:<record id>"), important new emails
  ("email:<record id>", sender + subject only, HTML-escaped, never the body), changed or
  cancelled calendar events within the next 7 days ("calendar:<event id>:<hash of new
  time/status>"), new verified/high-confidence (>= 0.6) deadlines due within 3 days
  ("deadline:<deadline id>"). At most 10 notifications per sync; the rest are summarized in
  one message. Never sends to anyone but the linked owner.
- ``ensure_fresh``: for agent tools / API reads. If the service's state is fresh (last
  success within GOOGLE_SYNC_STALE_MINUTES) do nothing; else sync just that service with a
  small budget. Never raises for upstream/connection problems: returns SourceStatus. While
  the integration is in ERROR because reauthorization is required it returns that status
  at once (no network: the stored refresh token is known to be dead).
- ``status``: SyncStateItem per resource.

Implementation notes:
- Services skipped because the budget ran out get outcome "skipped", error_code
  "budget_exhausted". ``last_synced_at`` is set when at least one service succeeded (fully or
  partially).
- Any IntegrationError from the client or a service rolls the session back first (a failed
  token refresh may leave the integration row locked in the transaction).
- A deadline notification is not sent for coursework already announced as a new assignment
  in the same sync. Notifications whose dedupe key already exists are not counted against
  the cap; the summary message is keyed by a hash of the summarized keys and lists them in
  its payload, so a retried sync does not send the summarized items individually later.
  Phase 6 monitoring digests ("digest:<hash>") list covered keys the same way and count as
  summaries here; ``calendar_change_key`` and ``covered_dedupe_keys`` are shared with
  app.monitoring so the automated and the manual path never notify the same change twice.
- ``SyncReport.new_deadline_ids`` carries the deadlines created by this run's refresh.
- Phase 6 hooks: after the services ran, ``apply_calendar_change_hooks`` recomputes the
  scheduled reminders of every changed or cancelled event (``on_target_changed``) and marks
  the daily plans dirty once (``mark_plans_dirty``) when any event was new, changed or
  cancelled, then commits. Every caller of ``sync``/``ensure_fresh`` (POST /sync, context
  refreshes, agent tools, conflict checks, the monitoring job) is covered. It is idempotent
  with monitoring's ``observe_sync`` (both only recompute / flag) and runs in a SAVEPOINT: a
  hook failure is logged (error type only) and never fails the sync. The Calendar write
  path (``CalendarWriteService``) calls the same function after its own writes.
"""

import hashlib
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.logging import get_logger
from app.domain.contracts import TargetRef
from app.integrations.context.daily import (
    SERVICE_SOURCES,
    freshness_of,
    service_for_resource,
    service_status,
)
from app.integrations.context.deadlines import (
    TURNED_IN_STATES,
    DeadlineService,
    safe_zone,
    submission_state,
    user_timezone,
)
from app.integrations.errors import (
    IntegrationError,
    IntegrationNotConnectedError,
    ReauthorizationRequiredError,
)
from app.integrations.google.calendar import CalendarService
from app.integrations.google.classroom import ClassroomService
from app.integrations.google.gmail import GmailService
from app.integrations.google.http import GoogleApiClient
from app.integrations.google.scopes import ALL_SERVICES, GoogleService, has_service
from app.integrations.sync_state import SyncStateRepository
from app.integrations.types import (
    SourceStatus,
    SyncOutcome,
    SyncReport,
    SyncResult,
    SyncStateItem,
)
from app.models import (
    CalendarEvent,
    DeadlineStatus,
    DeadlineVerification,
    ExternalRecord,
    ExternalRecordType,
    ExtractedDeadline,
    Integration,
    IntegrationProvider,
    IntegrationStatus,
    Notification,
    NotificationStatus,
    NotificationType,
    Reminder,
    ReminderStatus,
    ReminderTargetType,
)
from app.notifications.service import (
    ChannelNotLinkedError,
    NotificationDraft,
    NotificationService,
)
from app.planning.dirty import mark_plans_dirty
from app.reminders.hooks import on_target_changed
from app.telegram.api import BotApi
from app.telegram.formatting import escape, truncate
from app.utils.time import ensure_aware

logger = get_logger(__name__)

MAX_NOTIFICATIONS_PER_SYNC = 10
CALENDAR_NOTIFY_DAYS = 7
DEADLINE_NOTIFY_DAYS = 3
DEADLINE_NOTIFY_MIN_CONFIDENCE = 0.6
_TEXT_LIMIT = 200
SUMMARY_PREFIX = "sync_summary:"
# Phase 6 monitoring digests (app/monitoring) also list the dedupe keys they cover under
# SUMMARY_COVERS, so neither path sends an item the other already summarized.
DIGEST_PREFIX = "digest:"
SUMMARY_COVERS = "covered_dedupe_keys"
SUMMARY_LOOKBACK_DAYS = 30
REAUTH_CODE = ReauthorizationRequiredError.code


@dataclass(frozen=True)
class _Pending:
    kind: str  # assignment, email, calendar, deadline
    draft: NotificationDraft


def _short_hash(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


def _fmt(value: datetime, zone: ZoneInfo, has_time: bool = True) -> str:
    local = ensure_aware(value).astimezone(zone)
    return f"{local:%a %d %b %H:%M}" if has_time else f"{local:%a %d %b}"


def _t(value: str | None, fallback: str = "") -> str:
    return escape(truncate(value or fallback, _TEXT_LIMIT))


def calendar_change_key(event: CalendarEvent) -> str:
    """Dedupe key of a changed/cancelled event notification (shared with app.monitoring)."""
    starts, ends = ensure_aware(event.starts_at), ensure_aware(event.ends_at)
    return f"calendar:{event.id}:{_short_hash(starts.isoformat(), ends.isoformat(), event.status)}"


async def covered_dedupe_keys(
    session: AsyncSession, user_id: uuid.UUID, *, since: datetime
) -> set[str]:
    """Dedupe keys already covered by a sync summary or a monitoring digest created since
    ``since`` (never sent individually afterwards)."""
    rows = await session.scalars(
        select(Notification)
        .where(
            Notification.user_id == user_id,
            or_(
                Notification.dedupe_key.like(SUMMARY_PREFIX + "%"),
                Notification.dedupe_key.like(DIGEST_PREFIX + "%"),
            ),
            Notification.created_at >= since,
        )
        .order_by(Notification.created_at.desc())
        .limit(100)
    )
    covered: set[str] = set()
    for row in rows.all():
        keys = (row.payload or {}).get(SUMMARY_COVERS)
        if isinstance(keys, list):
            covered.update(str(k) for k in keys)
    return covered


def _unique(*groups: Iterable[uuid.UUID]) -> list[uuid.UUID]:
    seen: list[uuid.UUID] = []
    for group in groups:
        for item in group:
            if item not in seen:
                seen.append(item)
    return seen


async def apply_calendar_change_hooks(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    changed_event_ids: Iterable[uuid.UUID],
    cancelled_event_ids: Iterable[uuid.UUID] = (),
    *,
    now: datetime,
    new_event_ids: Iterable[uuid.UUID] = (),
    previous_starts: Iterable[datetime] = (),
    previous_known: bool = False,
) -> bool:
    """Run the Phase 6 hooks for Calendar rows that a sync or a write just changed.

    - ``on_target_changed`` for each changed or cancelled event that has scheduled
      reminders (it re-times them, or cancels them for a cancelled event);
    - ``mark_plans_dirty`` once, from the earliest affected local date (the stored start of
      every given event plus ``previous_starts``), never earlier than the user's local
      today (past plans are never regenerated). Unless ``previous_known`` (the write path,
      which knows the time an event had before), today is included: a sync no longer knows
      where a moved event was.

    Runs in a SAVEPOINT of ``session`` (the session holding the rows), flushes and never
    commits. Any failure is logged with its error type only and swallowed; returns whether
    the hooks ran. Idempotent: calling it again for the same change only recomputes."""
    targets = _unique(changed_event_ids, cancelled_event_ids)
    all_ids = _unique(targets, new_event_ids)
    starts = list(previous_starts)
    if not all_ids and not starts:
        return False
    try:
        async with session.begin_nested():
            # The session may not autoflush, and the reminder recompute re-reads rows with
            # populate_existing: unflushed row changes would be overwritten by stale values.
            await session.flush()
            zone = safe_zone(
                await user_timezone(session, settings, user_id), settings.default_timezone
            )
            today = now.astimezone(zone).date()
            days: list[date] = [] if previous_known else [today]
            if all_ids:
                rows = await session.scalars(
                    select(CalendarEvent.starts_at).where(
                        CalendarEvent.user_id == user_id, CalendarEvent.id.in_(all_ids)
                    )
                )
                starts.extend(rows.all())
            days.extend(ensure_aware(s).astimezone(zone).date() for s in starts)
            if targets:
                with_reminders = await session.scalars(
                    select(Reminder.calendar_event_id)
                    .where(
                        Reminder.user_id == user_id,
                        Reminder.calendar_event_id.in_(targets),
                        Reminder.status == ReminderStatus.SCHEDULED,
                    )
                    .distinct()
                )
                for event_id in with_reminders.all():
                    if event_id is None:
                        continue
                    await on_target_changed(
                        session,
                        settings,
                        user_id,
                        TargetRef(ReminderTargetType.CALENDAR_EVENT, event_id),
                        now=now,
                    )
            if days:
                await mark_plans_dirty(session, user_id, from_day=max(min(days), today), now=now)
    except Exception as exc:  # hooks never fail a sync or a completed Google write
        logger.warning("calendar_change_hooks_failed", error_type=type(exc).__name__)
        return False
    return True


def needs_reauthorization(results: list[SyncResult]) -> bool:
    return any(r.error_code == REAUTH_CODE for r in results)


def usable(results: list[SyncResult]) -> bool:
    """At least one service stored data (fully or partially)."""
    return any(r.outcome in ("succeeded", "partial") for r in results)


class SyncCoordinator:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        user_id: uuid.UUID,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        bot: BotApi | None = None,
    ) -> None:
        self.session = session
        self.settings = settings
        self.user_id = user_id
        self.now = now
        self.bot = bot
        # Overridable in tests (never patch time.monotonic globally: the event loop uses it).
        self.monotonic: Callable[[], float] = time.monotonic

    # --- sync ----------------------------------------------------------------------------------

    async def _run_service(
        self, service: GoogleService, client: GoogleApiClient, deadline: float
    ) -> list[SyncResult]:
        args = (self.session, self.settings, self.user_id)
        try:
            if service == "calendar":
                return await CalendarService(*args, now=self.now).sync(client, deadline=deadline)
            if service == "classroom":
                return await ClassroomService(*args, now=self.now).sync(client, deadline=deadline)
            return await GmailService(*args, now=self.now).sync(client, deadline=deadline)
        except IntegrationNotConnectedError:
            raise
        except IntegrationError as exc:  # services should not raise; stay robust anyway
            # (a ReauthorizationRequiredError raised here becomes the same failed result the
            # services return for it).
            await self.session.rollback()
            logger.warning("google_sync_service_failed", service=service, error_code=exc.code)
            return [self._result(service, "failed", exc.code)]

    def _result(self, service: GoogleService, outcome: SyncOutcome, code: str | None) -> SyncResult:
        return SyncResult(
            source=SERVICE_SOURCES[service],
            resource=service,
            outcome=outcome,
            error_code=code,
            finished_at=self.now(),
        )

    async def sync(
        self,
        services: list[GoogleService] | None = None,
        *,
        notify: bool = False,
        budget_seconds: float | None = None,
    ) -> SyncReport:
        started = self.now()
        budget = (
            budget_seconds
            if budget_seconds is not None
            else self.settings.google_sync_budget_seconds
        )
        deadline = self.monotonic() + budget
        requested = [s for s in ALL_SERVICES if services is None or s in services]
        results: list[SyncResult] = []
        try:
            async with GoogleApiClient(
                self.session, self.settings, self.user_id, now=self.now
            ) as client:
                integration = await client.integration()
                integration_id = integration.id
                scopes = await client.granted_scopes()
                reauth = False
                for service in requested:
                    if not has_service(scopes, service):
                        results.append(self._result(service, "skipped", "insufficient_scope"))
                        continue
                    if reauth:
                        # The token is revoked: another service would only call Google's
                        # token endpoint again with it.
                        results.append(self._result(service, "skipped", REAUTH_CODE))
                        continue
                    if self.monotonic() >= deadline:
                        results.append(self._result(service, "skipped", "budget_exhausted"))
                        continue
                    service_results = await self._run_service(service, client, deadline)
                    results.extend(service_results)
                    reauth = needs_reauthorization(service_results)
        except IntegrationError:
            await self.session.rollback()
            raise

        new_deadlines = await DeadlineService(
            self.session, self.settings, self.user_id, now=self.now
        ).refresh()
        await self._calendar_hooks(results)

        if usable(results):
            row = await self.session.scalar(
                select(Integration)
                .where(Integration.id == integration_id, Integration.user_id == self.user_id)
                .execution_options(populate_existing=True)
            )
            if row is not None:
                row.last_synced_at = self.now()
                await self.session.commit()

        sent = 0
        if notify and self.bot is not None:
            try:
                sent = await self._notify(results, new_deadlines)
            except Exception as exc:  # notifications never fail a completed sync
                logger.warning("google_sync_notify_failed", error_class=type(exc).__name__)
                await self.session.rollback()
        logger.info(
            "google_sync_finished",
            results=len(results),
            outcomes=[r.outcome for r in results],
            new_deadlines=len(new_deadlines),
            notifications=sent,
        )
        return SyncReport(
            started_at=started,
            finished_at=self.now(),
            results=results,
            notifications_sent=sent,
            new_deadline_ids=new_deadlines,
        )

    async def _calendar_hooks(self, results: list[SyncResult]) -> None:
        """Reminder recompute + dirty plans for the Calendar rows this run changed."""
        new_ids = self._ids(results, "google_calendar", "new_item_ids")
        changed = [
            i for i in self._ids(results, "google_calendar", "changed_item_ids") if i not in new_ids
        ]
        if not new_ids and not changed:
            return
        if await apply_calendar_change_hooks(
            self.session,
            self.settings,
            self.user_id,
            changed,
            now=self.now(),
            new_event_ids=new_ids,
        ):
            await self.session.commit()

    # --- notifications -------------------------------------------------------------------------

    def _ids(self, results: list[SyncResult], source: str, attr: str) -> list[uuid.UUID]:
        seen: list[uuid.UUID] = []
        for result in results:
            if result.source != source:
                continue
            for item in getattr(result, attr):
                if item not in seen:
                    seen.append(item)
        return seen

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

    def _draft(
        self, kind: str, ntype: NotificationType, title: str, message: str, key: str
    ) -> _Pending:
        return _Pending(
            kind,
            NotificationDraft(
                user_id=self.user_id,
                notification_type=ntype,
                title=title,
                message=message,
                dedupe_key=key,
            ),
        )

    async def _collect(
        self, results: list[SyncResult], new_deadlines: list[uuid.UUID]
    ) -> list[_Pending]:
        zone = safe_zone(
            await user_timezone(self.session, self.settings, self.user_id),
            self.settings.default_timezone,
        )
        now = self.now()
        pending: list[_Pending] = []

        announced: set[uuid.UUID] = set()
        for record in await self._records(self._ids(results, "google_classroom", "new_item_ids")):
            if record.record_type != ExternalRecordType.COURSEWORK or record.removed_at:
                continue
            if submission_state(record) in TURNED_IN_STATES:
                continue
            announced.add(record.id)
            course = (record.data or {}).get("course_name")
            lines = [f"<b>{_t(record.title, '(untitled)')}</b>"]
            if course:
                lines.append(f"Course: {_t(str(course))}")
            lines.append(
                f"Due: {_fmt(record.due_at, zone, record.due_has_time)}"
                if record.due_at
                else "No due date"
            )
            pending.append(
                self._draft(
                    "assignment",
                    NotificationType.ASSIGNMENT,
                    "New assignment",
                    "\n".join(lines),
                    f"assignment:{record.id}",
                )
            )

        for record in await self._records(self._ids(results, "gmail", "new_item_ids")):
            if record.record_type != ExternalRecordType.EMAIL or record.removed_at:
                continue
            if not (record.data or {}).get("is_important"):
                continue
            message = (
                f"From: {_t(record.author, '(unknown sender)')}\n"
                f"Subject: {_t(record.title, '(no subject)')}"
            )
            pending.append(
                self._draft(
                    "email",
                    NotificationType.EMAIL,
                    "Important email",
                    message,
                    f"email:{record.id}",
                )
            )

        changed = self._ids(results, "google_calendar", "changed_item_ids")
        if changed:
            rows = await self.session.scalars(
                select(CalendarEvent).where(
                    CalendarEvent.user_id == self.user_id, CalendarEvent.id.in_(changed)
                )
            )
            events = {e.id: e for e in rows.all()}
            horizon = now + timedelta(days=CALENDAR_NOTIFY_DAYS)
            for event_id in changed:
                event = events.get(event_id)
                if event is None:
                    continue
                starts, ends = ensure_aware(event.starts_at), ensure_aware(event.ends_at)
                if ends < now or starts > horizon:
                    continue
                when = _fmt(starts, zone, not event.is_all_day)
                if event.status == "cancelled":
                    title, body = "Event cancelled", f"<b>{_t(event.title)}</b>\nWas: {when}"
                else:
                    title, body = "Event changed", f"<b>{_t(event.title)}</b>\nNow: {when}"
                    if not event.is_all_day:
                        body += f" to {ends.astimezone(zone):%H:%M}"
                pending.append(
                    self._draft(
                        "calendar change",
                        NotificationType.CALENDAR_CHANGE,
                        title,
                        body,
                        calendar_change_key(event),
                    )
                )

        if new_deadlines:
            deadline_rows = await self.session.scalars(
                select(ExtractedDeadline)
                .where(
                    ExtractedDeadline.user_id == self.user_id,
                    ExtractedDeadline.id.in_(new_deadlines),
                    ExtractedDeadline.status == DeadlineStatus.OPEN,
                )
                .order_by(ExtractedDeadline.due_at, ExtractedDeadline.id)
            )
            horizon = now + timedelta(days=DEADLINE_NOTIFY_DAYS)
            for row in deadline_rows.all():
                due = ensure_aware(row.due_at)
                if due < now or due > horizon:
                    continue
                verified = row.verification == DeadlineVerification.VERIFIED
                if not verified and row.confidence < DEADLINE_NOTIFY_MIN_CONFIDENCE:
                    continue
                if row.external_record_id is not None and row.external_record_id in announced:
                    continue
                message = f"<b>{_t(row.title)}</b>\nDue: {_fmt(due, zone, row.due_has_time)}"
                if not verified:
                    message += f"\n(inferred, confidence {row.confidence:.0%})"
                pending.append(
                    self._draft(
                        "deadline",
                        NotificationType.DEADLINE,
                        "Deadline soon" if verified else "Possible deadline soon",
                        message,
                        f"deadline:{row.id}",
                    )
                )
        return pending

    async def _summarized_keys(self) -> set[str]:
        """Dedupe keys already covered by a recent summary message (never sent again)."""
        return await covered_dedupe_keys(
            self.session,
            self.user_id,
            since=self.now() - timedelta(days=SUMMARY_LOOKBACK_DAYS),
        )

    async def _notify(self, results: list[SyncResult], new_deadlines: list[uuid.UUID]) -> int:
        assert self.bot is not None
        service = NotificationService(self.session, self.settings, self.bot, self.now)
        if not await service.is_linked(self.user_id):
            return 0  # only the linked owner is ever notified
        pending = await self._collect(results, new_deadlines)
        if not pending:
            return 0
        keys = [p.draft.dedupe_key for p in pending if p.draft.dedupe_key]
        existing = set(
            (
                await self.session.scalars(
                    select(Notification.dedupe_key).where(
                        Notification.user_id == self.user_id, Notification.dedupe_key.in_(keys)
                    )
                )
            ).all()
        )
        existing |= await self._summarized_keys()
        fresh = [p for p in pending if p.draft.dedupe_key not in existing]
        to_send = fresh[:MAX_NOTIFICATIONS_PER_SYNC]
        rest = fresh[MAX_NOTIFICATIONS_PER_SYNC:]
        drafts = [p.draft for p in to_send]
        if rest:
            counts: dict[str, int] = {}
            for p in rest:
                counts[p.kind] = counts.get(p.kind, 0) + 1
            parts = [f"{n} {kind if n == 1 else kind + 's'}" for kind, n in sorted(counts.items())]
            summary_key = _short_hash(*sorted(str(p.draft.dedupe_key) for p in rest))
            drafts.append(
                NotificationDraft(
                    user_id=self.user_id,
                    notification_type=NotificationType.SYSTEM,
                    title="More updates",
                    message=escape(
                        f"{len(rest)} more updates from Google: {', '.join(parts)}. "
                        "Ask NEXUS for details."
                    ),
                    payload={SUMMARY_COVERS: [p.draft.dedupe_key for p in rest]},
                    dedupe_key=f"{SUMMARY_PREFIX}{summary_key}",
                )
            )
        sent = 0
        for draft in drafts:
            try:
                row = await service.notify(draft)
            except ChannelNotLinkedError:
                return sent
            except Exception as exc:
                logger.warning(
                    "google_sync_notification_failed",
                    notification_type=draft.notification_type.value,
                    error_class=type(exc).__name__,
                )
                continue
            if row.status == NotificationStatus.SENT:
                sent += 1
        return sent

    # --- freshness ---------------------------------------------------------------------------

    async def ensure_fresh(
        self, service: GoogleService, *, budget_seconds: float = 15.0
    ) -> SourceStatus:
        status = await service_status(
            self.session, self.settings, self.user_id, self.now(), service
        )
        if status.freshness in ("fresh", "not_connected", "missing_scope"):
            return status
        if await self._awaiting_reauthorization():
            # The refresh token is dead until Google is reconnected: no network at all.
            return SourceStatus(
                source=SERVICE_SOURCES[service],
                freshness="error",
                last_success_at=status.last_success_at,
                error_code=REAUTH_CODE,
            )
        try:
            report = await self.sync([service], budget_seconds=budget_seconds)
        except IntegrationNotConnectedError:
            await self.session.rollback()
            return SourceStatus(source=SERVICE_SOURCES[service], freshness="not_connected")
        except IntegrationError as exc:
            await self.session.rollback()
            logger.info("google_ensure_fresh_failed", service=service, error_code=exc.code)
            return SourceStatus(
                source=SERVICE_SOURCES[service],
                freshness="error",
                last_success_at=status.last_success_at,
                error_code=exc.code,
            )
        if needs_reauthorization(report.results):
            return SourceStatus(
                source=SERVICE_SOURCES[service],
                freshness="error",
                last_success_at=status.last_success_at,
                error_code=REAUTH_CODE,
            )
        return await service_status(self.session, self.settings, self.user_id, self.now(), service)

    async def _awaiting_reauthorization(self) -> bool:
        integration = await self.session.scalar(
            select(Integration)
            .where(
                Integration.user_id == self.user_id,
                Integration.provider == IntegrationProvider.GOOGLE,
            )
            .execution_options(populate_existing=True)
        )
        return (
            integration is not None
            and integration.status == IntegrationStatus.ERROR
            and (integration.last_error or "").split(":", 1)[0].strip() == REAUTH_CODE
        )

    async def status(self) -> list[SyncStateItem]:
        integration = await self.session.scalar(
            select(Integration).where(
                Integration.user_id == self.user_id,
                Integration.provider == IntegrationProvider.GOOGLE,
            )
        )
        if integration is None:
            return []
        states = await SyncStateRepository(self.session, self.now).list_for_user(self.user_id)
        now = self.now()
        items: list[SyncStateItem] = []
        for state in states:
            service = service_for_resource(state.resource)
            if state.integration_id != integration.id or service is None:
                continue
            freshness, _, _ = freshness_of([state], now, self.settings.google_sync_stale_minutes)
            items.append(
                SyncStateItem(
                    source=SERVICE_SOURCES[service],
                    resource=state.resource,
                    last_attempt_at=(
                        ensure_aware(state.last_attempt_at) if state.last_attempt_at else None
                    ),
                    last_success_at=(
                        ensure_aware(state.last_success_at) if state.last_success_at else None
                    ),
                    last_error=state.last_error,
                    consecutive_failures=state.consecutive_failures,
                    items_synced=state.items_synced,
                    has_cursor=state.cursor is not None,
                    retry_after=ensure_aware(state.retry_after) if state.retry_after else None,
                    freshness=freshness,
                )
            )
        return items

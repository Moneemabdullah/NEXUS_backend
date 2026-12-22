"""Google Calendar: calendar list, incremental event sync into ``calendar_events``,
categorization and read queries. (Workstream C)

Contract:
- Sync resource per calendar: "calendar:<calendarId>" (lease via SyncStateRepository).
  Synced calendars: every calendarList entry with selected=true (or primary).
- First sync: events.list with singleEvents=true, timeMin = now - CALENDAR_SYNC_PAST_DAYS,
  timeMax = now + CALENDAR_SYNC_FUTURE_DAYS, showDeleted=true, maxResults=250, paginated;
  store ``nextSyncToken`` as the cursor. Later syncs pass syncToken only (Google forbids
  timeMin/timeMax with it). A 410 (code "sync_token_expired") -> reset cursor and do a full
  sync. Cancelled events -> status "cancelled" (kept; queries exclude them by default).
- Upsert into CalendarEvent (source=GOOGLE_CALENDAR) keyed by (user_id, source, external_id)
  where external_id = f"{calendar_id}/{event_id}", or "sha256:<hex>" of it when longer than
  255. All-day events (date only): starts_at = local midnight of start.date in the calendar's
  time zone, ends_at = local midnight of end.date (exclusive), is_all_day=True. Timed events
  keep their offsets (stored UTC). Titles default to "(no title)"; description truncated to
  MAX_DESCRIPTION_CHARS. ends_at < starts_at is clamped to starts_at.
- Category: ``categorize`` (pure). User per-calendar category from
  Integration.settings["calendar_categories"][calendar_id] wins (source "calendar"); else
  keywords (source "keyword"): deadline words (deadline, due, submission, exam?) -> DEADLINE
  only for "deadline"/"due"/"submission"; class/lecture/lab/tutorial/course code pattern
  like "CSE 101" -> UNIVERSITY; meeting/standup/sync/1:1/interview/client -> WORK; else OTHER
  (source "default"). Never assume university.
- SyncResult.new_item_ids / changed_item_ids are CalendarEvent ids (changed = time, title,
  location or status changed) — used for "calendar change" notifications.
- Read queries never call Google and only return rows of ``user_id``.
- ``upsert_event`` is the only Google-event -> row mapper (sync pages and the Phase 6 write
  path both use it). Besides the fields above it stores ``etag`` (sent as If-Match on
  writes), ``organizer_self`` (``organizer.self``; None when Google sent no organizer) and
  ``nexus_key`` (``extendedProperties.private.nexus_key`` of events NEXUS created).
- ``free_busy`` asks Google's freeBusy endpoint (live, read scope) for busy intervals, for
  conflict checks beyond the synced window.
"""

import hashlib
import html
import math
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import NotFoundError
from app.core.logging import get_logger
from app.integrations.errors import (
    ExternalRateLimitError,
    ExternalServiceError,
    InsufficientScopeError,
    IntegrationError,
    IntegrationNotConnectedError,
    ReauthorizationRequiredError,
)
from app.integrations.google.credentials import GoogleCredentialStore
from app.integrations.google.http import GoogleApiClient
from app.integrations.sync_state import SyncStateRepository, lease_seconds_for
from app.integrations.types import (
    MAX_DESCRIPTION_CHARS,
    CalendarEventItem,
    CalendarInfo,
    EventConflict,
    SyncResult,
)
from app.models import (
    CalendarEvent,
    DataSource,
    EventCategory,
    Integration,
    IntegrationStatus,
    IntegrationSyncState,
    UserProfile,
)
from app.utils.time import ensure_aware

CALENDAR_API = "https://www.googleapis.com/calendar/v3"
CALENDAR_LIST_URL = CALENDAR_API + "/users/me/calendarList"
FREE_BUSY_URL = CALENDAR_API + "/freeBusy"
MAX_FREE_BUSY_DAYS = 60  # Google's limit on a freeBusy window is around two months

SOURCE = "google_calendar"
SETTINGS_KEY = "calendar_categories"
NO_TITLE = "(no title)"
PAGE_SIZE = 250
MAX_EVENT_PAGES = 20
MAX_EXTERNAL_ID = 255
DEFAULT_RATE_LIMIT_RETRY_SECONDS = 60.0

# Error codes after which no other calendar can succeed in this run.
_FATAL_CODES = frozenset(
    {
        ReauthorizationRequiredError.code,
        InsufficientScopeError.code,
        IntegrationNotConnectedError.code,
    }
)
SYNC_TOKEN_EXPIRED = "sync_token_expired"  # noqa: S105 (an error code)
LEASE_LOST = "lease_lost"

logger = get_logger(__name__)


# --- categorization -------------------------------------------------------------------------

_DEADLINE_RE = re.compile(r"\b(deadline|due|submission)\b", re.IGNORECASE)
_UNIVERSITY_RE = re.compile(r"\b(class(es)?|lectures?|labs?|tutorials?)\b", re.IGNORECASE)
# Course codes such as "CSE 101", "MATH-2010", "PHY101L" (case-sensitive: upper-case prefix).
_COURSE_CODE_RE = re.compile(r"\b[A-Z]{2,4}[ -]?\d{3,4}[A-Z]?\b")
_WORK_RE = re.compile(
    r"\b(meetings?|stand-?ups?|sync|1:1|1-on-1|one-on-one|interviews?|clients?)\b",
    re.IGNORECASE,
)


def _keyword_category(text: str) -> EventCategory | None:
    if not text:
        return None
    if _DEADLINE_RE.search(text):
        return EventCategory.DEADLINE
    if _UNIVERSITY_RE.search(text) or _COURSE_CODE_RE.search(text):
        return EventCategory.UNIVERSITY
    if _WORK_RE.search(text):
        return EventCategory.WORK
    return None


def categorize(
    title: str,
    description: str | None,
    *,
    calendar_category: EventCategory | None,
) -> tuple[EventCategory, str]:
    """(category, category_source)."""
    if calendar_category is not None:
        return calendar_category, "calendar"
    # The title is the strongest signal; the description is only a fallback.
    for text in (title, description or ""):
        found = _keyword_category(text)
        if found is not None:
            return found, "keyword"
    return EventCategory.OTHER, "default"


# --- helpers ----------------------------------------------------------------------------------

_BREAK_RE = re.compile(r"<\s*(br|/p|/div|/li)\s*/?\s*>", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
_SPACES_RE = re.compile(r"[ \t\r\f\v]+")
_NEWLINES_RE = re.compile(r"\n{3,}")


def clean_description(raw: object) -> str | None:
    """Plain text from a (possibly HTML) Google description, truncated. Untrusted data."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = _BREAK_RE.sub("\n", raw)
    text = _TAG_RE.sub("", text)
    text = html.unescape(text)
    text = _SPACES_RE.sub(" ", text)
    text = _NEWLINES_RE.sub("\n\n", "\n".join(line.strip() for line in text.split("\n")))
    text = text.strip()
    if not text:
        return None
    if len(text) > MAX_DESCRIPTION_CHARS:
        text = text[: MAX_DESCRIPTION_CHARS - 1].rstrip() + "…"
    return text


def external_event_id(calendar_id: str, event_id: str) -> str:
    raw = f"{calendar_id}/{event_id}"
    if len(raw) <= MAX_EXTERNAL_ID:
        return raw
    return "sha256:" + hashlib.sha256(raw.encode()).hexdigest()


def _zone(name: object) -> ZoneInfo | None:
    if not isinstance(name, str) or not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def _clip(value: object, length: int) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return value[:length]


def _parse_rfc3339(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


@dataclass
class _Times:
    starts_at: datetime
    ends_at: datetime
    is_all_day: bool
    timezone: str | None


def _event_times(event: dict[str, Any], fallback_tz: str) -> _Times | None:
    """UTC start/end of a Google event; None when its times are missing or malformed."""
    start = event.get("start") if isinstance(event.get("start"), dict) else None
    end = event.get("end") if isinstance(event.get("end"), dict) else None
    if start is None:
        return None
    end = end or start
    tz_name = start.get("timeZone") or fallback_tz
    zone = _zone(tz_name) or _zone(fallback_tz) or UTC
    tz_label = tz_name if _zone(tz_name) else fallback_tz

    if start.get("date"):
        try:
            start_day = date.fromisoformat(str(start["date"]))
            end_day = date.fromisoformat(str(end.get("date") or start["date"]))
        except ValueError:
            return None
        if end_day <= start_day and not end.get("date"):
            end_day = start_day + timedelta(days=1)
        starts = datetime(start_day.year, start_day.month, start_day.day, tzinfo=zone)
        ends = datetime(end_day.year, end_day.month, end_day.day, tzinfo=zone)
        all_day = True
    else:
        parsed_start = _parse_rfc3339(start.get("dateTime"))
        if parsed_start is None:
            return None
        parsed_end = _parse_rfc3339(end.get("dateTime")) or parsed_start
        end_zone = _zone(end.get("timeZone")) or zone
        starts = parsed_start if parsed_start.tzinfo else parsed_start.replace(tzinfo=zone)
        ends = parsed_end if parsed_end.tzinfo else parsed_end.replace(tzinfo=end_zone)
        all_day = False
    starts_utc = starts.astimezone(UTC)
    ends_utc = max(ends.astimezone(UTC), starts_utc)
    return _Times(starts_utc, ends_utc, all_day, _clip(tz_label, 64))


_NEXUS_KEY_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,64}$")


def _etag(event: dict[str, Any]) -> str | None:
    value = event.get("etag")
    if isinstance(value, str) and 0 < len(value) <= 64:
        return value
    return None


def _organizer_self(event: dict[str, Any]) -> bool | None:
    organizer = event.get("organizer")
    if not isinstance(organizer, dict):
        return None
    return organizer.get("self") is True


def _nexus_key(event: dict[str, Any]) -> str | None:
    props = event.get("extendedProperties")
    private = props.get("private") if isinstance(props, dict) else None
    value = private.get("nexus_key") if isinstance(private, dict) else None
    if isinstance(value, str) and _NEXUS_KEY_RE.match(value):
        return value
    return None


def _rfc3339_utc(value: datetime) -> str:
    return ensure_aware(value).astimezone(UTC).isoformat().replace("+00:00", "Z")


def _calendar_categories(integration: Integration) -> dict[str, EventCategory]:
    raw = (integration.settings or {}).get(SETTINGS_KEY)
    result: dict[str, EventCategory] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            try:
                result[str(key)] = EventCategory(value)
            except ValueError:
                continue
    return result


def _utc(value: datetime) -> datetime:
    return ensure_aware(value).astimezone(UTC)


def _to_item(row: CalendarEvent) -> CalendarEventItem:
    return CalendarEventItem(
        id=row.id,
        source="google_calendar" if row.source == DataSource.GOOGLE_CALENDAR else "manual",
        external_id=row.external_id,
        calendar_id=row.calendar_id,
        title=row.title,
        description=row.description,
        location=row.location,
        starts_at=_utc(row.starts_at),
        ends_at=_utc(row.ends_at),
        is_all_day=row.is_all_day,
        timezone=row.timezone,
        category=row.category,
        category_source=row.category_source,
        status=row.status,
        html_link=row.html_link,
        recurring_event_id=row.recurring_event_id,
        external_updated_at=_utc(row.external_updated_at) if row.external_updated_at else None,
    )


@dataclass
class _Progress:
    upserted: int = 0
    removed: int = 0
    new_ids: list[uuid.UUID] = field(default_factory=list)
    changed_ids: list[uuid.UUID] = field(default_factory=list)
    seen: set[str] = field(default_factory=set)

    def changed(self, event_id: uuid.UUID) -> None:
        if event_id not in self.new_ids and event_id not in self.changed_ids:
            self.changed_ids.append(event_id)


class _DeadlineReached(Exception):
    pass


class _LeaseLost(Exception):
    """The sync state's lease expired and may now be held by another request."""


class CalendarService:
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

    # --- live (Google) ---------------------------------------------------------------------

    async def list_calendars(self, client: GoogleApiClient) -> list[CalendarInfo]:
        await client.require_service("calendar")
        integration = await client.integration()
        categories = _calendar_categories(integration)
        calendars: list[CalendarInfo] = []
        async for page in client.pages(CALENDAR_LIST_URL, {"maxResults": PAGE_SIZE}):
            for entry in page.get("items") or []:
                if not isinstance(entry, dict) or not entry.get("id"):
                    continue
                calendar_id = str(entry["id"])
                primary = bool(entry.get("primary"))
                calendars.append(
                    CalendarInfo(
                        id=calendar_id,
                        summary=str(
                            entry.get("summaryOverride") or entry.get("summary") or calendar_id
                        ),
                        description=clean_description(entry.get("description")),
                        primary=primary,
                        access_role=entry.get("accessRole"),
                        time_zone=entry.get("timeZone"),
                        selected=bool(entry.get("selected")) or primary,
                        category=categories.get(calendar_id),
                    )
                )
        return calendars

    async def free_busy(
        self,
        client: GoogleApiClient,
        start: datetime,
        end: datetime,
        *,
        calendar_ids: tuple[str, ...] = ("primary",),
    ) -> list[tuple[datetime, datetime]]:
        """Busy (start, end) UTC intervals in [start, end) from Google's freeBusy endpoint,
        merged across ``calendar_ids``, sorted. Live; needs the calendar read scope. The
        window is capped at MAX_FREE_BUSY_DAYS. ExternalServiceError when Google reports an
        error for a calendar (the answer would be incomplete)."""
        await client.require_service("calendar")
        start_utc = _utc(start)
        end_utc = min(_utc(end), start_utc + timedelta(days=MAX_FREE_BUSY_DAYS))
        if end_utc <= start_utc:
            return []
        body = {
            "timeMin": _rfc3339_utc(start_utc),
            "timeMax": _rfc3339_utc(end_utc),
            "items": [{"id": calendar_id} for calendar_id in calendar_ids],
        }
        data = await client.post_json(FREE_BUSY_URL, body)
        calendars = data.get("calendars")
        busy: list[tuple[datetime, datetime]] = []
        for calendar_id in calendar_ids:
            entry = calendars.get(calendar_id) if isinstance(calendars, dict) else None
            if not isinstance(entry, dict) or entry.get("errors"):
                logger.warning("calendar.free_busy.incomplete")
                raise ExternalServiceError("Google could not report busy times for a calendar.")
            for period in entry.get("busy") or []:
                if not isinstance(period, dict):
                    continue
                period_start = _parse_rfc3339(period.get("start"))
                period_end = _parse_rfc3339(period.get("end"))
                if period_start is None or period_end is None:
                    continue
                period_start, period_end = _utc(period_start), _utc(period_end)
                if period_end > period_start:
                    busy.append((period_start, period_end))
        return sorted(busy)

    async def sync(self, client: GoogleApiClient, *, deadline: float) -> list[SyncResult]:
        """Sync every selected calendar until ``time.monotonic() >= deadline`` (remaining
        calendars -> outcome "skipped"). Never raises for upstream errors: each failure is a
        SyncResult with error_code (and the sync state records it). Commits."""
        try:
            integration = await client.integration()
            calendars = [c for c in await self.list_calendars(client) if c.selected or c.primary]
        except IntegrationError as exc:
            logger.warning("calendar.sync.list_failed", error_code=exc.code)
            retry = exc.retry_after if isinstance(exc, ExternalRateLimitError) else None
            return [self._result("calendar", "failed", error_code=exc.code, retry_after=retry)]

        user_tz = await self._user_timezone()
        repo = SyncStateRepository(self.session, self.now)
        results: list[SyncResult] = []
        fatal: str | None = None
        for calendar in calendars:
            resource = f"calendar:{calendar.id}"
            if fatal is not None:
                results.append(self._result(resource, "failed", error_code=fatal))
                continue
            if time.monotonic() >= deadline:
                results.append(self._result(resource, "skipped", error_code="deadline_exceeded"))
                continue
            result = await self._sync_calendar(
                client, repo, integration, calendar, user_tz, deadline
            )
            results.append(result)
            if result.outcome == "failed" and result.error_code in _FATAL_CODES:
                fatal = result.error_code
        logger.info(
            "calendar.sync.done",
            calendars=len(calendars),
            outcomes=[r.outcome for r in results],
        )
        return results

    async def _sync_calendar(
        self,
        client: GoogleApiClient,
        repo: SyncStateRepository,
        integration: Integration,
        calendar: CalendarInfo,
        user_tz: str,
        deadline: float,
    ) -> SyncResult:
        resource = f"calendar:{calendar.id}"
        integration_id = integration.id
        lease = lease_seconds_for(self.settings, remaining_budget=deadline - time.monotonic())
        state = await repo.acquire(integration, resource, lease_seconds=lease)
        if state is None:
            existing = await repo.get(integration_id, resource)
            now = self.now()
            if existing is not None and existing.retry_after is not None:
                remaining = (_utc(existing.retry_after) - now).total_seconds()
                if remaining > 0:
                    return self._result(
                        resource,
                        "skipped",
                        error_code=ExternalRateLimitError.code,
                        retry_after=remaining,
                    )
            return self._result(resource, "skipped", error_code="sync_in_progress")

        fallback_tz = (
            calendar.time_zone if calendar.time_zone and _zone(calendar.time_zone) else user_tz
        )
        cursor = state.cursor
        progress = _Progress()
        try:
            try:
                complete, token = await self._fetch(
                    client,
                    integration,
                    calendar.id,
                    fallback_tz,
                    cursor,
                    progress,
                    deadline,
                    renew=lambda: self._renew(repo, state, deadline),
                )
            except IntegrationError as exc:
                # http.py raises code "sync_token_expired" for HTTP 410.
                if exc.code != SYNC_TOKEN_EXPIRED or cursor is None:
                    raise
                logger.info("calendar.sync.token_expired")
                cursor = None
                state.cursor = None
                await self.session.commit()
                complete, token = await self._fetch(
                    client,
                    integration,
                    calendar.id,
                    fallback_tz,
                    None,
                    progress,
                    deadline,
                    renew=lambda: self._renew(repo, state, deadline),
                )
        except _LeaseLost:
            # Another request may hold the lease now: never write its state. What was applied
            # so far is committed; re-applying it later is idempotent.
            logger.warning("calendar.sync.lease_lost")
            return self._result(
                resource,
                "partial" if progress.upserted or progress.removed else "skipped",
                error_code=LEASE_LOST,
                progress=progress,
                incremental=cursor is not None,
            )
        except ExternalRateLimitError as exc:
            retry = exc.retry_after or DEFAULT_RATE_LIMIT_RETRY_SECONDS
            await repo.fail(state, error_code=exc.code, retry_after_seconds=retry)
            logger.warning("calendar.sync.rate_limited", retry_after=retry)
            return self._result(
                resource, "failed", error_code=exc.code, retry_after=retry, progress=progress
            )
        except IntegrationError as exc:
            await repo.fail(state, error_code=exc.code, reset_cursor=exc.code == SYNC_TOKEN_EXPIRED)
            logger.warning("calendar.sync.failed", error_code=exc.code)
            return self._result(resource, "failed", error_code=exc.code, progress=progress)
        except Exception as exc:  # never leave the lease held on an unexpected error
            await self.session.rollback()
            logger.error("calendar.sync.error", error_type=type(exc).__name__)
            fresh = await repo.get(integration_id, resource)
            if fresh is not None:
                await repo.fail(fresh, error_code="internal_error")
            return self._result(resource, "failed", error_code="internal_error", progress=progress)
        except BaseException:
            # Cancelled (tool or turn timeout): free the lease now instead of leaving it held
            # until it expires. The previous cursor stays; re-applying pages is idempotent.
            await self.session.rollback()
            reloaded = await repo.get(integration_id, resource)
            if reloaded is not None:
                await repo.release(reloaded)
            raise

        incremental = cursor is not None
        if not complete or token is None:
            # Out of time or pages: keep the previous cursor; re-applying pages is idempotent.
            await repo.release(state)
            return self._result(
                resource,
                "partial",
                error_code="deadline_exceeded" if not complete else "sync_incomplete",
                progress=progress,
                incremental=incremental,
            )
        if not incremental:
            await self._remove_unseen(calendar.id, progress)
        await repo.succeed(state, cursor=token, items=progress.upserted)
        return self._result(resource, "succeeded", progress=progress, incremental=incremental)

    async def _renew(
        self, repo: SyncStateRepository, state: IntegrationSyncState, deadline: float
    ) -> None:
        """Extend the lease for the rest of the budget; _LeaseLost when it was lost."""
        lease = lease_seconds_for(self.settings, remaining_budget=deadline - time.monotonic())
        if not await repo.renew(state, lease_seconds=lease):
            raise _LeaseLost

    async def _fetch(
        self,
        client: GoogleApiClient,
        integration: Integration,
        calendar_id: str,
        fallback_tz: str,
        cursor: str | None,
        progress: _Progress,
        deadline: float,
        *,
        renew: Callable[[], Awaitable[None]] | None = None,
    ) -> tuple[bool, str | None]:
        """Apply every page. (complete, nextSyncToken). ``renew`` runs between pages."""
        url = f"{CALENDAR_API}/calendars/{quote(calendar_id, safe='')}/events"
        params: dict[str, Any] = {
            "singleEvents": "true",
            "showDeleted": "true",
            "maxResults": PAGE_SIZE,
        }
        if cursor is not None:
            params["syncToken"] = cursor
        else:
            now = self.now()
            params["timeMin"] = (
                (now - timedelta(days=self.settings.calendar_sync_past_days))
                .astimezone(UTC)
                .isoformat()
                .replace("+00:00", "Z")
            )
            params["timeMax"] = (
                (now + timedelta(days=self.settings.calendar_sync_future_days))
                .astimezone(UTC)
                .isoformat()
                .replace("+00:00", "Z")
            )
        category = _calendar_categories(integration).get(calendar_id)
        token: str | None = None
        pages = 0
        async for page in client.pages(url, params, max_pages=MAX_EVENT_PAGES):
            pages += 1
            page_tz = page.get("timeZone") if _zone(page.get("timeZone")) else fallback_tz
            await self._apply_page(
                integration, calendar_id, page.get("items") or [], str(page_tz), category, progress
            )
            await self.session.commit()
            token = page.get("nextSyncToken") or None
            if token is None and page.get("nextPageToken") and time.monotonic() >= deadline:
                return False, None
            if renew is not None and page.get("nextPageToken"):
                await renew()
        if token is None:
            logger.warning("calendar.sync.no_sync_token", pages=pages)
        return True, token

    async def _apply_page(
        self,
        integration: Integration,
        calendar_id: str,
        events: list[Any],
        tz: str,
        category: EventCategory | None,
        progress: _Progress,
    ) -> None:
        by_external: dict[str, dict[str, Any]] = {}
        for event in events:
            if isinstance(event, dict) and event.get("id"):
                by_external[external_event_id(calendar_id, str(event["id"]))] = event
        if not by_external:
            return
        rows = await self.session.scalars(
            select(CalendarEvent).where(
                CalendarEvent.user_id == self.user_id,
                CalendarEvent.source == DataSource.GOOGLE_CALENDAR,
                CalendarEvent.external_id.in_(list(by_external)),
            )
        )
        existing = {row.external_id: row for row in rows.all()}
        for external_id, event in by_external.items():
            progress.seen.add(external_id)
            row = self._apply_event(
                existing.get(external_id),
                integration.id,
                calendar_id,
                external_id,
                event,
                tz,
                category,
                progress,
            )
            if row is not None:
                existing[external_id] = row

    async def upsert_event(
        self,
        integration: Integration,
        calendar_id: str,
        event: dict[str, Any],
        *,
        progress: _Progress | None = None,
    ) -> CalendarEvent | None:
        """Store one Google event JSON (e.g. a write's response) exactly as a sync would.
        Returns the row; None for an event without an id, with invalid times, or cancelled
        and never stored. Flushes nothing and never commits."""
        if not event.get("id"):
            return None
        external_id = external_event_id(calendar_id, str(event["id"]))
        row = await self.session.scalar(
            select(CalendarEvent).where(
                CalendarEvent.user_id == self.user_id,
                CalendarEvent.source == DataSource.GOOGLE_CALENDAR,
                CalendarEvent.external_id == external_id,
            )
        )
        tz = await self._user_timezone()
        category = _calendar_categories(integration).get(calendar_id)
        return self._apply_event(
            row,
            integration.id,
            calendar_id,
            external_id,
            event,
            tz,
            category,
            progress or _Progress(),
        )

    def _apply_event(
        self,
        row: CalendarEvent | None,
        integration_id: uuid.UUID,
        calendar_id: str,
        external_id: str,
        event: dict[str, Any],
        tz: str,
        category: EventCategory | None,
        progress: _Progress,
    ) -> CalendarEvent | None:
        status = str(event.get("status") or "confirmed")[:16]
        if status == "cancelled":
            if row is not None and row.status != "cancelled":
                row.status = "cancelled"
                row.external_updated_at = _parse_rfc3339(event.get("updated"))
                row.etag = _etag(event) or row.etag
                progress.removed += 1
                progress.changed(row.id)
            return row
        times = _event_times(event, tz)
        if times is None:
            logger.warning("calendar.sync.event_skipped", reason="invalid_times")
            return row
        title = (str(event.get("summary") or "").strip() or NO_TITLE)[:300]
        description = clean_description(event.get("description"))
        location = _clip(event.get("location"), 300)
        event_category, category_source = categorize(title, description, calendar_category=category)
        updated = _parse_rfc3339(event.get("updated"))
        values: dict[str, Any] = {
            "integration_id": integration_id,
            "title": title,
            "description": description,
            "location": location,
            "starts_at": times.starts_at,
            "ends_at": times.ends_at,
            "is_all_day": times.is_all_day,
            "timezone": times.timezone,
            "category": event_category,
            "category_source": category_source,
            "status": status,
            "calendar_id": calendar_id[:255],
            "html_link": _clip(event.get("htmlLink"), 2000),
            "recurring_event_id": _clip(event.get("recurringEventId"), 255),
            "external_updated_at": updated.astimezone(UTC) if updated else None,
            "etag": _etag(event),
            "organizer_self": _organizer_self(event),
            "nexus_key": _nexus_key(event),
        }
        if row is None:
            row = CalendarEvent(
                id=uuid.uuid4(),
                user_id=self.user_id,
                source=DataSource.GOOGLE_CALENDAR,
                external_id=external_id,
                **values,
            )
            self.session.add(row)
            progress.new_ids.append(row.id)
        else:
            significant = (
                row.title != title
                or row.location != location
                or row.status != status
                or row.is_all_day != times.is_all_day
                or _utc(row.starts_at) != times.starts_at
                or _utc(row.ends_at) != times.ends_at
            )
            for key, value in values.items():
                if key in ("starts_at", "ends_at", "external_updated_at"):
                    current = getattr(row, key)
                    if current is not None and value is not None and _utc(current) == value:
                        continue
                if getattr(row, key) != value:
                    setattr(row, key, value)
            if significant:
                progress.changed(row.id)
        progress.upserted += 1
        return row

    async def _remove_unseen(self, calendar_id: str, progress: _Progress) -> None:
        """After a complete full sync, stored events of the window that Google no longer
        returned (e.g. deleted while a sync token was expired) are marked cancelled."""
        now = self.now()
        window_start = (now - timedelta(days=self.settings.calendar_sync_past_days)).astimezone(UTC)
        window_end = (now + timedelta(days=self.settings.calendar_sync_future_days)).astimezone(UTC)
        rows = await self.session.scalars(
            select(CalendarEvent).where(
                CalendarEvent.user_id == self.user_id,
                CalendarEvent.source == DataSource.GOOGLE_CALENDAR,
                CalendarEvent.calendar_id == calendar_id[:255],
                CalendarEvent.status != "cancelled",
                CalendarEvent.starts_at < window_end,
                CalendarEvent.ends_at > window_start,
            )
        )
        changed = False
        for row in rows.all():
            if row.external_id not in progress.seen:
                row.status = "cancelled"
                progress.removed += 1
                progress.changed(row.id)
                changed = True
        if changed:
            await self.session.commit()

    def _result(
        self,
        resource: str,
        outcome: str,
        *,
        error_code: str | None = None,
        retry_after: float | None = None,
        progress: _Progress | None = None,
        incremental: bool = False,
    ) -> SyncResult:
        progress = progress or _Progress()
        return SyncResult.model_validate(
            {
                "source": SOURCE,
                "resource": resource,
                "outcome": outcome,
                "items_upserted": progress.upserted,
                "items_removed": progress.removed,
                "new_item_ids": progress.new_ids,
                "changed_item_ids": progress.changed_ids,
                "error_code": error_code,
                "retry_after_seconds": retry_after,
                "incremental": incremental,
                "finished_at": self.now(),
            }
        )

    async def _user_timezone(self) -> str:
        profile = await self.session.scalar(
            select(UserProfile).where(UserProfile.user_id == self.user_id)
        )
        tz = profile.timezone if profile else self.settings.default_timezone
        return tz if _zone(tz) else self.settings.default_timezone

    # --- settings ---------------------------------------------------------------------------

    async def set_calendar_category(self, calendar_id: str, category: EventCategory | None) -> int:
        """Store (None clears) the category of a calendar and re-categorize its stored
        events. Returns the number of events updated. IntegrationNotConnectedError when
        Google is not connected. Commits."""
        store = GoogleCredentialStore(self.session, self.settings, self.now)
        integration = await store.get_integration(self.user_id)
        if (
            integration is None
            or integration.encrypted_credentials is None
            or integration.status not in (IntegrationStatus.CONNECTED, IntegrationStatus.ERROR)
        ):
            raise IntegrationNotConnectedError("Google is not connected.")
        current = dict(integration.settings or {})
        categories = dict(current.get(SETTINGS_KEY) or {})
        if category is None:
            categories.pop(calendar_id, None)
        else:
            categories[calendar_id] = category.value
        current[SETTINGS_KEY] = categories
        integration.settings = current  # a new dict so the JSON change is detected

        rows = await self.session.scalars(
            select(CalendarEvent).where(
                CalendarEvent.user_id == self.user_id,
                CalendarEvent.source == DataSource.GOOGLE_CALENDAR,
                CalendarEvent.calendar_id == calendar_id[:255],
            )
        )
        updated = 0
        for row in rows.all():
            new_category, source = categorize(
                row.title, row.description, calendar_category=category
            )
            if row.category != new_category or row.category_source != source:
                row.category = new_category
                row.category_source = source
                updated += 1
        await self.session.commit()
        logger.info("calendar.category_set", events_updated=updated, cleared=category is None)
        return updated

    # --- stored data --------------------------------------------------------------------------

    async def events_between(
        self,
        start: datetime,
        end: datetime,
        *,
        category: EventCategory | None = None,
        include_cancelled: bool = False,
        limit: int = 200,
    ) -> list[CalendarEventItem]:
        """Events overlapping [start, end), ordered by starts_at. Includes manual events."""
        rows = await self._rows_between(
            start, end, category=category, include_cancelled=include_cancelled, limit=limit
        )
        return [_to_item(row) for row in rows]

    async def _rows_between(
        self,
        start: datetime,
        end: datetime,
        *,
        category: EventCategory | None = None,
        include_cancelled: bool = False,
        limit: int = 200,
    ) -> list[CalendarEvent]:
        start_utc, end_utc = _utc(start), _utc(end)
        query = select(CalendarEvent).where(
            CalendarEvent.user_id == self.user_id,
            CalendarEvent.starts_at < end_utc,
            or_(CalendarEvent.ends_at > start_utc, CalendarEvent.starts_at >= start_utc),
        )
        if category is not None:
            query = query.where(CalendarEvent.category == category)
        if not include_cancelled:
            query = query.where(CalendarEvent.status != "cancelled")
        query = query.order_by(CalendarEvent.starts_at, CalendarEvent.id).limit(max(1, limit))
        result = await self.session.scalars(query)
        return list(result.all())

    async def upcoming(self, *, days: int = 7, limit: int = 50) -> list[CalendarEventItem]:
        now = self.now()
        return await self.events_between(now, now + timedelta(days=max(0, days)), limit=limit)

    async def get_event(self, event_id: uuid.UUID) -> CalendarEventItem:
        """NotFoundError for unknown ids and other users' events."""
        row = await self.session.scalar(
            select(CalendarEvent).where(
                CalendarEvent.id == event_id, CalendarEvent.user_id == self.user_id
            )
        )
        if row is None:
            raise NotFoundError("Calendar event not found.")
        return _to_item(row)

    async def conflicts(self, start: datetime, end: datetime) -> list[EventConflict]:
        """Overlapping non-cancelled, non-all-day events in the window."""
        rows = await self._rows_between(start, end, limit=1000)
        items = sorted(
            (_to_item(row) for row in rows if not row.is_all_day),
            key=lambda item: (item.starts_at, item.ends_at),
        )
        found: list[EventConflict] = []
        for index, first in enumerate(items):
            for second in items[index + 1 :]:
                if second.starts_at >= first.ends_at:
                    break
                overlap = min(first.ends_at, second.ends_at) - second.starts_at
                seconds = overlap.total_seconds()
                if seconds <= 0:
                    continue
                found.append(
                    EventConflict(
                        first=first, second=second, overlap_minutes=math.ceil(seconds / 60)
                    )
                )
        return found

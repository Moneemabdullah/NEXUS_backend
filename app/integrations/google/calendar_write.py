"""Controlled Google Calendar writes (Phase 6): create, patch, delete and recurring insert on
the owner's **primary** calendar.

Contract:
- Every method first requires the ``calendar`` read service and the ``calendar_write``
  capability (``calendar.events.owned``) to be granted: InsufficientScopeError otherwise.
- Request bodies are built only from validated fields (``EventSpec`` / ``EventPatch``):
  summary, start/end, location, description, popup reminder overrides (at most 5, each
  0..40320 minutes), optional RRULE recurrence, and
  ``extendedProperties.private.nexus_key``. Never attendees, conference data or anything
  else. Every write sends ``sendUpdates=none``.
- Idempotent create: the event id is ``event_id_for(seed)`` (base32hex of SHA-256, the
  alphabet Google allows for client ids) and ``nexus_key_for(seed)`` is stored on the event,
  where the caller's seed is stable for one logical request (e.g. the approval id).
  - 409 duplicate -> GET the id: ours and live -> "already_existed"; ours but cancelled ->
    re-confirmed with a PATCH (status confirmed + the requested fields); missing (Google
    keeps deleted ids reserved) -> look the event up by ``privateExtendedProperty``
    nexus_key, else insert once more with a fresh derived id.
  - An ambiguous failure (timeout, network error, 5xx) of the insert -> one GET by the
    deterministic id; found -> success, else the original error is raised.
- Patch and delete send ``If-Match: <etag>`` (the etag the user approved); Google answers a
  changed event with 412 -> PreconditionFailedError ("event_changed"). Delete of an already
  deleted event (410/404) counts as done.
- The primary calendar's real id (needed for the ``calendar_events`` key) is cached in
  ``integration.settings["primary_calendar_id"]`` (written through the client's session,
  which commits independently of the agent turn).
- Results are stored through ``CalendarService.upsert_event`` on ``session`` (the caller's
  transaction; never committed here). Deleted events are marked ``cancelled``. A recurring
  master is not stored: the next sync brings its instances.
- Phase 6 hooks: ``WriteResult`` carries what the hooks need (the event's start before the
  write and the affected row ids). After a successful write, and **after** the client's
  side session is closed, the caller runs ``apply_write_hooks(session, ..., result)`` on the
  session holding the row (it calls ``app.integrations.sync.apply_calendar_change_hooks``
  in a SAVEPOINT; a hook failure is logged and never undoes the reported write): patch and
  delete recompute the event's scheduled reminders (``on_target_changed``) and mark plans
  dirty from min(old local date, new local date); create marks plans dirty from the
  event's local date. The caller commits ``session`` (the approval flow does). Not run
  inside the writer: with a single shared test connection the side session's savepoint
  rollback would discard anything flushed while it is open.
- No retries beyond what ``GoogleApiClient`` does (one resend after a 401 refresh). Request
  and response bodies are never logged.
"""

import base64
import hashlib
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import Any, Literal
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.logging import get_logger
from app.integrations.errors import (
    ExternalConflictError,
    ExternalGoneError,
    ExternalNotFoundError,
    ExternalServiceError,
    ExternalTimeoutError,
    IntegrationError,
)
from app.integrations.google.calendar import CALENDAR_API, CalendarService
from app.integrations.google.http import GoogleApiClient
from app.models import CalendarEvent, DataSource, Integration

logger = get_logger(__name__)

PRIMARY_CALENDAR_KEY = "primary_calendar_id"
MAX_REMINDER_OVERRIDES = 5
MAX_REMINDER_MINUTES = 40320  # four weeks, Google's limit
MAX_TITLE_CHARS = 300
MAX_LOCATION_CHARS = 300
MAX_DESCRIPTION_CHARS = 4000
SEND_UPDATES = {"sendUpdates": "none"}

# RRULE body after "RRULE:": only the characters an RFC 5545 rule uses.
_RRULE_RE = re.compile(r"^FREQ=(DAILY|WEEKLY|MONTHLY|YEARLY)(;[A-Z]+=[A-Z0-9,+\-:]+){0,10}$")

WriteOutcome = Literal[
    "created", "already_existed", "reconfirmed", "updated", "deleted", "already_deleted"
]


def _b32hex(data: bytes) -> str:
    return base64.b32hexencode(data).decode("ascii").rstrip("=").lower()


def event_id_for(seed: str, *, attempt: int = 0) -> str:
    """Deterministic Google event id for ``seed``: 52 chars of [0-9a-v] (base32hex)."""
    material = f"nexus-event:{seed}" if attempt == 0 else f"nexus-event:{seed}:{attempt}"
    return _b32hex(hashlib.sha256(material.encode()).digest())


def nexus_key_for(seed: str) -> str:
    """Stable key stored in ``extendedProperties.private.nexus_key`` (32 hex chars)."""
    return "nx" + hashlib.sha256(f"nexus-key:{seed}".encode()).hexdigest()[:30]


@dataclass(frozen=True)
class EventTimes:
    """Either timed (``start``/``end`` aware) or all-day (``start_date``/``end_date`` with
    ``end_date`` exclusive, as Google stores it). ``timezone`` is an IANA name."""

    timezone: str
    start: datetime | None = None
    end: datetime | None = None
    start_date: date | None = None
    end_date: date | None = None

    def __post_init__(self) -> None:
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("unknown time zone") from None
        timed = self.start is not None and self.end is not None
        all_day = self.start_date is not None and self.end_date is not None
        if timed == all_day:
            raise ValueError("give either start/end or start_date/end_date")
        if timed:
            assert self.start is not None and self.end is not None
            if self.start.tzinfo is None or self.end.tzinfo is None:
                raise ValueError("start and end must be timezone-aware")
            if self.end <= self.start:
                raise ValueError("end must be after start")
        else:
            assert self.start_date is not None and self.end_date is not None
            if self.end_date <= self.start_date:
                raise ValueError("end_date (exclusive) must be after start_date")

    @property
    def all_day(self) -> bool:
        return self.start_date is not None

    def to_google(self) -> tuple[dict[str, str], dict[str, str]]:
        if self.start_date is not None and self.end_date is not None:
            return {"date": self.start_date.isoformat()}, {"date": self.end_date.isoformat()}
        assert self.start is not None and self.end is not None
        zone = ZoneInfo(self.timezone)
        return (
            {"dateTime": self.start.astimezone(zone).isoformat(), "timeZone": self.timezone},
            {"dateTime": self.end.astimezone(zone).isoformat(), "timeZone": self.timezone},
        )


def _spec_start(times: EventTimes) -> datetime:
    """Aware start of ``times`` (local midnight of the first day for all-day events)."""
    if times.start is not None:
        return times.start
    assert times.start_date is not None
    return datetime.combine(times.start_date, time(), ZoneInfo(times.timezone))


def _check_reminders(minutes: tuple[int, ...] | None) -> None:
    if minutes is None:
        return
    if len(minutes) > MAX_REMINDER_OVERRIDES:
        raise ValueError(f"at most {MAX_REMINDER_OVERRIDES} reminders")
    for value in minutes:
        if isinstance(value, bool) or not 0 <= value <= MAX_REMINDER_MINUTES:
            raise ValueError(f"reminder minutes must be 0..{MAX_REMINDER_MINUTES}")


def _reminders_json(minutes: tuple[int, ...]) -> dict[str, Any]:
    return {
        "useDefault": False,
        "overrides": [{"method": "popup", "minutes": m} for m in sorted(set(minutes))],
    }


@dataclass(frozen=True)
class EventSpec:
    """A new event. ``reminder_minutes`` None keeps the calendar's default reminders; an
    empty tuple means no reminders."""

    title: str
    times: EventTimes
    location: str | None = None
    description: str | None = None
    reminder_minutes: tuple[int, ...] | None = None

    def __post_init__(self) -> None:
        if not self.title.strip() or len(self.title) > MAX_TITLE_CHARS:
            raise ValueError("title must be 1..300 characters")
        if self.location is not None and len(self.location) > MAX_LOCATION_CHARS:
            raise ValueError("location too long")
        if self.description is not None and len(self.description) > MAX_DESCRIPTION_CHARS:
            raise ValueError("description too long")
        _check_reminders(self.reminder_minutes)

    def body(self, *, event_id: str | None, nexus_key: str) -> dict[str, Any]:
        start, end = self.times.to_google()
        body: dict[str, Any] = {
            "summary": self.title.strip(),
            "start": start,
            "end": end,
            "extendedProperties": {"private": {"nexus_key": nexus_key}},
        }
        if event_id is not None:
            body["id"] = event_id
        if self.location:
            body["location"] = self.location
        if self.description:
            body["description"] = self.description
        if self.reminder_minutes is not None:
            body["reminders"] = _reminders_json(self.reminder_minutes)
        return body


@dataclass(frozen=True)
class EventPatch:
    """Changed fields only (None = unchanged). An empty string clears location or
    description."""

    title: str | None = None
    times: EventTimes | None = None
    location: str | None = None
    description: str | None = None
    reminder_minutes: tuple[int, ...] | None = None

    def __post_init__(self) -> None:
        if self.title is not None and (not self.title.strip() or len(self.title) > 300):
            raise ValueError("title must be 1..300 characters")
        if self.location is not None and len(self.location) > MAX_LOCATION_CHARS:
            raise ValueError("location too long")
        if self.description is not None and len(self.description) > MAX_DESCRIPTION_CHARS:
            raise ValueError("description too long")
        _check_reminders(self.reminder_minutes)

    def body(self) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if self.title is not None:
            body["summary"] = self.title.strip()
        if self.times is not None:
            body["start"], body["end"] = self.times.to_google()
        if self.location is not None:
            body["location"] = self.location
        if self.description is not None:
            body["description"] = self.description
        if self.reminder_minutes is not None:
            body["reminders"] = _reminders_json(self.reminder_minutes)
        return body

    @property
    def empty(self) -> bool:
        return not self.body()


@dataclass(frozen=True)
class WriteResult:
    outcome: WriteOutcome
    calendar_id: str
    event_id: str
    row: CalendarEvent | None
    nexus_key: str | None = None
    html_link: str | None = None
    # For ``apply_write_hooks``: the event's start before the write (the requested start for
    # a create) and whether the write created the event.
    previous_start: datetime | None = None
    created: bool = False


async def apply_write_hooks(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    result: WriteResult,
    *,
    now: datetime,
) -> bool:
    """Phase 6 hooks after a successful write, on ``session`` (the one holding the row):
    patch/delete -> reminder recompute + plans dirty from min(old, new local date); create
    -> plans dirty from the event's local date. Flushes, never commits, never raises. Call
    it after the ``GoogleApiClient`` side session is closed."""
    from app.integrations.sync import apply_calendar_change_hooks

    row_ids = [result.row.id] if result.row is not None else []
    return await apply_calendar_change_hooks(
        session,
        settings,
        user_id,
        [] if result.created else row_ids,
        now=now,
        new_event_ids=row_ids if result.created else [],
        previous_starts=[result.previous_start] if result.previous_start is not None else [],
        previous_known=True,
    )


def google_event_ref(row: CalendarEvent) -> tuple[str, str]:
    """(calendar_id, Google event id) of a synced row; ValueError when it is not a Google
    event or its id cannot be recovered (hashed external ids)."""
    if row.source != DataSource.GOOGLE_CALENDAR or not row.calendar_id or not row.external_id:
        raise ValueError("not a Google Calendar event")
    prefix = row.calendar_id + "/"
    if not row.external_id.startswith(prefix) or len(row.external_id) <= len(prefix):
        raise ValueError("the Google event id is not stored")
    return row.calendar_id, row.external_id[len(prefix) :]


def _events_url(calendar_id: str, event_id: str | None = None) -> str:
    url = f"{CALENDAR_API}/calendars/{quote(calendar_id, safe='')}/events"
    if event_id is not None:
        url += "/" + quote(event_id, safe="")
    return url


def _link(event: dict[str, Any]) -> str | None:
    value = event.get("htmlLink")
    return value[:2000] if isinstance(value, str) and value else None


def _ambiguous(exc: IntegrationError) -> bool:
    """A timeout, network failure or 5xx: the write may or may not have happened."""
    if isinstance(exc, ExternalTimeoutError):
        return True
    status = exc.details.get("status") if isinstance(exc.details, dict) else None
    return not isinstance(status, int) or status >= 500


def _nexus_key_of(event: dict[str, Any]) -> str | None:
    props = event.get("extendedProperties")
    private = props.get("private") if isinstance(props, dict) else None
    value = private.get("nexus_key") if isinstance(private, dict) else None
    return value if isinstance(value, str) else None


class CalendarWriteService:
    """``session`` receives the ``calendar_events`` rows (never committed here); ``client``
    talks to Google on its own session (token refreshes and the primary-id cache commit
    there)."""

    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        user_id: uuid.UUID,
        client: GoogleApiClient,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.session = session
        self.settings = settings
        self.user_id = user_id
        self.client = client
        self.now = now
        self.calendar = CalendarService(session, settings, user_id, now=now)
        self._integration: Integration | None = None

    async def ensure_ready(self) -> Integration:
        """The integration, once the read service and the write capability are confirmed
        granted (InsufficientScopeError / IntegrationNotConnectedError otherwise)."""
        if self._integration is None:
            integration = await self.client.integration()
            await self.client.require_service("calendar")
            await self.client.require_capability("calendar_write")
            self._integration = integration
        return self._integration

    async def primary_calendar_id(self) -> str:
        integration = await self.ensure_ready()
        cached = (integration.settings or {}).get(PRIMARY_CALENDAR_KEY)
        if isinstance(cached, str) and cached:
            return cached
        data = await self.client.get_json(f"{CALENDAR_API}/calendars/primary")
        calendar_id = data.get("id")
        if not isinstance(calendar_id, str) or not calendar_id or len(calendar_id) > 255:
            raise ExternalServiceError("Google returned an invalid primary calendar.")
        integration.settings = {**(integration.settings or {}), PRIMARY_CALENDAR_KEY: calendar_id}
        await self.client.session.commit()
        return calendar_id

    async def get_event(self, calendar_id: str, event_id: str) -> dict[str, Any]:
        """Live GET of one event (ExternalNotFoundError when unknown)."""
        await self.ensure_ready()
        return await self.client.get_json(_events_url(calendar_id, event_id))

    # --- create -------------------------------------------------------------------------------

    async def create(self, spec: EventSpec, *, seed: str) -> WriteResult:
        """Insert ``spec`` on the primary calendar, idempotent for ``seed``."""
        return await self._insert(spec, seed=seed, recurrence=None)

    async def insert_recurring(self, spec: EventSpec, rrule: str, *, seed: str) -> WriteResult:
        """Insert a recurring event (``rrule`` like ``FREQ=WEEKLY;BYDAY=MO;UNTIL=...``,
        without the ``RRULE:`` prefix). Timed rules need ``spec.times.timezone`` (always
        set). The master is not stored locally; the next sync brings its instances."""
        rule = rrule.removeprefix("RRULE:")
        if not _RRULE_RE.match(rule):
            raise ValueError("invalid recurrence rule")
        return await self._insert(spec, seed=seed, recurrence=rule)

    async def _insert(self, spec: EventSpec, *, seed: str, recurrence: str | None) -> WriteResult:
        integration = await self.ensure_ready()
        calendar_id = await self.primary_calendar_id()
        key = nexus_key_for(seed)
        event_id = event_id_for(seed)

        def body_for(eid: str | None) -> dict[str, Any]:
            body = spec.body(event_id=eid, nexus_key=key)
            if recurrence is not None:
                body["recurrence"] = [f"RRULE:{recurrence}"]
            return body

        outcome: WriteOutcome = "created"
        event: dict[str, Any] | None = None
        try:
            event = await self.client.post_json(
                _events_url(calendar_id), body_for(event_id), SEND_UPDATES
            )
        except ExternalConflictError:
            event, outcome, event_id = await self._resolve_duplicate(
                calendar_id, event_id, key, seed, body_for
            )
        except (ExternalTimeoutError, ExternalServiceError) as exc:
            if not _ambiguous(exc):
                raise
            # Google may have created it. One GET by the deterministic id decides.
            logger.warning("calendar.write.insert_ambiguous", error_code=exc.code)
            found = await self._get_or_none(calendar_id, event_id)
            if found is None or _nexus_key_of(found) != key or found.get("status") == "cancelled":
                raise
            event = found
        logger.info("calendar.write.inserted", outcome=outcome, recurring=recurrence is not None)
        row = None
        if recurrence is None:
            row = await self.calendar.upsert_event(integration, calendar_id, event)
        return WriteResult(
            outcome=outcome,
            calendar_id=calendar_id,
            event_id=str(event.get("id") or event_id),
            row=row,
            nexus_key=key,
            html_link=_link(event),
            previous_start=_spec_start(spec.times),
            created=True,
        )

    async def _resolve_duplicate(
        self,
        calendar_id: str,
        event_id: str,
        key: str,
        seed: str,
        body_for: Callable[[str | None], dict[str, Any]],
    ) -> tuple[dict[str, Any], WriteOutcome, str]:
        existing = await self._get_or_none(calendar_id, event_id)
        if existing is not None and _nexus_key_of(existing) == key:
            if existing.get("status") != "cancelled":
                return existing, "already_existed", event_id
            # Deleted after an earlier run: bring it back with the requested fields.
            body = {k: v for k, v in body_for(None).items() if k != "id"}
            body["status"] = "confirmed"
            headers = (
                {"If-Match": existing["etag"]} if isinstance(existing.get("etag"), str) else None
            )
            event = await self.client.patch_json(
                _events_url(calendar_id, event_id), body, SEND_UPDATES, headers=headers
            )
            return event, "reconfirmed", event_id
        # The id is reserved but not readable (or, astronomically unlikely, not ours): find
        # our event by its key, else insert once more under a fresh derived id.
        found = await self._find_by_key(calendar_id, key)
        if found is not None:
            return found, "already_existed", str(found.get("id"))
        fresh_id = event_id_for(seed, attempt=1)
        event = await self.client.post_json(
            _events_url(calendar_id), body_for(fresh_id), SEND_UPDATES
        )
        return event, "created", fresh_id

    async def _get_or_none(self, calendar_id: str, event_id: str) -> dict[str, Any] | None:
        try:
            return await self.client.get_json(_events_url(calendar_id, event_id))
        except (ExternalNotFoundError, ExternalGoneError):
            return None
        except IntegrationError as exc:
            if exc.code == "sync_token_expired":  # a GET's 410: the event is gone
                return None
            raise

    async def _find_by_key(self, calendar_id: str, key: str) -> dict[str, Any] | None:
        page = await self.client.get_json(
            _events_url(calendar_id),
            {
                "privateExtendedProperty": f"nexus_key={key}",
                "maxResults": 5,
                "showDeleted": "false",
            },
        )
        for item in page.get("items") or []:
            if isinstance(item, dict) and item.get("id") and item.get("status") != "cancelled":
                if _nexus_key_of(item) == key:
                    return item
        return None

    # --- patch / delete -----------------------------------------------------------------------

    async def patch(
        self, row: CalendarEvent, patch: EventPatch, *, etag: str | None
    ) -> WriteResult:
        """PATCH the event behind ``row`` with ``If-Match: etag`` (when known)."""
        if patch.empty:
            raise ValueError("nothing to change")
        integration = await self.ensure_ready()
        calendar_id, event_id = google_event_ref(row)
        headers = {"If-Match": etag} if etag else None
        previous_start = row.starts_at
        event = await self.client.patch_json(
            _events_url(calendar_id, event_id), patch.body(), SEND_UPDATES, headers=headers
        )
        stored = await self.calendar.upsert_event(integration, calendar_id, event)
        logger.info("calendar.write.patched")
        return WriteResult(
            outcome="updated",
            calendar_id=calendar_id,
            event_id=event_id,
            row=stored or row,
            nexus_key=_nexus_key_of(event),
            html_link=_link(event),
            previous_start=previous_start,
        )

    async def delete(self, row: CalendarEvent, *, etag: str | None) -> WriteResult:
        """DELETE the event behind ``row`` with ``If-Match: etag``; the row is marked
        cancelled. An event that is already gone counts as deleted."""
        await self.ensure_ready()
        calendar_id, event_id = google_event_ref(row)
        headers = {"If-Match": etag} if etag else None
        outcome: WriteOutcome = "deleted"
        try:
            await self.client.delete(
                _events_url(calendar_id, event_id), SEND_UPDATES, headers=headers
            )
        except (ExternalGoneError, ExternalNotFoundError):
            outcome = "already_deleted"
        row.status = "cancelled"
        row.etag = None
        logger.info("calendar.write.deleted", outcome=outcome)
        return WriteResult(
            outcome=outcome,
            calendar_id=calendar_id,
            event_id=event_id,
            row=row,
            nexus_key=row.nexus_key,
            previous_start=row.starts_at,
        )

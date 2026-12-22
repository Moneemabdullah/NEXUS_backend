"""Google Calendar write tools: ``create_calendar_event``, ``update_calendar_event`` (both
WRITE + requires_approval) and ``delete_calendar_event`` (SENSITIVE: approval even when the
user is autonomous).

Nothing here runs without the user's approval button (or the authenticated approvals API).
Each tool has an ``approval_preview`` hook that the orchestrator runs *before* creating the
approval; it is computed by the server, never written by the model:

- local times with weekday and time zone, before -> after for updates;
- conflicts with other commitments (``app.scheduling.conflicts`` when present, else an
  overlap check against stored calendar events plus Google's freeBusy beyond the synced
  window);
- the target calendar (always the primary one), reminders and, for update/delete, the etag
  that the change will be sent with (If-Match), so a change made at Google after approval
  fails with "event changed" instead of silently overwriting it.

The preview raises ToolError when the action is bound to fail (Google not connected, the
calendar-write permission not granted, unknown event, an event the user does not organize),
so no doomed approval is ever created.

The schemas have no attendee, conference or recurrence fields: NEXUS never invites anyone,
never creates meeting links and never sends Google notifications (``sendUpdates=none``).

Previews show the description that will be written (``description`` /
``new_description``, cut to PREVIEW_DESCRIPTION_CHARS) and the event's real calendar
("primary" or its calendar id). An approved preview without an etag is refused at execution
("event_changed"): patch/delete never go out without If-Match after approval.

After a successful write the Phase 6 hooks run on the turn's session (``apply_write_hooks``,
after the Google client's side session is closed): reminders of an updated/deleted event are
recomputed and daily plans are marked dirty. The approval flow commits.

Results and previews may quote event titles from Google (untrusted): ``persist_output=False``
keeps only ids, statuses and times in stored history.
"""

import datetime as dt
import importlib
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select

from app.agent.tools.base import PermissionLevel, ToolContext, ToolError, ToolSpec
from app.core.logging import get_logger
from app.integrations.errors import IntegrationError
from app.integrations.google.calendar import CalendarService
from app.integrations.google.calendar_write import (
    MAX_REMINDER_MINUTES,
    MAX_REMINDER_OVERRIDES,
    PRIMARY_CALENDAR_KEY,
    CalendarWriteService,
    EventPatch,
    EventSpec,
    EventTimes,
    WriteResult,
    apply_write_hooks,
    google_event_ref,
)
from app.integrations.google.http import GoogleApiClient
from app.integrations.side_session import side_session
from app.models import (
    ApprovalRequest,
    CalendarEvent,
    DataSource,
    Integration,
    IntegrationProvider,
    ScheduleItem,
)
from app.utils.time import ensure_aware

logger = get_logger(__name__)

# One token refresh + primary-id lookup + the write + a confirming GET, each bounded by
# google_api_timeout_seconds (15 s by default), plus database work.
WRITE_TIMEOUT_SECONDS = 75.0
MAX_EVENT_DAYS = 31
MAX_CONFLICTS_SHOWN = 5
LABEL_CHARS = 60
# Description text shown in approval previews (what will be written to Google).
PREVIEW_DESCRIPTION_CHARS = 300
CALENDAR_LABEL_CHARS = 120

SCOPE_MESSAGE = (
    "insufficient_scope: NEXUS is not allowed to change your Google Calendar yet. Reconnect "
    "Google with calendar changes enabled (POST /api/v1/integrations/google/authorize with "
    'capabilities ["calendar_write"]) and allow it on Google\'s consent screen '
    "(code: insufficient_scope)."
)
_MESSAGES: dict[str, str] = {
    "insufficient_scope": SCOPE_MESSAGE,
    "integration_not_connected": "Google is not connected. Connect it in the NEXUS admin panel "
    "(code: integration_not_connected).",
    "reauthorization_required": "Google access has expired or was revoked. Reconnect Google "
    "(code: reauthorization_required).",
    "integration_not_configured": "The Google integration is not configured on the server "
    "(code: integration_not_configured).",
    "event_changed": "The event was changed in Google Calendar after you approved this, so "
    "nothing was changed. Ask again to see the current version (code: event_changed).",
    "google_access_denied": "Google denied the change for this account (code: "
    "google_access_denied).",
    "external_rate_limited": "Google Calendar is rate-limiting requests; try again shortly "
    "(code: external_rate_limited).",
    "external_timeout": "Google Calendar did not answer in time, and the change could not be "
    "confirmed. Check the calendar before asking again (code: external_timeout).",
    "external_service_error": "Google Calendar is temporarily unavailable; the change was not "
    "confirmed (code: external_service_error).",
    "external_not_found": "Google Calendar could not find that event (code: external_not_found).",
}


def _tool_error(exc: IntegrationError) -> ToolError:
    code = str(exc.code)
    return ToolError(_MESSAGES.get(code, f"The Google Calendar change failed (code: {code})."))


# --- shared helpers ---------------------------------------------------------------------------


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ToolError(f"Unknown time zone {name[:64]!r}; use an IANA name.") from None


def _tz_name(ctx: ToolContext, explicit: str | None) -> str:
    name = explicit or ctx.timezone or ctx.settings.default_timezone
    _zone(name)
    return name


def _fmt_day(day: dt.date) -> str:
    return day.strftime("%a %d %b %Y")


def describe_times(times: EventTimes) -> dict[str, Any]:
    """Local, human-readable times: weekday, date, clock times and the time zone."""
    if times.start_date is not None and times.end_date is not None:
        last = times.end_date - dt.timedelta(days=1)
        when = (
            f"{_fmt_day(times.start_date)} (all day)"
            if last == times.start_date
            else f"{_fmt_day(times.start_date)} - {_fmt_day(last)} (all day)"
        )
        return {
            "when": when,
            "all_day": True,
            "start_date": times.start_date.isoformat(),
            "end_date": last.isoformat(),
            "timezone": times.timezone,
        }
    assert times.start is not None and times.end is not None
    zone = ZoneInfo(times.timezone)
    start, end = times.start.astimezone(zone), times.end.astimezone(zone)
    if start.date() == end.date():
        when = f"{_fmt_day(start.date())} {start:%H:%M}-{end:%H:%M} ({times.timezone})"
    else:
        when = (
            f"{_fmt_day(start.date())} {start:%H:%M} - {_fmt_day(end.date())} {end:%H:%M} "
            f"({times.timezone})"
        )
    return {
        "when": when,
        "all_day": False,
        "start_local": start.isoformat(),
        "end_local": end.isoformat(),
        "timezone": times.timezone,
        "duration_minutes": int((end - start).total_seconds() // 60),
    }


def _row_times(row: CalendarEvent, fallback_tz: str) -> EventTimes:
    tz = row.timezone if row.timezone and _valid_zone(row.timezone) else fallback_tz
    zone = ZoneInfo(tz)
    starts, ends = ensure_aware(row.starts_at), ensure_aware(row.ends_at)
    if row.is_all_day:
        start_day = starts.astimezone(zone).date()
        end_day = max(ends.astimezone(zone).date(), start_day + dt.timedelta(days=1))
        return EventTimes(timezone=tz, start_date=start_day, end_date=end_day)
    if ends <= starts:
        ends = starts + dt.timedelta(minutes=1)
    return EventTimes(timezone=tz, start=starts, end=ends)


def _valid_zone(name: str) -> bool:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


def _bounds(times: EventTimes) -> tuple[dt.datetime, dt.datetime]:
    if times.start is not None and times.end is not None:
        return times.start, times.end
    assert times.start_date is not None and times.end_date is not None
    zone = ZoneInfo(times.timezone)
    return (
        dt.datetime.combine(times.start_date, dt.time(), zone),
        dt.datetime.combine(times.end_date, dt.time(), zone),
    )


@asynccontextmanager
async def _writer(ctx: ToolContext) -> AsyncIterator[CalendarWriteService]:
    # Token refreshes and the primary-calendar cache commit: never on the turn's session.
    async with (
        side_session(ctx.session) as side,
        GoogleApiClient(side, ctx.settings, ctx.user_id, now=ctx.now) as client,
    ):
        yield CalendarWriteService(ctx.session, ctx.settings, ctx.user_id, client, now=ctx.now)


async def _require_write_access(ctx: ToolContext) -> None:
    """ToolError unless Google is connected with calendar read + calendar_write granted.
    Reads stored scopes only (no network)."""
    try:
        async with _writer(ctx) as writer:
            await writer.ensure_ready()
    except IntegrationError as exc:
        raise _tool_error(exc) from None


async def _owned_row(ctx: ToolContext, event_id: uuid.UUID) -> CalendarEvent:
    row = await ctx.session.scalar(
        select(CalendarEvent).where(
            CalendarEvent.id == event_id, CalendarEvent.user_id == ctx.user_id
        )
    )
    if row is None:
        raise ToolError("Calendar event not found.")
    if row.source != DataSource.GOOGLE_CALENDAR:
        raise ToolError(
            "That event is stored only in NEXUS, not in Google Calendar; it cannot be changed "
            "with this tool."
        )
    if row.status == "cancelled":
        raise ToolError("That event was already deleted from Google Calendar.")
    if row.organizer_self is not True:
        raise ToolError(
            "That event is organized by someone else (or its organizer is not known yet), so "
            "NEXUS will not change it. Ask the organizer, or change it in Google Calendar."
        )
    try:
        google_event_ref(row)
    except ValueError:
        raise ToolError(
            "That event cannot be changed from NEXUS (its Google id is unknown)."
        ) from None
    return row


async def _approved_etag(ctx: ToolContext) -> tuple[bool, str | None]:
    """(found, etag) from the preview the user approved. ToolError ("event_changed") when
    the approved preview holds no usable etag: the change would go out without If-Match,
    so a version the user never saw could be overwritten."""
    if ctx.approval_id is None:
        return False, None
    approval = await ctx.session.scalar(
        select(ApprovalRequest).where(
            ApprovalRequest.id == ctx.approval_id, ApprovalRequest.user_id == ctx.user_id
        )
    )
    preview = approval.preview if approval is not None else None
    if not isinstance(preview, dict) or "etag" not in preview:
        return False, None
    etag = preview.get("etag")
    if not isinstance(etag, str) or not etag:
        raise ToolError(
            "The approved request does not say which version of the event it was approved "
            "for, so nothing was changed. Ask again to see the current version "
            "(code: event_changed)."
        )
    return True, etag


async def _current_etag(
    ctx: ToolContext, writer: CalendarWriteService, row: CalendarEvent
) -> str | None:
    """The etag a change is sent with: stored, else read live (rows synced before Phase 6
    have none)."""
    if row.etag:
        return row.etag
    calendar_id, event_id = google_event_ref(row)
    event = await writer.get_event(calendar_id, event_id)
    etag = event.get("etag")
    return etag if isinstance(etag, str) and etag else None


# --- conflicts ---------------------------------------------------------------------------------

ConflictChecker = Callable[..., Awaitable[list[Any]]]


def _scheduling_checker() -> ConflictChecker | None:
    try:
        module = importlib.import_module("app.scheduling.conflicts")
    except ImportError:
        return None
    checker = getattr(module, "check_conflicts", None)
    return checker if callable(checker) else None


def _preview_text(value: str | None) -> str | None:
    """Description text for a preview: whitespace collapsed, cut to
    PREVIEW_DESCRIPTION_CHARS with an ellipsis. "" stays "" (a cleared field)."""
    if value is None:
        return None
    text = " ".join(value.split())
    if len(text) <= PREVIEW_DESCRIPTION_CHARS:
        return text
    return text[: PREVIEW_DESCRIPTION_CHARS - 1] + "…"


async def _calendar_label(ctx: ToolContext, row: CalendarEvent) -> str | None:
    """ "primary" for the user's primary calendar, else the event's real calendar id."""
    calendar_id = row.calendar_id
    if not calendar_id:
        return None
    if calendar_id == "primary":
        return "primary"
    settings = await ctx.session.scalar(
        select(Integration.settings).where(
            Integration.user_id == ctx.user_id,
            Integration.provider == IntegrationProvider.GOOGLE,
        )
    )
    primary = (settings or {}).get(PRIMARY_CALENDAR_KEY) if isinstance(settings, dict) else None
    if isinstance(primary, str) and primary == calendar_id:
        return "primary"
    if len(calendar_id) <= CALENDAR_LABEL_CHARS:
        return calendar_id
    return calendar_id[: CALENDAR_LABEL_CHARS - 1] + "…"


async def _run_hooks(ctx: ToolContext, result: WriteResult) -> None:
    """Phase 6 hooks on the turn's session (which holds the row and is committed by the
    approval flow), after the writer's side session is closed. Never raises."""
    await apply_write_hooks(ctx.session, ctx.settings, ctx.user_id, result, now=ctx.now())


def _label(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = " ".join(value.split())
    return text if len(text) <= LABEL_CHARS else text[: LABEL_CHARS - 1] + "…"


def _conflict_entry(
    start: dt.datetime, end: dt.datetime, kind: str, label: object, tz: str
) -> dict[str, Any]:
    zone = ZoneInfo(tz)
    local_start, local_end = (
        ensure_aware(start).astimezone(zone),
        ensure_aware(end).astimezone(zone),
    )
    return {
        "kind": kind,
        "title": _label(label),
        "when": f"{_fmt_day(local_start.date())} {local_start:%H:%M}-{local_end:%H:%M}",
    }


async def find_conflicts(
    ctx: ToolContext, times: EventTimes, *, exclude_event_id: uuid.UUID | None = None
) -> dict[str, Any]:
    """{"conflicts": [...], "conflict_count": n, "conflicts_checked": bool}. Never raises:
    a failed check is reported as unchecked. All-day events are not checked."""
    if times.all_day:
        return {"conflicts": [], "conflict_count": 0, "conflicts_checked": False}
    start, end = _bounds(times)
    entries: list[dict[str, Any]] = []
    try:
        checker = _scheduling_checker()
        if checker is not None:
            exclude: frozenset[tuple[str, uuid.UUID]] = (
                frozenset({("calendar_event", exclude_event_id)})
                if exclude_event_id is not None
                else frozenset()
            )
            async with ctx.session.begin_nested():
                intervals = await checker(
                    ctx.session,
                    ctx.settings,
                    ctx.user_id,
                    start,
                    end,
                    exclude=exclude,
                    now=ctx.now,
                )
            for interval in intervals:
                entries.append(
                    _conflict_entry(
                        interval.start,
                        interval.end,
                        "busy"
                        if getattr(interval, "ref_type", None) == "free_busy"
                        else str(getattr(interval, "kind", "busy")),
                        getattr(interval, "label", None),
                        times.timezone,
                    )
                )
        else:
            entries = await _fallback_conflicts(ctx, times, start, end, exclude_event_id)
    except Exception as exc:  # a conflict check must never block the preview
        logger.warning("calendar_write.conflict_check_failed", error_type=type(exc).__name__)
        return {"conflicts": [], "conflict_count": 0, "conflicts_checked": False}
    return {
        "conflicts": entries[:MAX_CONFLICTS_SHOWN],
        "conflict_count": len(entries),
        "conflicts_checked": True,
    }


async def _fallback_conflicts(
    ctx: ToolContext,
    times: EventTimes,
    start: dt.datetime,
    end: dt.datetime,
    exclude_event_id: uuid.UUID | None,
) -> list[dict[str, Any]]:
    """Overlaps with stored timed events; beyond the synced window, Google's freeBusy."""
    service = CalendarService(ctx.session, ctx.settings, ctx.user_id, now=ctx.now)
    entries: list[dict[str, Any]] = []
    for item in await service.events_between(start, end, limit=50):
        if item.id == exclude_event_id or item.is_all_day:
            continue
        # Touching intervals are not conflicts.
        if item.starts_at < end and item.ends_at > start:
            entries.append(
                _conflict_entry(
                    item.starts_at, item.ends_at, "calendar_event", item.title, times.timezone
                )
            )
    horizon = ctx.now() + dt.timedelta(days=ctx.settings.calendar_sync_future_days)
    if end > horizon:
        async with (
            side_session(ctx.session) as side,
            GoogleApiClient(side, ctx.settings, ctx.user_id, now=ctx.now) as client,
        ):
            busy = await CalendarService(side, ctx.settings, ctx.user_id, now=ctx.now).free_busy(
                client, max(start, horizon), end
            )
        for busy_start, busy_end in busy:
            entries.append(_conflict_entry(busy_start, busy_end, "busy", None, times.timezone))
    return entries


# --- argument models ---------------------------------------------------------------------------


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _check_zone(value: str | None) -> str | None:
    if value is not None and not _valid_zone(value):
        raise ValueError("unknown time zone; use an IANA name such as Asia/Dhaka")
    return value


ReminderList = list[int]
_REMINDERS_DESCRIPTION = (
    f"Popup reminders, minutes before the start (at most {MAX_REMINDER_OVERRIDES}, each "
    f"0..{MAX_REMINDER_MINUTES}). Omit to keep the calendar's default reminders; [] for none."
)


def _check_reminders(value: list[int] | None) -> list[int] | None:
    if value is None:
        return None
    if len(value) > MAX_REMINDER_OVERRIDES:
        raise ValueError(f"at most {MAX_REMINDER_OVERRIDES} reminders")
    if any(not 0 <= m <= MAX_REMINDER_MINUTES for m in value):
        raise ValueError(f"reminder minutes must be between 0 and {MAX_REMINDER_MINUTES}")
    return sorted(set(value))


class CreateCalendarEventArgs(_Args):
    title: str = Field(min_length=1, max_length=200, description="Event title the user gave.")
    date: dt.date = Field(description="Local start date, YYYY-MM-DD (already resolved).")
    start_time: dt.time | None = Field(
        default=None, description="Local start time HH:MM. Required unless all_day."
    )
    end_time: dt.time | None = Field(
        default=None, description="Local end time HH:MM on the same date (or duration_minutes)."
    )
    duration_minutes: int | None = Field(
        default=None, ge=5, le=1440, description="Length; use instead of end_time."
    )
    all_day: bool = Field(default=False, description="An all-day event (no times).")
    end_date: dt.date | None = Field(
        default=None, description="All-day only: last day (inclusive) of a multi-day event."
    )
    timezone: str | None = Field(
        default=None, max_length=64, description="IANA zone; defaults to the user's zone."
    )
    location: str | None = Field(default=None, max_length=300)
    description: str | None = Field(default=None, max_length=2000)
    reminder_minutes: ReminderList | None = Field(default=None, description=_REMINDERS_DESCRIPTION)
    schedule_item_id: uuid.UUID | None = Field(
        default=None, description="NEXUS schedule item this event belongs to, if any."
    )

    _zone = field_validator("timezone")(_check_zone)
    _reminders = field_validator("reminder_minutes")(_check_reminders)

    @model_validator(mode="after")
    def _shape(self) -> "CreateCalendarEventArgs":
        if not self.title.strip():
            raise ValueError("title must not be blank")
        if self.all_day:
            if self.start_time or self.end_time or self.duration_minutes:
                raise ValueError("an all-day event has no start_time, end_time or duration")
            if self.end_date is not None and not (
                self.date <= self.end_date <= self.date + dt.timedelta(days=MAX_EVENT_DAYS)
            ):
                raise ValueError(f"end_date must be within {MAX_EVENT_DAYS} days after date")
            return self
        if self.end_date is not None:
            raise ValueError("end_date is only for all-day events")
        if self.start_time is None:
            raise ValueError("start_time is required (or set all_day)")
        if (self.end_time is None) == (self.duration_minutes is None):
            raise ValueError("give exactly one of end_time or duration_minutes")
        if self.end_time is not None and self.end_time <= self.start_time:
            raise ValueError(
                "end_time must be after start_time (use duration_minutes past midnight)"
            )
        return self


class UpdateCalendarEventArgs(_Args):
    event_id: uuid.UUID = Field(description="The calendar event's NEXUS id (from calendar tools).")
    title: str | None = Field(default=None, min_length=1, max_length=200)
    date: dt.date | None = Field(default=None, description="New local date, YYYY-MM-DD.")
    start_time: dt.time | None = Field(default=None, description="New local start time HH:MM.")
    end_time: dt.time | None = Field(default=None, description="New local end time HH:MM.")
    duration_minutes: int | None = Field(default=None, ge=5, le=1440)
    location: str | None = Field(default=None, max_length=300, description='"" clears it.')
    description: str | None = Field(default=None, max_length=2000, description='"" clears it.')
    reminder_minutes: ReminderList | None = Field(default=None, description=_REMINDERS_DESCRIPTION)

    _reminders = field_validator("reminder_minutes")(_check_reminders)

    @model_validator(mode="after")
    def _shape(self) -> "UpdateCalendarEventArgs":
        fields = (
            self.title,
            self.date,
            self.start_time,
            self.end_time,
            self.duration_minutes,
            self.location,
            self.description,
            self.reminder_minutes,
        )
        if all(value is None for value in fields):
            raise ValueError("nothing to change")
        if self.title is not None and not self.title.strip():
            raise ValueError("title must not be blank")
        if self.end_time is not None and self.duration_minutes is not None:
            raise ValueError("give end_time or duration_minutes, not both")
        return self


class DeleteCalendarEventArgs(_Args):
    event_id: uuid.UUID = Field(description="The calendar event's NEXUS id (from calendar tools).")


# --- create ------------------------------------------------------------------------------------


def _create_times(ctx: ToolContext, args: CreateCalendarEventArgs) -> EventTimes:
    tz = _tz_name(ctx, args.timezone)
    try:
        if args.all_day:
            last = args.end_date or args.date
            return EventTimes(
                timezone=tz, start_date=args.date, end_date=last + dt.timedelta(days=1)
            )
        assert args.start_time is not None
        zone = ZoneInfo(tz)
        start = dt.datetime.combine(args.date, args.start_time, zone)
        if args.end_time is not None:
            end = dt.datetime.combine(args.date, args.end_time, zone)
        else:
            assert args.duration_minutes is not None
            end = start + dt.timedelta(minutes=args.duration_minutes)
        return EventTimes(timezone=tz, start=start, end=end)
    except ValueError as exc:
        raise ToolError(f"Invalid event time: {exc}.") from None


async def _schedule_item(ctx: ToolContext, item_id: uuid.UUID | None) -> ScheduleItem | None:
    if item_id is None:
        return None
    item = await ctx.session.scalar(
        select(ScheduleItem).where(ScheduleItem.id == item_id, ScheduleItem.user_id == ctx.user_id)
    )
    if item is None:
        raise ToolError("Schedule item not found.")
    return item


def _spec(args: CreateCalendarEventArgs, times: EventTimes) -> EventSpec:
    return EventSpec(
        title=args.title.strip(),
        times=times,
        location=args.location or None,
        description=args.description or None,
        reminder_minutes=tuple(args.reminder_minutes)
        if args.reminder_minutes is not None
        else None,
    )


def _reminders_text(minutes: list[int] | None) -> str:
    if minutes is None:
        return "calendar default"
    if not minutes:
        return "none"
    return ", ".join(f"{m} min before" for m in minutes)


async def preview_create(ctx: ToolContext, args: CreateCalendarEventArgs) -> dict[str, Any]:
    times = _create_times(ctx, args)
    await _schedule_item(ctx, args.schedule_item_id)
    await _require_write_access(ctx)
    return {
        "action": "create_calendar_event",
        "calendar": "primary",
        "title": args.title.strip(),
        **describe_times(times),
        "location": args.location or None,
        "description": _preview_text(args.description) or None,
        "reminders": _reminders_text(args.reminder_minutes),
        "notifications": "no invitations or emails are sent",
        **await find_conflicts(ctx, times),
    }


async def create_calendar_event(ctx: ToolContext, args: CreateCalendarEventArgs) -> dict[str, Any]:
    times = _create_times(ctx, args)
    item = await _schedule_item(ctx, args.schedule_item_id)
    # The approval id makes a retried execution find the same Google event (409 -> GET).
    seed = f"approval:{ctx.approval_id}" if ctx.approval_id else f"call:{uuid.uuid4()}"
    try:
        async with _writer(ctx) as writer:
            result = await writer.create(_spec(args, times), seed=seed)
    except IntegrationError as exc:
        raise _tool_error(exc) from None
    await _run_hooks(ctx, result)
    if item is not None and result.row is not None:
        await ctx.session.flush()
        item.calendar_event_id = result.row.id
    return {
        "status": result.outcome,
        "event_id": str(result.row.id) if result.row is not None else None,
        "calendar": "primary",
        "title": args.title.strip(),
        **describe_times(times),
        "html_link": result.html_link,
        "schedule_item_id": str(item.id) if item is not None else None,
    }


# --- update ------------------------------------------------------------------------------------


def _update_plan(
    ctx: ToolContext, row: CalendarEvent, args: UpdateCalendarEventArgs
) -> tuple[EventTimes, EventPatch]:
    """(times before, patch). ToolError for impossible combinations."""
    before = _row_times(row, ctx.timezone or ctx.settings.default_timezone)
    times: EventTimes | None = None
    moving = any(
        v is not None for v in (args.date, args.start_time, args.end_time, args.duration_minutes)
    )
    try:
        if moving and before.all_day:
            if args.start_time or args.end_time or args.duration_minutes:
                raise ToolError(
                    "That is an all-day event; only its date can be changed with this tool."
                )
            assert args.date is not None and before.start_date and before.end_date
            length = before.end_date - before.start_date
            times = EventTimes(
                timezone=before.timezone, start_date=args.date, end_date=args.date + length
            )
        elif moving:
            assert before.start is not None and before.end is not None
            zone = ZoneInfo(before.timezone)
            local_start = before.start.astimezone(zone)
            day = args.date or local_start.date()
            start_time = args.start_time or local_start.time().replace(tzinfo=None)
            start = dt.datetime.combine(day, start_time, zone)
            if args.end_time is not None:
                end = dt.datetime.combine(day, args.end_time, zone)
            else:
                minutes = args.duration_minutes or int(
                    (before.end - before.start).total_seconds() // 60
                )
                end = start + dt.timedelta(minutes=max(minutes, 1))
            if end <= start:
                raise ToolError("The new end time must be after the start time.")
            times = EventTimes(timezone=before.timezone, start=start, end=end)
        patch = EventPatch(
            title=args.title.strip() if args.title is not None else None,
            times=times,
            location=args.location,
            description=args.description,
            reminder_minutes=tuple(args.reminder_minutes)
            if args.reminder_minutes is not None
            else None,
        )
    except ValueError as exc:
        raise ToolError(f"Invalid change: {exc}.") from None
    return before, patch


def _changes(row: CalendarEvent, before: EventTimes, patch: EventPatch) -> list[str]:
    changes: list[str] = []
    if patch.title is not None and patch.title != row.title:
        changes.append("title")
    if patch.times is not None and patch.times != before:
        changes.append("time")
    if patch.location is not None and (patch.location or None) != row.location:
        changes.append("location")
    if patch.description is not None:
        changes.append("description")
    if patch.reminder_minutes is not None:
        changes.append("reminders")
    return changes


async def preview_update(ctx: ToolContext, args: UpdateCalendarEventArgs) -> dict[str, Any]:
    row = await _owned_row(ctx, args.event_id)
    before, patch = _update_plan(ctx, row, args)
    try:
        async with _writer(ctx) as writer:
            await writer.ensure_ready()
            etag = await _current_etag(ctx, writer, row)
    except IntegrationError as exc:
        raise _tool_error(exc) from None
    after_times = patch.times or before
    preview: dict[str, Any] = {
        "action": "update_calendar_event",
        "calendar": await _calendar_label(ctx, row),
        "event_id": str(row.id),
        "title": _label(row.title),
        "before": describe_times(before),
        "after": describe_times(after_times),
        "changes": _changes(row, before, patch),
        "etag": etag,
        "notifications": "no invitations or emails are sent",
    }
    if patch.title is not None:
        preview["new_title"] = patch.title
    if patch.location is not None:
        preview["new_location"] = patch.location or None
    if patch.description is not None:
        preview["new_description"] = _preview_text(patch.description) or "(cleared)"
    if patch.reminder_minutes is not None:
        preview["reminders"] = _reminders_text(list(patch.reminder_minutes))
    if patch.times is not None:
        preview.update(await find_conflicts(ctx, after_times, exclude_event_id=row.id))
    return preview


async def update_calendar_event(ctx: ToolContext, args: UpdateCalendarEventArgs) -> dict[str, Any]:
    row = await _owned_row(ctx, args.event_id)
    _, patch = _update_plan(ctx, row, args)
    found, etag = await _approved_etag(ctx)
    try:
        async with _writer(ctx) as writer:
            if not found:
                etag = await _current_etag(ctx, writer, row)
            result = await writer.patch(row, patch, etag=etag)
    except IntegrationError as exc:
        raise _tool_error(exc) from None
    await _run_hooks(ctx, result)
    stored = result.row or row
    return {
        "status": result.outcome,
        "event_id": str(stored.id),
        **describe_times(_row_times(stored, ctx.timezone or ctx.settings.default_timezone)),
        "html_link": result.html_link,
    }


# --- delete ------------------------------------------------------------------------------------


async def preview_delete(ctx: ToolContext, args: DeleteCalendarEventArgs) -> dict[str, Any]:
    row = await _owned_row(ctx, args.event_id)
    try:
        async with _writer(ctx) as writer:
            await writer.ensure_ready()
            etag = await _current_etag(ctx, writer, row)
    except IntegrationError as exc:
        raise _tool_error(exc) from None
    return {
        "action": "delete_calendar_event",
        "calendar": await _calendar_label(ctx, row),
        "event_id": str(row.id),
        "title": _label(row.title),
        **describe_times(_row_times(row, ctx.timezone or ctx.settings.default_timezone)),
        "etag": etag,
        "notifications": "no cancellation emails are sent",
    }


async def delete_calendar_event(ctx: ToolContext, args: DeleteCalendarEventArgs) -> dict[str, Any]:
    row = await _owned_row(ctx, args.event_id)
    found, etag = await _approved_etag(ctx)
    try:
        async with _writer(ctx) as writer:
            if not found:
                etag = await _current_etag(ctx, writer, row)
            result = await writer.delete(row, etag=etag)
    except IntegrationError as exc:
        raise _tool_error(exc) from None
    await _run_hooks(ctx, result)
    return {
        "status": result.outcome,
        "event_id": str(row.id),
        **describe_times(_row_times(row, ctx.timezone or ctx.settings.default_timezone)),
    }


# --- registration ------------------------------------------------------------------------------

_SUMMARY_KEYS = (
    "event_id",
    "schedule_item_id",
    "all_day",
    "start_local",
    "end_local",
    "start_date",
    "end_date",
    "timezone",
)


def write_output_summary(result: dict[str, Any]) -> dict[str, Any]:
    """Stored instead of the result: outcome, ids and times only (never titles). The
    stub's own ``status`` is the execution status, so the write outcome is ``outcome``."""
    summary = {key: result[key] for key in _SUMMARY_KEYS if result.get(key) is not None}
    if isinstance(result.get("status"), str):
        summary["outcome"] = result["status"]
    return summary


TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="create_calendar_event",
        description=(
            "Propose adding an event to the user's primary Google Calendar. Nothing happens "
            "until the user approves it with the buttons; say so and do not claim it was "
            "added. Give the local date and start time plus end_time or duration_minutes "
            "(never guess a duration), or all_day. Call check_conflicts first when available. "
            "No attendees, invitations, meeting links or recurrence."
        ),
        args_model=CreateCalendarEventArgs,
        handler=create_calendar_event,
        permission=PermissionLevel.WRITE,
        access="write",
        requires_approval=True,
        timeout_seconds=WRITE_TIMEOUT_SECONDS,
        action_label="Add Google Calendar event",
        persist_output=False,
        output_summary=write_output_summary,
        approval_preview=preview_create,
    ),
    ToolSpec(
        name="update_calendar_event",
        description=(
            "Propose changing an event in the user's Google Calendar (title, date, times, "
            "location, description, reminders) by its NEXUS event_id. Only events the user "
            "organizes. Nothing changes until the user approves it; the change is refused if "
            "the event was edited in Google after approval."
        ),
        args_model=UpdateCalendarEventArgs,
        handler=update_calendar_event,
        permission=PermissionLevel.WRITE,
        access="write",
        requires_approval=True,
        timeout_seconds=WRITE_TIMEOUT_SECONDS,
        action_label="Change Google Calendar event",
        persist_output=False,
        output_summary=write_output_summary,
        approval_preview=preview_update,
    ),
    ToolSpec(
        name="delete_calendar_event",
        description=(
            "Propose deleting an event the user organizes from their Google Calendar by its "
            "NEXUS event_id. Always needs the user's approval; no cancellation emails are sent."
        ),
        args_model=DeleteCalendarEventArgs,
        handler=delete_calendar_event,
        permission=PermissionLevel.SENSITIVE,
        access="write",
        requires_approval=True,
        timeout_seconds=WRITE_TIMEOUT_SECONDS,
        action_label="Delete Google Calendar event",
        persist_output=False,
        output_summary=write_output_summary,
        approval_preview=preview_delete,
    ),
)

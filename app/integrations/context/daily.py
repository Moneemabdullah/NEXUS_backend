"""Unified daily context: today's events, deadlines, overdue work, new announcements,
important emails and weather, with cross-source relations. (Workstream G)

Contract:
- ``build`` reads only stored data plus WeatherService (cached; failures -> weather None and
  a note). It never calls Google (callers refresh first via SyncCoordinator.ensure_fresh).
- Day boundaries in the user's timezone (UserProfile.timezone, else DEFAULT_TIMEZONE).
- related: groups items whose normalized course name (Classroom course name/section, e.g.
  "CSE 101") appears in event titles, email subjects/snippets, or matches an assignment or
  announcement course; reason explains the match. Pure helper ``relate``.
- notes: deterministic one-liners, e.g. rain probability >= 60% -> "High chance of rain
  (80%) — take an umbrella", conflicts, overdue counts, stale sources.
- sources: freshness per source from IntegrationSyncState / Integration (never_synced,
  not_connected, missing_scope, error, stale > GOOGLE_SYNC_STALE_MINUTES, fresh). A partial
  run's informational code (INFORMATIONAL_CODES, e.g. budget_exhausted) is reported as the
  error_code of a fresh/stale source, never as "error".

Implementation notes:
- Course keys: a course code in the name or section (e.g. "CSE 101", "cse-101", "CSE101" all
  match each other) is preferred; otherwise the whole course name. Matching is
  case-insensitive on word boundaries. A group needs items from at least two kinds (events,
  assignments, announcements, emails).
- ``build`` window: events overlapping the day; deadlines due today or tomorrow; overdue
  (not turned-in) coursework; announcements posted since the start of the previous day;
  important emails received since the start of the previous day. Times are local to the day.
"""

import re
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.logging import get_logger
from app.integrations.context.deadlines import (
    TURNED_IN_STATES,
    DeadlineService,
    safe_zone,
    submission_state,
    user_timezone,
)
from app.integrations.errors import IntegrationError, InvalidLocationError
from app.integrations.google.scopes import GoogleService, has_service
from app.integrations.types import (
    MAX_DESCRIPTION_CHARS,
    MAX_SNIPPET_CHARS,
    AnnouncementItem,
    AssignmentItem,
    CalendarEventItem,
    DailyContext,
    EmailItem,
    EventConflict,
    FreshnessState,
    RelatedGroup,
    SourceName,
    SourceStatus,
    WeatherReport,
)
from app.integrations.weather.service import WeatherService
from app.models import (
    CalendarEvent,
    DataSource,
    ExternalRecord,
    ExternalRecordType,
    Integration,
    IntegrationProvider,
    IntegrationStatus,
    IntegrationSyncState,
)
from app.utils.time import ensure_aware

logger = get_logger(__name__)

RAIN_NOTE_THRESHOLD = 60
MAX_EVENTS = 100
MAX_LIST = 20

SERVICE_SOURCES: dict[GoogleService, SourceName] = {
    "calendar": "google_calendar",
    "classroom": "google_classroom",
    "gmail": "gmail",
}
SOURCE_LABELS: dict[str, str] = {
    "google_calendar": "Google Calendar",
    "google_classroom": "Google Classroom",
    "gmail": "Gmail",
    "open_meteo": "Weather",
}


def service_for_resource(resource: str) -> GoogleService | None:
    for service in SERVICE_SOURCES:
        if resource == service or resource.startswith(service + ":"):
            return service
    return None


# --- relations ----------------------------------------------------------------------------------

_CODE_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{2,5})[\s\-_]?(\d{3,4}[A-Za-z]?)(?![A-Za-z0-9])")


def _course_key(name: str) -> tuple[str, str, re.Pattern[str]] | None:
    """(key, label, pattern) for a course name: its course code if any, else the name."""
    cleaned = " ".join(name.split())
    if not cleaned:
        return None
    code = _CODE_RE.search(cleaned)
    if code:
        letters, digits = code.group(1).upper(), code.group(2).upper()
        label = f"{letters} {digits}"
        pattern = rf"(?<![A-Za-z0-9]){re.escape(letters)}[\s\-_]?{re.escape(digits)}(?![A-Za-z0-9])"
        return label.lower(), label, re.compile(pattern, re.IGNORECASE)
    tokens = re.findall(r"[A-Za-z0-9]+", cleaned)
    if not tokens or len("".join(tokens)) < 3:
        return None
    pattern = r"(?<![A-Za-z0-9])" + r"[\W_]+".join(map(re.escape, tokens)) + r"(?![A-Za-z0-9])"
    return " ".join(tokens).lower(), cleaned, re.compile(pattern, re.IGNORECASE)


def relate(
    *,
    course_names: list[str],
    events: list[CalendarEventItem],
    assignments: list[AssignmentItem],
    announcements: list[AnnouncementItem],
    emails: list[EmailItem],
) -> list[RelatedGroup]:
    keys: dict[str, tuple[str, re.Pattern[str]]] = {}
    for name in course_names:
        parsed = _course_key(name)
        if parsed is not None and parsed[0] not in keys:
            keys[parsed[0]] = (parsed[1], parsed[2])

    groups: list[RelatedGroup] = []
    for key in sorted(keys):
        label, pattern = keys[key]
        reasons: list[str] = []
        event_ids = [e.id for e in events if pattern.search(e.title)]
        if event_ids:
            reasons.append("course name in event title")
        assignment_ids = [
            a.id
            for a in assignments
            if (a.course_name and pattern.search(a.course_name)) or pattern.search(a.title)
        ]
        if assignment_ids:
            reasons.append("assignment course")
        announcement_ids = [
            a.id for a in announcements if a.course_name and pattern.search(a.course_name)
        ]
        if announcement_ids:
            reasons.append("announcement course")
        email_ids = [
            m.message_id
            for m in emails
            if pattern.search(m.subject or "") or pattern.search(m.snippet or "")
        ]
        if email_ids:
            reasons.append("course name in email subject/snippet")
        if len(reasons) < 2:
            continue
        groups.append(
            RelatedGroup(
                key=key,
                label=label,
                event_ids=event_ids,
                assignment_ids=assignment_ids,
                announcement_ids=announcement_ids,
                email_message_ids=email_ids,
                reason=f"{label}: " + ", ".join(reasons),
            )
        )
    return groups


# --- source freshness ---------------------------------------------------------------------------


def _error_code(last_error: str | None) -> str | None:
    if not last_error:
        return None
    return last_error.split(":", 1)[0].strip() or None


# Codes a sync records with a *successful* partial run (the stored data is valid, the run
# just did not get through everything, e.g. Classroom's budget ran out and it resumes from
# its cursor next time). They are reported, but never make a source "error": freshness then
# follows the last success time like any other success.
INFORMATIONAL_CODES = frozenset({"budget_exhausted", "course_list_truncated"})


def freshness_of(
    states: Sequence[IntegrationSyncState], now: datetime, stale_minutes: int
) -> tuple[FreshnessState, datetime | None, str | None]:
    if not states:
        return "never_synced", None, None
    successes = [ensure_aware(s.last_success_at) for s in states if s.last_success_at]
    oldest = min(successes) if successes else None
    note: str | None = None
    for state in states:
        code = _error_code(state.last_error)
        if code is None:
            continue
        if code in INFORMATIONAL_CODES and state.last_success_at is not None:
            note = note or code
            continue
        return "error", oldest, code
    if len(successes) < len(states) or oldest is None:
        return "never_synced", oldest, note
    if now - oldest > timedelta(minutes=stale_minutes):
        return "stale", oldest, note
    return "fresh", oldest, note


async def _google_integration(session: AsyncSession, user_id: uuid.UUID) -> Integration | None:
    return await session.scalar(
        select(Integration)
        .where(Integration.user_id == user_id, Integration.provider == IntegrationProvider.GOOGLE)
        .execution_options(populate_existing=True)
    )


def _connected(integration: Integration | None) -> bool:
    return (
        integration is not None
        and integration.encrypted_credentials is not None
        and integration.status in (IntegrationStatus.CONNECTED, IntegrationStatus.ERROR)
    )


async def service_status(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    now: datetime,
    service: GoogleService,
    *,
    integration: Integration | None = None,
    states: Sequence[IntegrationSyncState] | None = None,
) -> SourceStatus:
    source = SERVICE_SOURCES[service]
    if integration is None:
        integration = await _google_integration(session, user_id)
    if integration is None or not _connected(integration):
        return SourceStatus(source=source, freshness="not_connected")
    if not has_service(list(integration.scopes or []), service):
        return SourceStatus(source=source, freshness="missing_scope")
    if states is None:
        states = (
            await session.scalars(
                select(IntegrationSyncState)
                .where(
                    IntegrationSyncState.user_id == user_id,
                    IntegrationSyncState.integration_id == integration.id,
                )
                .execution_options(populate_existing=True)
            )
        ).all()
    mine = [s for s in states if service_for_resource(s.resource) == service]
    freshness, last_success, code = freshness_of(mine, now, settings.google_sync_stale_minutes)
    if integration.status == IntegrationStatus.ERROR:
        freshness, code = "error", _error_code(integration.last_error) or "integration_error"
    return SourceStatus(
        source=source, freshness=freshness, last_success_at=last_success, error_code=code
    )


async def source_statuses(
    session: AsyncSession,
    settings: Settings,
    user_id: uuid.UUID,
    now: datetime,
) -> list[SourceStatus]:
    """One entry per source: google_calendar, google_classroom, gmail, open_meteo
    (open_meteo: "fresh" when a location is configured, else "not_connected")."""
    integration = await _google_integration(session, user_id)
    states: list[IntegrationSyncState] = []
    if integration is not None:
        states = list(
            (
                await session.scalars(
                    select(IntegrationSyncState)
                    .where(
                        IntegrationSyncState.user_id == user_id,
                        IntegrationSyncState.integration_id == integration.id,
                    )
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
    result = [
        await service_status(
            session, settings, user_id, now, service, integration=integration, states=states
        )
        for service in SERVICE_SOURCES
    ]
    result.append(
        SourceStatus(
            source="open_meteo",
            freshness="fresh" if settings.weather_default_location else "not_connected",
        )
    )
    return result


# --- conversions --------------------------------------------------------------------------------


def _clip(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    return value if len(value) <= limit else value[: limit - 1] + "…"


def event_item(event: CalendarEvent) -> CalendarEventItem:
    return CalendarEventItem(
        id=event.id,
        source="google_calendar" if event.source == DataSource.GOOGLE_CALENDAR else "manual",
        external_id=event.external_id,
        calendar_id=event.calendar_id,
        title=event.title,
        description=_clip(event.description, MAX_DESCRIPTION_CHARS),
        location=event.location,
        starts_at=ensure_aware(event.starts_at),
        ends_at=ensure_aware(event.ends_at),
        is_all_day=event.is_all_day,
        timezone=event.timezone,
        category=event.category,
        category_source=event.category_source,
        status=event.status,
        html_link=event.html_link,
        recurring_event_id=event.recurring_event_id,
        external_updated_at=(
            ensure_aware(event.external_updated_at) if event.external_updated_at else None
        ),
    )


def _data(record: ExternalRecord) -> dict[str, Any]:
    return dict(record.data or {})


def assignment_item(record: ExternalRecord, now: datetime) -> AssignmentItem:
    data = _data(record)
    due = ensure_aware(record.due_at) if record.due_at else None
    sub = submission_state(record)
    if sub in TURNED_IN_STATES:
        state: Any = "turned_in"
    elif due is None:
        state = "no_due_date"
    elif due < now:
        state = "overdue"
    else:
        state = "upcoming"
    max_points = data.get("max_points")
    return AssignmentItem(
        id=record.id,
        external_id=record.external_id,
        course_external_id=record.parent_external_id or "",
        course_name=data.get("course_name"),
        title=record.title,
        description=_clip(record.summary, MAX_DESCRIPTION_CHARS),
        due_at=due,
        due_has_time=record.due_has_time,
        state=state,
        submission_state=sub,
        work_type=data.get("work_type"),
        max_points=float(max_points) if isinstance(max_points, int | float) else None,
        url=record.url,
        external_updated_at=(
            ensure_aware(record.external_updated_at) if record.external_updated_at else None
        ),
    )


def announcement_item(record: ExternalRecord, new_since: datetime | None) -> AnnouncementItem:
    first_seen = ensure_aware(record.first_seen_at)
    return AnnouncementItem(
        id=record.id,
        external_id=record.external_id,
        course_external_id=record.parent_external_id or "",
        course_name=_data(record).get("course_name"),
        text=_clip(record.summary or record.title, MAX_DESCRIPTION_CHARS) or "",
        url=record.url,
        created_at=ensure_aware(record.occurs_at) if record.occurs_at else None,
        external_updated_at=(
            ensure_aware(record.external_updated_at) if record.external_updated_at else None
        ),
        is_new=new_since is not None and first_seen >= new_since,
    )


def email_item(record: ExternalRecord) -> EmailItem:
    data = _data(record)
    labels = data.get("labels")
    reasons = data.get("reasons")
    return EmailItem(
        id=record.id,
        message_id=record.external_id,
        thread_id=record.parent_external_id,
        sender=record.author,
        subject=record.title,
        snippet=_clip(record.summary, MAX_SNIPPET_CHARS),
        received_at=ensure_aware(record.occurs_at) if record.occurs_at else None,
        labels=[str(x) for x in labels] if isinstance(labels, list) else [],
        is_unread=bool(data.get("is_unread")),
        is_important=bool(data.get("is_important")),
        needs_response=bool(data.get("needs_response")),
        reasons=[str(x) for x in reasons] if isinstance(reasons, list) else [],
        url=record.url,
    )


def find_conflicts(events: list[CalendarEventItem]) -> list[EventConflict]:
    timed = sorted(
        (e for e in events if not e.is_all_day and e.status != "cancelled"),
        key=lambda e: (e.starts_at, e.ends_at, str(e.id)),
    )
    conflicts: list[EventConflict] = []
    for i, first in enumerate(timed):
        for second in timed[i + 1 :]:
            if second.starts_at >= first.ends_at:
                break
            overlap = min(first.ends_at, second.ends_at) - second.starts_at
            minutes = int(overlap.total_seconds() // 60)
            if minutes > 0:
                conflicts.append(EventConflict(first=first, second=second, overlap_minutes=minutes))
    return conflicts


# --- service ------------------------------------------------------------------------------------


class DailyContextService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        user_id: uuid.UUID,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        weather: WeatherService | None = None,
    ) -> None:
        self.session = session
        self.settings = settings
        self.user_id = user_id
        self.now = now
        self.weather = weather

    async def _records(
        self, record_type: ExternalRecordType, *conditions: Any, order: Any = None, limit: int
    ) -> list[ExternalRecord]:
        query = select(ExternalRecord).where(
            ExternalRecord.user_id == self.user_id,
            ExternalRecord.record_type == record_type,
            ExternalRecord.removed_at.is_(None),
            *conditions,
        )
        if order is not None:
            query = query.order_by(*order)
        return list((await self.session.scalars(query.limit(limit))).all())

    async def _events(self, start: datetime, end: datetime) -> list[CalendarEventItem]:
        rows = await self.session.scalars(
            select(CalendarEvent)
            .where(
                CalendarEvent.user_id == self.user_id,
                CalendarEvent.status != "cancelled",
                CalendarEvent.starts_at < end,
                or_(CalendarEvent.ends_at > start, CalendarEvent.starts_at >= start),
            )
            .order_by(CalendarEvent.starts_at, CalendarEvent.id)
            .limit(MAX_EVENTS)
        )
        return [event_item(e) for e in rows.all()]

    async def _weather(self, day: date, today: date, notes: list[str]) -> WeatherReport | None:
        offset = (day - today).days
        if offset < 0 or offset > 15:
            return None
        service = self.weather or WeatherService(self.session, self.settings, now=self.now)
        try:
            report = await service.forecast(days=max(1, offset + 1))
        except InvalidLocationError:
            notes.append("Weather unavailable: no location configured")
            return None
        except IntegrationError as exc:
            logger.info("daily_context_weather_failed", error_code=exc.code)
            notes.append("Weather is unavailable right now")
            return None
        except Exception as exc:  # weather must never break the daily context
            logger.warning("daily_context_weather_failed", error_class=type(exc).__name__)
            notes.append("Weather is unavailable right now")
            return None
        if report.stale:
            notes.append("Weather data may be out of date")
        for forecast_day in report.daily:
            if forecast_day.date != day:
                continue
            chance = forecast_day.precipitation_probability_max
            if chance is not None and chance >= RAIN_NOTE_THRESHOLD:
                notes.append(f"High chance of rain ({chance}%) — take an umbrella")
        return report

    async def build(self, day: date | None = None) -> DailyContext:
        now = self.now()
        tz_name = await user_timezone(self.session, self.settings, self.user_id)
        zone = safe_zone(tz_name, self.settings.default_timezone)
        today = now.astimezone(zone).date()
        day = day or today
        start = datetime.combine(day, time(0), tzinfo=zone).astimezone(UTC)
        end = datetime.combine(day + timedelta(days=1), time(0), tzinfo=zone).astimezone(UTC)
        after_tomorrow = datetime.combine(day + timedelta(days=2), time(0), tzinfo=zone)
        since = datetime.combine(day - timedelta(days=1), time(0), tzinfo=zone).astimezone(UTC)
        notes: list[str] = []

        events = await self._events(start, end)
        conflicts = find_conflicts(events)
        deadlines = await DeadlineService(
            self.session, self.settings, self.user_id, now=self.now
        ).between(start, after_tomorrow.astimezone(UTC), limit=MAX_LIST)

        coursework = await self._records(
            ExternalRecordType.COURSEWORK,
            ExternalRecord.due_at.is_not(None),
            ExternalRecord.due_at < now + timedelta(days=7),
            order=(ExternalRecord.due_at.desc(), ExternalRecord.id),
            limit=200,
        )
        open_work = [
            assignment_item(r, now)
            for r in coursework
            if submission_state(r) not in TURNED_IN_STATES
        ]
        overdue = [a for a in open_work if a.state == "overdue"][:MAX_LIST]
        upcoming_work = sorted(
            (a for a in open_work if a.state == "upcoming"),
            key=lambda a: (a.due_at or now, str(a.id)),
        )

        classroom_state = await self.session.scalar(
            select(IntegrationSyncState).where(
                IntegrationSyncState.user_id == self.user_id,
                IntegrationSyncState.resource == "classroom",
            )
        )
        new_since = (
            ensure_aware(classroom_state.last_attempt_at)
            if classroom_state is not None and classroom_state.last_attempt_at is not None
            else None
        )
        announcement_rows = await self._records(
            ExternalRecordType.ANNOUNCEMENT,
            ExternalRecord.occurs_at >= since,
            ExternalRecord.occurs_at < end,
            order=(ExternalRecord.occurs_at.desc(), ExternalRecord.id),
            limit=MAX_LIST,
        )
        announcements = [announcement_item(r, new_since) for r in announcement_rows]

        email_rows = await self._records(
            ExternalRecordType.EMAIL,
            ExternalRecord.occurs_at >= since,
            ExternalRecord.occurs_at < end,
            order=(ExternalRecord.occurs_at.desc(), ExternalRecord.id),
            limit=200,
        )
        emails = [
            item
            for item in (email_item(r) for r in email_rows)
            if item.is_important or item.needs_response
        ][:MAX_LIST]

        course_rows = await self._records(
            ExternalRecordType.COURSE, order=(ExternalRecord.title,), limit=200
        )
        course_names: list[str] = []
        for course in course_rows:
            course_names.append(course.title)
            section = _data(course).get("section")
            if isinstance(section, str) and section.strip():
                course_names.append(section)
        course_names += [a.course_name for a in [*overdue, *upcoming_work] if a.course_name]
        course_names += [a.course_name for a in announcements if a.course_name]
        related = relate(
            course_names=course_names,
            events=events,
            assignments=[*overdue, *upcoming_work],
            announcements=announcements,
            emails=emails,
        )

        weather = await self._weather(day, today, notes)
        for conflict in conflicts:
            notes.append(
                f"Overlapping events: {conflict.first.title} and {conflict.second.title} "
                f"({conflict.overlap_minutes} min)"
            )
        if overdue:
            noun = "assignment" if len(overdue) == 1 else "assignments"
            notes.append(f"{len(overdue)} overdue {noun}")
        sources = await source_statuses(self.session, self.settings, self.user_id, now)
        notes.extend(_source_notes(sources))

        return DailyContext(
            date=day,
            timezone=tz_name,
            generated_at=now,
            weather=weather,
            events=events,
            conflicts=conflicts,
            deadlines=deadlines,
            overdue_assignments=overdue,
            new_announcements=announcements,
            important_emails=emails,
            related=related,
            sources=sources,
            notes=notes,
        )


def _source_notes(sources: list[SourceStatus]) -> list[str]:
    notes: list[str] = []
    google = [s for s in sources if s.source != "open_meteo"]
    if google and all(s.freshness == "not_connected" for s in google):
        return ["Google is not connected"]
    for status in google:
        label = SOURCE_LABELS[status.source]
        if status.freshness == "stale":
            notes.append(f"{label} data may be out of date")
        elif status.freshness == "error":
            notes.append(f"{label} sync failed ({status.error_code or 'error'})")
        elif status.freshness == "never_synced":
            notes.append(f"{label} has not been synced yet")
        elif status.freshness == "missing_scope":
            notes.append(f"{label} access was not granted")
    return notes

"""Google Classroom: courses, coursework (own submission state) and announcements synced
into ``external_records``; read queries. Read-only API calls only. (Workstream D)

Contract:
- Sync resource "classroom". courses.list(studentId="me", courseStates=ACTIVE), paginated
  (pageSize 100). Per course: courseWork.list (orderBy "dueDate desc"? no: default), and
  courseWork.studentSubmissions.list(courseWorkId="-", userId="me") for own submission
  states, and announcements.list (pageSize 50, orderBy updateTime desc, stop after
  announcements older than 60 days). Respect the monotonic ``deadline`` between calls and
  between pages (``GoogleApiClient.pages(deadline=...)``; outcome "partial" when cut short).
  Classroom has no incremental API, so changes are detected with ``updateTime`` +
  ``content_hash``; the sync state's cursor is only a resume point ("course:<id>", the last
  course handled by a run cut short), so the next run continues with the courses after it.
  Course ids must match ``[A-Za-z0-9_-]{1,255}`` (others are dropped) and are
  percent-encoded in request paths.
- Records: COURSE (external_id course.id; title name; data {section, room, descriptionHeading,
  state}); COURSEWORK (external_id courseWork.id; parent_external_id course.id; title; summary
  = description truncated; url alternateLink; due_at / due_has_time; state = courseWork.state;
  data {course_name, submission_state, work_type, max_points}); ANNOUNCEMENT (external_id
  announcement.id; parent course id; title = first line (<=120 chars) of text; summary = text
  truncated; occurs_at = creationTime; data {course_name}).
- Due dates: Classroom ``dueDate``/``dueTime`` are UTC. With both -> exact UTC instant,
  due_has_time=True. dueDate without dueTime -> 23:59 of that date in the user's timezone,
  due_has_time=False. No dueDate -> due_at None (never invented).
- Items previously stored but no longer returned for a fully synced course -> removed_at set
  (not deleted). Reappearing -> removed_at cleared. Queries exclude removed items.
- ``assignment_state`` (pure): TURNED_IN/RETURNED -> "turned_in"; no due -> "no_due_date";
  due < now -> "overdue"; else "upcoming".
- Read queries never call Google; only rows of ``user_id``.

Implementation notes:
- Every row written by one sync run uses the same ``run_at`` timestamp (the sync state's
  ``last_attempt_at`` set when the lease was taken), so ``first_seen_at == run_at`` marks
  items first seen by that run.
- A course that is no longer returned by a fully paginated course list is marked removed,
  together with its coursework and announcements (the student left it or it was archived).
- Announcements older than ``ANNOUNCEMENT_WINDOW_DAYS`` are neither fetched nor stored, and
  stored ones outside that window are never marked removed (they were simply not fetched).
- Partial runs (budget exhausted, one course failed) still record a success on the sync
  state (the stored data is valid) with ``last_error`` set to the error code. The lease is
  renewed between courses; when it was lost the run stops (outcome "partial", error_code
  "lease_lost") without writing the sync state.
- Busy lease -> "skipped" + "sync_in_progress"; rate-limit backoff still running ->
  "skipped" + "external_rate_limited" with the remaining seconds. A rate limit without
  Retry-After backs off DEFAULT_RATE_LIMIT_RETRY_SECONDS.
"""

import hashlib
import json
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.logging import get_logger
from app.integrations.errors import (
    ExternalRateLimitError,
    ExternalServiceError,
    InsufficientScopeError,
    IntegrationError,
    IntegrationNotConfiguredError,
    IntegrationNotConnectedError,
    ReauthorizationRequiredError,
)
from app.integrations.google.http import GoogleApiClient
from app.integrations.sync_state import (
    DEFAULT_LEASE_SECONDS,
    SyncStateRepository,
    lease_seconds_for,
)
from app.integrations.types import (
    MAX_DESCRIPTION_CHARS,
    AnnouncementItem,
    AssignmentItem,
    AssignmentState,
    CourseItem,
    SyncOutcome,
    SyncResult,
)
from app.models import (
    DataSource,
    ExternalRecord,
    ExternalRecordType,
    IntegrationSyncState,
    UserProfile,
)
from app.utils.time import ensure_aware

CLASSROOM_API = "https://classroom.googleapis.com/v1"

AssignmentFilter = Literal["all", "upcoming", "overdue", "no_due_date", "turned_in"]

RESOURCE = "classroom"
SOURCE = DataSource.GOOGLE_CLASSROOM
ANNOUNCEMENT_WINDOW_DAYS = 60
ANNOUNCEMENT_TITLE_CHARS = 120
MAX_TITLE_CHARS = 500
MAX_STATE_CHARS = 32
_IN_CHUNK = 500
# Course ids are interpolated into request paths: anything else is dropped (and they are
# still percent-encoded), so an id can never change the path or add a query.
_COURSE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,255}$")
_TURNED_IN = frozenset({"TURNED_IN", "RETURNED"})
_FATAL_ERRORS = (
    ExternalRateLimitError,
    ReauthorizationRequiredError,
    IntegrationNotConnectedError,
    IntegrationNotConfiguredError,
)
DEFAULT_RATE_LIMIT_RETRY_SECONDS = 60.0
BUDGET_EXHAUSTED = "budget_exhausted"
LEASE_LOST = "lease_lost"
# Sync state cursor: the last course handled by an unfinished cycle ("course:<id>").
CURSOR_PREFIX = "course:"

logger = get_logger(__name__)


def assignment_state(
    due_at: datetime | None, submission_state: str | None, now: datetime
) -> AssignmentState:
    if submission_state in _TURNED_IN:
        return "turned_in"
    if due_at is None:
        return "no_due_date"
    if ensure_aware(due_at) < ensure_aware(now):
        return "overdue"
    return "upcoming"


# --- parsing helpers ----------------------------------------------------------------------


def _truncate(value: Any, limit: int) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _parse_time(value: Any) -> datetime | None:
    """RFC 3339 timestamp -> aware UTC datetime (None when missing or malformed)."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ensure_aware(parsed).astimezone(UTC)


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def due_from_classroom(due_date: Any, due_time: Any, tz: ZoneInfo) -> tuple[datetime | None, bool]:
    """(due_at in UTC, due_has_time). ``dueDate``/``dueTime`` are UTC in the API. A date
    without a time is stored as 23:59 local on that date. No (valid) date -> (None, False)."""
    if not isinstance(due_date, dict):
        return None, False
    try:
        day = date(
            _int(due_date.get("year")), _int(due_date.get("month")), _int(due_date.get("day"))
        )
    except ValueError:
        return None, False
    if isinstance(due_time, dict):
        try:
            instant = datetime(
                day.year,
                day.month,
                day.day,
                _int(due_time.get("hours")),
                _int(due_time.get("minutes")),
                _int(due_time.get("seconds")),
                tzinfo=UTC,
            )
        except ValueError:
            return None, False
        return instant, True
    local = datetime(day.year, day.month, day.day, 23, 59, tzinfo=tz)
    return local.astimezone(UTC), False


def _announcement_title(text: str | None) -> str:
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped:
            return _truncate(stripped, ANNOUNCEMENT_TITLE_CHARS) or "(announcement)"
    return "(announcement)"


@dataclass
class _Rec:
    external_id: str
    title: str
    parent_external_id: str | None = None
    summary: str | None = None
    url: str | None = None
    occurs_at: datetime | None = None
    due_at: datetime | None = None
    due_has_time: bool = False
    state: str | None = None
    data: dict[str, Any] = field(default_factory=dict)
    external_updated_at: datetime | None = None

    def content_hash(self) -> str:
        def iso(value: datetime | None) -> str | None:
            return ensure_aware(value).astimezone(UTC).isoformat() if value else None

        payload = {
            "parent": self.parent_external_id,
            "title": self.title,
            "summary": self.summary,
            "url": self.url,
            "occurs_at": iso(self.occurs_at),
            "due_at": iso(self.due_at),
            "due_has_time": self.due_has_time,
            "state": self.state,
            "data": self.data,
            "updated": iso(self.external_updated_at),
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(raw.encode()).hexdigest()


@dataclass
class _Run:
    """Accumulated outcome of one sync run."""

    run_at: datetime
    integration_id: uuid.UUID
    upserted: int = 0
    removed: int = 0
    seen: int = 0
    new_ids: list[uuid.UUID] = field(default_factory=list)
    changed_ids: list[uuid.UUID] = field(default_factory=list)
    error_code: str | None = None
    # Resume point: None = start from the first course; updated as courses are handled.
    cursor: str | None = None


class _LeaseLost(Exception):
    """The sync state's lease expired and may now be held by another request."""


def course_cursor(course_id: str) -> str:
    return CURSOR_PREFIX + course_id


def resume_order(records: list[_Rec], cursor: str | None) -> list[_Rec]:
    """Courses in the order a run visits them: those after the course named by ``cursor``
    first, then the rest (a rotation), so a run that ran out of budget continues where the
    previous one stopped and every course is eventually reached."""
    if not cursor or not cursor.startswith(CURSOR_PREFIX):
        return list(records)
    last = cursor[len(CURSOR_PREFIX) :]
    for index, record in enumerate(records):
        if record.external_id == last:
            return records[index + 1 :] + records[: index + 1]
    return list(records)


async def _close(iterator: AsyncIterator[Any]) -> None:
    aclose = getattr(iterator, "aclose", None)
    if aclose is not None:
        await aclose()


def _course_record(course: dict[str, Any]) -> _Rec | None:
    course_id = course.get("id")
    if course_id is None or isinstance(course_id, bool):
        return None
    course_id = str(course_id)
    if not _COURSE_ID_RE.match(course_id):
        logger.warning("classroom_course_id_rejected")
        return None
    return _Rec(
        external_id=course_id,
        title=_truncate(course.get("name"), MAX_TITLE_CHARS) or "(unnamed course)",
        summary=_truncate(course.get("description"), MAX_DESCRIPTION_CHARS),
        url=course.get("alternateLink") or None,
        state=_truncate(course.get("courseState"), MAX_STATE_CHARS),
        data={
            "section": course.get("section"),
            "room": course.get("room"),
            "descriptionHeading": _truncate(
                course.get("descriptionHeading"), MAX_DESCRIPTION_CHARS
            ),
            "state": course.get("courseState"),
        },
        external_updated_at=_parse_time(course.get("updateTime")),
    )


def _max_points(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


# --- service ------------------------------------------------------------------------------


class ClassroomService:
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

    # --- sync ---------------------------------------------------------------------------------

    async def sync(self, client: GoogleApiClient, *, deadline: float) -> list[SyncResult]:
        """Never raises for upstream errors (SyncResult.error_code), including a revoked
        token: ``ReauthorizationRequiredError`` is recorded on the sync state and returned as
        a failed result with error_code "reauthorization_required". A missing connection
        raises ``IntegrationNotConnectedError`` before anything is recorded. Commits."""
        integration = await client.integration()
        try:
            await client.require_service("classroom")
        except InsufficientScopeError as exc:
            return [self._result("skipped", error_code=exc.code)]
        if time.monotonic() >= deadline:
            return [self._result("skipped", error_code=BUDGET_EXHAUSTED)]

        repo = SyncStateRepository(self.session, self.now)
        integration_id = integration.id
        lease = lease_seconds_for(self.settings, remaining_budget=deadline - time.monotonic())
        state = await repo.acquire(integration, RESOURCE, lease_seconds=lease)
        if state is None:
            existing = await repo.get(integration_id, RESOURCE)
            if existing is not None and existing.retry_after is not None:
                remaining = (ensure_aware(existing.retry_after) - self.now()).total_seconds()
                if remaining > 0:
                    return [
                        self._result(
                            "skipped",
                            error_code=ExternalRateLimitError.code,
                            retry_after_seconds=remaining,
                        )
                    ]
            return [self._result("skipped", error_code="sync_in_progress")]

        run_at = ensure_aware(state.last_attempt_at or self.now()).astimezone(UTC)
        run = _Run(run_at=run_at, integration_id=integration_id, cursor=state.cursor)

        async def renew() -> None:
            remaining = deadline - time.monotonic()
            lease = lease_seconds_for(self.settings, remaining_budget=remaining)
            if not await repo.renew(state, lease_seconds=lease):
                raise _LeaseLost

        try:
            outcome = await self._sync_all(client, deadline, run, renew)
        except _LeaseLost:
            # Another request may hold the lease now: never write its state. What was stored
            # so far is committed and valid.
            await self.session.commit()
            logger.warning("classroom_sync_lease_lost")
            return [self._result("partial", run, error_code=LEASE_LOST)]
        except ReauthorizationRequiredError as exc:
            # Errors come from HTTP calls, never from a half-written batch: what was stored
            # before them is complete and valid, so it is kept.
            state.cursor = run.cursor
            await repo.fail(state, error_code=exc.code)
            logger.warning("classroom_sync_failed", error_code=exc.code)
            return [self._result("failed", run, error_code=exc.code)]
        except ExternalRateLimitError as exc:
            retry = exc.retry_after or DEFAULT_RATE_LIMIT_RETRY_SECONDS
            state.cursor = run.cursor
            await repo.fail(state, error_code=exc.code, retry_after_seconds=retry)
            logger.warning("classroom_sync_rate_limited", retry_after=retry)
            return [self._result("failed", run, error_code=exc.code, retry_after_seconds=retry)]
        except IntegrationError as exc:
            state.cursor = run.cursor
            await repo.fail(state, error_code=exc.code)
            logger.warning("classroom_sync_failed", error_code=exc.code)
            return [self._result("failed", run, error_code=exc.code)]
        except BaseException:
            await self.session.rollback()
            reloaded = await repo.get(integration_id, RESOURCE)
            if reloaded is not None:
                await repo.release(reloaded)
            raise

        await repo.succeed(
            state,
            cursor=run.cursor if outcome == "partial" else None,
            items=run.seen,
            error_code=run.error_code if outcome == "partial" else None,
        )
        logger.info(
            "classroom_sync_finished",
            outcome=outcome,
            upserted=run.upserted,
            removed=run.removed,
            new=len(run.new_ids),
            changed=len(run.changed_ids),
            error_code=run.error_code,
        )
        return [self._result(outcome, run, error_code=run.error_code)]

    def _result(
        self,
        outcome: SyncOutcome,
        run: _Run | None = None,
        *,
        error_code: str | None = None,
        retry_after_seconds: float | None = None,
    ) -> SyncResult:
        return SyncResult(
            source="google_classroom",
            resource=RESOURCE,
            outcome=outcome,
            items_upserted=run.upserted if run else 0,
            items_removed=run.removed if run else 0,
            new_item_ids=list(run.new_ids) if run else [],
            changed_item_ids=list(run.changed_ids) if run else [],
            error_code=error_code,
            retry_after_seconds=retry_after_seconds,
            incremental=False,
            finished_at=self.now(),
        )

    async def _sync_all(
        self,
        client: GoogleApiClient,
        deadline: float,
        run: _Run,
        renew: Callable[[], Awaitable[None]],
    ) -> SyncOutcome:
        """Courses are visited in ``resume_order``; ``run.cursor`` names the last course
        handled, so a run cut short by the budget continues after it next time. Courses not
        visited are never touched (nothing of theirs is marked removed)."""
        tz = await self._user_tz()

        # 1. Courses (failure here fails the whole run).
        courses, complete = await self._collect(
            client.pages(
                CLASSROOM_API + "/courses",
                {"studentId": "me", "courseStates": "ACTIVE", "pageSize": 100},
                deadline=deadline,
                clock=time.monotonic,
            ),
            "courses",
        )
        records = [r for r in (_course_record(c) for c in courses) if r is not None]
        await self._upsert(ExternalRecordType.COURSE, records, run)
        if complete:
            gone = await self._mark_removed(
                ExternalRecordType.COURSE, None, {r.external_id for r in records}, run
            )
            for course_id in gone:  # its coursework and announcements go with it
                for record_type in (ExternalRecordType.COURSEWORK, ExternalRecordType.ANNOUNCEMENT):
                    await self._mark_removed(record_type, course_id, set(), run)
        else:
            run.error_code = "course_list_truncated"
        await self.session.commit()

        # 2. Per course; one course's failure does not abort the others.
        partial = not complete
        for index, record in enumerate(resume_order(records, run.cursor)):
            if time.monotonic() >= deadline:
                run.error_code = BUDGET_EXHAUSTED
                return "partial"
            if index > 0:
                await renew()
            try:
                finished = await self._sync_course(client, record, tz, deadline, run)
            except _FATAL_ERRORS:
                raise
            except IntegrationError as exc:
                # Raised by an HTTP call: anything already stored for the course (e.g. its
                # complete coursework) is valid; the course just counts as not fully synced.
                await self.session.commit()
                logger.warning("classroom_course_sync_failed", error_code=exc.code)
                run.error_code = run.error_code or exc.code
                run.cursor = course_cursor(record.external_id)
                partial = True
                continue
            await self.session.commit()
            if not finished:
                run.error_code = BUDGET_EXHAUSTED
                return "partial"
            run.cursor = course_cursor(record.external_id)
        if partial:
            # Every course of the list was handled: the next run starts a new cycle.
            run.cursor = None
        return "partial" if partial else "succeeded"

    async def _sync_course(
        self,
        client: GoogleApiClient,
        course: _Rec,
        tz: ZoneInfo,
        deadline: float,
        run: _Run,
    ) -> bool:
        """Fetch and store one course. False when the deadline cut it short (whatever was
        fetched completely is still stored, but nothing is marked removed)."""
        course_id = course.external_id
        if not _COURSE_ID_RE.match(course_id):  # never stored, but checked again before use
            raise ExternalServiceError("Google returned an invalid course id.")
        base = f"{CLASSROOM_API}/courses/{quote(course_id, safe='')}"

        work, work_complete = await self._collect(
            client.pages(
                base + "/courseWork", {"pageSize": 100}, deadline=deadline, clock=time.monotonic
            ),
            "courseWork",
        )
        if time.monotonic() >= deadline:
            return False
        submissions, _ = await self._collect(
            client.pages(
                base + "/courseWork/-/studentSubmissions",
                {"userId": "me", "pageSize": 100},
                deadline=deadline,
                clock=time.monotonic,
            ),
            "studentSubmissions",
        )
        submission_states: dict[str, str] = {}
        for sub in submissions:
            work_id, sub_state = sub.get("courseWorkId"), sub.get("state")
            if work_id and isinstance(sub_state, str):
                submission_states[str(work_id)] = sub_state

        work_records = [
            rec
            for rec in (self._coursework_record(w, course, submission_states, tz) for w in work)
            if rec is not None
        ]
        await self._upsert(ExternalRecordType.COURSEWORK, work_records, run, notify=True)
        if work_complete:
            await self._mark_removed(
                ExternalRecordType.COURSEWORK,
                course_id,
                {r.external_id for r in work_records},
                run,
            )
        if time.monotonic() >= deadline:
            return False

        cutoff = self.now() - timedelta(days=ANNOUNCEMENT_WINDOW_DAYS)
        announcements: list[_Rec] = []
        ann_complete = True
        pages = client.pages(
            base + "/announcements",
            {"pageSize": 50, "orderBy": "updateTime desc"},
            deadline=deadline,
            clock=time.monotonic,
        )
        try:
            async for page in pages:
                reached_cutoff = False
                for item in page.get("announcements") or []:
                    if not isinstance(item, dict):
                        continue
                    updated = _parse_time(item.get("updateTime"))
                    if updated is not None and updated < cutoff:
                        reached_cutoff = True
                        continue
                    rec = self._announcement_record(item, course)
                    if rec is not None:
                        announcements.append(rec)
                ann_complete = reached_cutoff or not page.get("nextPageToken")
                if reached_cutoff:
                    break
        finally:
            await _close(pages)
        await self._upsert(ExternalRecordType.ANNOUNCEMENT, announcements, run, notify=True)
        if ann_complete:
            await self._mark_removed(
                ExternalRecordType.ANNOUNCEMENT,
                course_id,
                {r.external_id for r in announcements},
                run,
                updated_since=cutoff,
            )
        # Announcements cut short by the deadline (not by max_pages): the course is not done.
        return ann_complete or time.monotonic() < deadline

    @staticmethod
    async def _collect(
        pages: AsyncIterator[dict[str, Any]], key: str
    ) -> tuple[list[dict[str, Any]], bool]:
        items: list[dict[str, Any]] = []
        complete = True
        try:
            async for page in pages:
                items += [i for i in page.get(key) or [] if isinstance(i, dict)]
                complete = not page.get("nextPageToken")
        finally:
            await _close(pages)
        return items, complete

    @staticmethod
    def _coursework_record(
        work: dict[str, Any], course: _Rec, submissions: dict[str, str], tz: ZoneInfo
    ) -> _Rec | None:
        work_id = work.get("id")
        if not work_id:
            return None
        due_at, has_time = due_from_classroom(work.get("dueDate"), work.get("dueTime"), tz)
        return _Rec(
            external_id=str(work_id),
            parent_external_id=course.external_id,
            title=_truncate(work.get("title"), MAX_TITLE_CHARS) or "(untitled assignment)",
            summary=_truncate(work.get("description"), MAX_DESCRIPTION_CHARS),
            url=work.get("alternateLink") or None,
            occurs_at=_parse_time(work.get("creationTime")),
            due_at=due_at,
            due_has_time=has_time,
            state=_truncate(work.get("state"), MAX_STATE_CHARS),
            data={
                "course_name": course.title,
                "submission_state": submissions.get(str(work_id)),
                "work_type": work.get("workType"),
                "max_points": _max_points(work.get("maxPoints")),
            },
            external_updated_at=_parse_time(work.get("updateTime")),
        )

    @staticmethod
    def _announcement_record(item: dict[str, Any], course: _Rec) -> _Rec | None:
        ann_id = item.get("id")
        if not ann_id:
            return None
        text = item.get("text") if isinstance(item.get("text"), str) else None
        return _Rec(
            external_id=str(ann_id),
            parent_external_id=course.external_id,
            title=_announcement_title(text),
            summary=_truncate(text, MAX_DESCRIPTION_CHARS),
            url=item.get("alternateLink") or None,
            occurs_at=_parse_time(item.get("creationTime")),
            state=_truncate(item.get("state"), MAX_STATE_CHARS),
            data={"course_name": course.title},
            external_updated_at=_parse_time(item.get("updateTime")),
        )

    async def _user_tz(self) -> ZoneInfo:
        profile = await self.session.scalar(
            select(UserProfile).where(UserProfile.user_id == self.user_id)
        )
        for name in (profile.timezone if profile else None, self.settings.default_timezone):
            if not name:
                continue
            try:
                return ZoneInfo(name)
            except (ZoneInfoNotFoundError, ValueError):
                continue
        return ZoneInfo("UTC")

    async def _upsert(
        self,
        record_type: ExternalRecordType,
        records: list[_Rec],
        run: _Run,
        *,
        notify: bool = False,
    ) -> None:
        """Insert or update a batch; existing rows are loaded once per batch."""
        unique: dict[str, _Rec] = {r.external_id: r for r in records}
        existing: dict[str, ExternalRecord] = {}
        ids = list(unique)
        for start in range(0, len(ids), _IN_CHUNK):
            rows = await self.session.scalars(
                select(ExternalRecord).where(
                    ExternalRecord.user_id == self.user_id,
                    ExternalRecord.source == SOURCE,
                    ExternalRecord.record_type == record_type,
                    ExternalRecord.external_id.in_(ids[start : start + _IN_CHUNK]),
                )
            )
            existing.update({row.external_id: row for row in rows})

        for external_id, rec in unique.items():
            digest = rec.content_hash()
            row = existing.get(external_id)
            run.seen += 1
            if row is None:
                row = ExternalRecord(
                    id=uuid.uuid4(),
                    user_id=self.user_id,
                    integration_id=run.integration_id,
                    source=SOURCE,
                    record_type=record_type,
                    external_id=external_id,
                    first_seen_at=run.run_at,
                    last_seen_at=run.run_at,
                )
                self._apply(row, rec, digest)
                self.session.add(row)
                run.upserted += 1
                if notify:
                    run.new_ids.append(row.id)
                continue
            row.last_seen_at = run.run_at
            row.integration_id = run.integration_id
            restored = row.removed_at is not None
            row.removed_at = None
            if row.content_hash != digest:
                self._apply(row, rec, digest)
                run.upserted += 1
                if notify:
                    run.changed_ids.append(row.id)
            elif restored:
                run.upserted += 1
        await self.session.flush()

    @staticmethod
    def _apply(row: ExternalRecord, rec: _Rec, digest: str) -> None:
        row.parent_external_id = rec.parent_external_id
        row.title = rec.title
        row.summary = rec.summary
        row.url = rec.url
        row.occurs_at = rec.occurs_at
        row.due_at = rec.due_at
        row.due_has_time = rec.due_has_time
        row.state = rec.state
        row.data = dict(rec.data)
        row.external_updated_at = rec.external_updated_at
        row.content_hash = digest

    async def _mark_removed(
        self,
        record_type: ExternalRecordType,
        parent_external_id: str | None,
        seen: set[str],
        run: _Run,
        *,
        updated_since: datetime | None = None,
    ) -> list[str]:
        """Flag stored, not-removed rows of the scope that were not returned. Returns their
        external ids."""
        query = select(ExternalRecord).where(
            ExternalRecord.user_id == self.user_id,
            ExternalRecord.source == SOURCE,
            ExternalRecord.record_type == record_type,
            ExternalRecord.removed_at.is_(None),
        )
        if parent_external_id is not None:
            query = query.where(ExternalRecord.parent_external_id == parent_external_id)
        if updated_since is not None:
            query = query.where(
                or_(
                    ExternalRecord.external_updated_at.is_(None),
                    ExternalRecord.external_updated_at >= updated_since.astimezone(UTC),
                )
            )
        gone: list[str] = []
        for row in await self.session.scalars(query):
            if row.external_id in seen:
                continue
            row.removed_at = run.run_at
            run.removed += 1
            gone.append(row.external_id)
        await self.session.flush()
        return gone

    # --- read queries (never call Google) -----------------------------------------------------

    def _base(self, record_type: ExternalRecordType) -> Any:
        return select(ExternalRecord).where(
            ExternalRecord.user_id == self.user_id,
            ExternalRecord.source == SOURCE,
            ExternalRecord.record_type == record_type,
        )

    async def courses(self, *, include_archived: bool = False) -> list[CourseItem]:
        """Active courses. ``include_archived`` also returns courses no longer returned as
        ACTIVE by Classroom (archived or left: marked removed by the sync)."""
        query = self._base(ExternalRecordType.COURSE)
        if not include_archived:
            query = query.where(ExternalRecord.removed_at.is_(None))
        rows: Iterable[ExternalRecord] = await self.session.scalars(
            query.order_by(ExternalRecord.title, ExternalRecord.external_id)
        )
        items: list[CourseItem] = []
        for row in rows:
            data = row.data or {}
            state = row.state
            if row.removed_at is not None and state == "ACTIVE":
                state = "ARCHIVED"
            items.append(
                CourseItem(
                    id=row.id,
                    external_id=row.external_id,
                    name=row.title,
                    section=data.get("section"),
                    description=row.summary,
                    room=data.get("room"),
                    state=state,
                    url=row.url,
                )
            )
        return items

    async def assignments(
        self,
        *,
        status: AssignmentFilter = "all",
        course_external_id: str | None = None,
        due_before: datetime | None = None,
        due_after: datetime | None = None,
        limit: int = 100,
    ) -> list[AssignmentItem]:
        """Ordered by due_at (nulls last)."""
        query = self._base(ExternalRecordType.COURSEWORK).where(ExternalRecord.removed_at.is_(None))
        if course_external_id is not None:
            query = query.where(ExternalRecord.parent_external_id == course_external_id)
        if due_before is not None:
            query = query.where(ExternalRecord.due_at < ensure_aware(due_before).astimezone(UTC))
        if due_after is not None:
            query = query.where(ExternalRecord.due_at >= ensure_aware(due_after).astimezone(UTC))
        query = query.order_by(
            ExternalRecord.due_at.is_(None),
            ExternalRecord.due_at,
            ExternalRecord.title,
            ExternalRecord.external_id,
        )
        now = ensure_aware(self.now())
        items: list[AssignmentItem] = []
        for row in await self.session.scalars(query):
            data = row.data or {}
            due_at = ensure_aware(row.due_at) if row.due_at is not None else None
            submission_state = data.get("submission_state")
            state = assignment_state(due_at, submission_state, now)
            if status != "all" and state != status:
                continue
            items.append(
                AssignmentItem(
                    id=row.id,
                    external_id=row.external_id,
                    course_external_id=row.parent_external_id or "",
                    course_name=data.get("course_name"),
                    title=row.title,
                    description=row.summary,
                    due_at=due_at,
                    due_has_time=row.due_has_time,
                    state=state,
                    submission_state=submission_state,
                    work_type=data.get("work_type"),
                    max_points=data.get("max_points"),
                    url=row.url,
                    external_updated_at=(
                        ensure_aware(row.external_updated_at) if row.external_updated_at else None
                    ),
                )
            )
            if len(items) >= limit:
                break
        return items

    async def announcements(
        self,
        *,
        since: datetime | None = None,
        course_external_id: str | None = None,
        limit: int = 50,
    ) -> list[AnnouncementItem]:
        """Newest first. ``is_new`` = first_seen_at within the last sync of "classroom"."""
        query = self._base(ExternalRecordType.ANNOUNCEMENT).where(
            ExternalRecord.removed_at.is_(None)
        )
        if course_external_id is not None:
            query = query.where(ExternalRecord.parent_external_id == course_external_id)
        if since is not None:
            query = query.where(ExternalRecord.occurs_at >= ensure_aware(since).astimezone(UTC))
        query = query.order_by(
            ExternalRecord.occurs_at.is_(None),
            ExternalRecord.occurs_at.desc(),
            ExternalRecord.external_id,
        ).limit(limit)
        window = await self._last_success_window()
        items: list[AnnouncementItem] = []
        for row in await self.session.scalars(query):
            first_seen = ensure_aware(row.first_seen_at)
            is_new = window is not None and window[0] <= first_seen <= window[1]
            items.append(
                AnnouncementItem(
                    id=row.id,
                    external_id=row.external_id,
                    course_external_id=row.parent_external_id or "",
                    course_name=(row.data or {}).get("course_name"),
                    text=row.summary or row.title,
                    url=row.url,
                    created_at=ensure_aware(row.occurs_at) if row.occurs_at else None,
                    external_updated_at=(
                        ensure_aware(row.external_updated_at) if row.external_updated_at else None
                    ),
                    is_new=is_new,
                )
            )
        return items

    async def _last_success_window(self) -> tuple[datetime, datetime] | None:
        """[start, end] of the most recent successful "classroom" sync run.

        A run stamps every row it inserts with ``first_seen_at = run start`` (the state's
        ``last_attempt_at`` when its lease was taken). When the latest attempt is that
        success (last_attempt_at <= last_success_at), the window is exactly
        [last_attempt_at, last_success_at]. When a later attempt overwrote last_attempt_at
        (it failed or is still running), the success's start is no longer stored, so the
        window is approximated as the lease length before last_success_at (a run cannot
        outlive its lease); rows inserted by the later attempt fall after last_success_at
        and are excluded."""
        state = await self.session.scalar(
            select(IntegrationSyncState)
            .where(
                IntegrationSyncState.user_id == self.user_id,
                IntegrationSyncState.resource == RESOURCE,
            )
            .order_by(IntegrationSyncState.last_success_at.desc())
            .limit(1)
        )
        if state is None or state.last_success_at is None:
            return None
        success = ensure_aware(state.last_success_at)
        attempt = ensure_aware(state.last_attempt_at) if state.last_attempt_at else None
        if attempt is not None and attempt <= success:
            return attempt, success
        return success - timedelta(seconds=DEFAULT_LEASE_SECONDS), success

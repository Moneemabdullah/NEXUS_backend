"""Automation handlers of ``morning_briefing``, ``evening_checkin`` and ``daily_report``.

Each handler works on one user and one local day (``ctx.run_key``, else today) and is
idempotent: the notification dedupe keys ``briefing:morning:<date>``, ``checkin:<date>`` and
``report:<date>`` make a second run (another tick, a manual run with ``force``) return the
existing message instead of sending again; the report row is an upsert.

Before sending, a handler honours, unless ``ctx.force`` (an owner-triggered run):

* the lateness rule (PLAN6 E.1): a briefing or check-in more than 180 min late is
  ``skipped/missed`` (the briefing still regenerates the plan); the check-in is also missed
  after 02:00 the next day; the report goes to Telegram only when at most 120 min late;
* quiet hours: ``skipped/quiet_hours`` with ``retry_after_seconds`` = time to their end;
* the proactive cap ``max_proactive_per_day``: ``skipped/proactive_cap``.

Delivery goes through ``NotificationService`` only. After a SENT message, it is appended to
the Telegram conversation (``proactive.inject``) so natural-language replies have context.

Monitoring changes folded into a morning briefing are listed in its payload (``change_ids``)
and marked ``digested`` once that notification is SENT: right after ``notify``, when a re-run
finds it (``_finish_existing``), or, for a briefing delivered later by
``NotificationService.deliver_due``, at the start of the next morning job (``settle_digests``).
A briefing that is never sent marks nothing, so its changes come back in the next one.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.provider import LLMProvider
from app.briefings.checkin import CheckinMessage, build_checkin
from app.briefings.common import (
    day_bounds,
    in_quiet_hours,
    load_planning_prefs,
    proactive_count,
    seconds_until_quiet_end,
    user_zone,
)
from app.briefings.morning import MorningBriefing, build_morning, regenerate_plan
from app.briefings.proactive import inject, inject_pending, ref_payload
from app.briefings.render import (
    briefing_title,
    checkin_title,
    render_checkin,
    render_morning,
    render_report,
    report_title,
)
from app.briefings.report import generate_report
from app.core.logging import get_logger
from app.domain.contracts import JobContext, JobResult, PlanningPrefs
from app.models import (
    ChangeNotifyStatus,
    ExternalChange,
    Notification,
    NotificationStatus,
    NotificationType,
)
from app.notifications.service import NotificationDraft, NotificationService
from app.telegram.api import InlineKeyboard

logger = get_logger(__name__)

BRIEFING_MAX_LATE = timedelta(minutes=180)
CHECKIN_MAX_LATE = timedelta(minutes=180)
CHECKIN_CUTOFF = time(2, 0)  # next local day
REPORT_TELEGRAM_MAX_LATE = timedelta(minutes=120)
MORNING_KEY_PREFIX = "briefing:morning:"
# Sent morning briefings whose folded-in changes are (re)marked digested by the next run.
DIGEST_SETTLE_WINDOW = timedelta(days=7)
MAX_CHANGE_IDS = 50


def morning_payload(briefing: MorningBriefing, keyboard: InlineKeyboard) -> dict[str, Any]:
    """Notification payload of a briefing (also for the manual /briefing command)."""
    return {
        "proactive": True,
        "kind": "morning_briefing",
        "date": briefing.day.isoformat(),
        "timezone": briefing.timezone,
        "refs": ref_payload(briefing.refs),
        "ref_titles": briefing.ref_titles(),
        "change_ids": [str(c.id) for c in briefing.changes][:MAX_CHANGE_IDS],
        "reply_markup": keyboard,
    }


def change_ids_of(row: Notification) -> list[uuid.UUID]:
    """The monitoring change ids folded into a briefing (malformed entries dropped)."""
    raw = (row.payload or {}).get("change_ids")
    if not isinstance(raw, list):
        return []
    ids: list[uuid.UUID] = []
    for value in raw[:MAX_CHANGE_IDS]:
        try:
            ids.append(uuid.UUID(str(value)))
        except ValueError:
            continue
    return ids


async def digest_changes(session: AsyncSession, row: Notification) -> None:
    """Mark the changes of a SENT morning briefing ``digested`` (only still PENDING or
    SUPPRESSED rows of its owner). Idempotent; commits when something may have changed."""
    if row.status is not NotificationStatus.SENT:
        return
    if not (row.dedupe_key or "").startswith(MORNING_KEY_PREFIX):
        return
    ids = change_ids_of(row)
    if not ids:
        return
    await session.execute(
        update(ExternalChange)
        .where(
            ExternalChange.user_id == row.user_id,
            ExternalChange.id.in_(ids),
            ExternalChange.notify_status.in_(
                (ChangeNotifyStatus.PENDING, ChangeNotifyStatus.SUPPRESSED)
            ),
        )
        .values(notify_status=ChangeNotifyStatus.DIGESTED, notification_id=row.id)
        .execution_options(synchronize_session=False)
    )
    await session.commit()


async def settle_digests(session: AsyncSession, user_id: uuid.UUID, *, now: datetime) -> None:
    """Mark the changes of recent morning briefings delivered after their job ended (a QUEUED
    row sent later by ``deliver_due``), so they are not repeated in the next briefing."""
    rows = await session.scalars(
        select(Notification)
        .where(
            Notification.user_id == user_id,
            Notification.notification_type == NotificationType.BRIEFING,
            Notification.status == NotificationStatus.SENT,
            Notification.dedupe_key.like(f"{MORNING_KEY_PREFIX}%"),
            Notification.sent_at >= now - DIGEST_SETTLE_WINDOW,
        )
        .order_by(Notification.sent_at, Notification.id)
        .limit(10)
    )
    for row in list(rows.all()):
        await digest_changes(session, row)


def checkin_payload(message: CheckinMessage, keyboard: InlineKeyboard) -> dict[str, Any]:
    return {
        "proactive": True,
        "kind": "evening_checkin",
        "date": message.day.isoformat(),
        "timezone": message.timezone,
        "refs": ref_payload(message.refs),
        "ref_titles": message.ref_titles(),
        "reply_markup": keyboard,
    }


def _day(ctx: JobContext, today: date) -> date:
    if ctx.run_key:
        try:
            return date.fromisoformat(ctx.run_key)
        except ValueError:
            logger.warning("briefing_job_bad_run_key")
    return today


def _late(ctx: JobContext, now: datetime) -> timedelta:
    return now - ctx.scheduled_for if ctx.scheduled_for is not None else timedelta(0)


def _provider(ctx: JobContext) -> LLMProvider | None:
    settings = ctx.settings
    if not settings.briefing_ai_summary or settings.groq_api_key is None:
        return None
    from app.ai.groq_provider import GroqProvider

    return GroqProvider(settings)


def _sent_result(row: Notification, items: int, **details: int | str | bool) -> JobResult:
    match row.status:
        case NotificationStatus.SENT:
            return JobResult("succeeded", items=items, details={"sent": True, **details})
        case NotificationStatus.FAILED:
            code = (row.error_summary or "delivery_failed").split(":", 1)[0]
            return JobResult("failed", items=items, error_code=code[:64], details=details)
        case NotificationStatus.UNKNOWN:
            return JobResult("partial", items=items, error_code="delivery_unknown", details=details)
        case _:  # QUEUED for a retry by deliver_due
            return JobResult("partial", items=items, error_code="delivery_queued", details=details)


async def _gate(
    ctx: JobContext, prefs: PlanningPrefs, local_now: datetime, start: datetime, end: datetime
) -> JobResult | None:
    """Quiet hours and the proactive cap (skipped when ``ctx.force``)."""
    if ctx.force:
        return None
    if in_quiet_hours(local_now.time(), prefs.quiet_hours_start, prefs.quiet_hours_end):
        return JobResult(
            "skipped",
            error_code="quiet_hours",
            retry_after_seconds=seconds_until_quiet_end(local_now, prefs.quiet_hours_end),
        )
    if await proactive_count(ctx.session, ctx.user_id, start, end) >= prefs.max_proactive_per_day:
        return JobResult("skipped", error_code="proactive_cap")
    return None


async def _existing(ctx: JobContext, key: str) -> Notification | None:
    return await ctx.session.scalar(
        select(Notification).where(
            Notification.user_id == ctx.user_id, Notification.dedupe_key == key
        )
    )


async def _finish_existing(ctx: JobContext, row: Notification, now: datetime) -> JobResult:
    """A second run for the same day: deliver a still-queued row, inject a sent one."""
    service = NotificationService(ctx.session, ctx.settings, ctx.bot, now=ctx.now)
    if row.status is NotificationStatus.QUEUED:
        row = await service.deliver(row)
    if row.status is NotificationStatus.SENT:
        await digest_changes(ctx.session, row)
        await inject(ctx.session, ctx.settings, row, now=now)
    result = _sent_result(row, 0, already_exists=True)
    return (
        result
        if result.status != "succeeded"
        else JobResult("skipped", error_code="already_sent", details={"already_exists": True})
    )


async def run_morning(ctx: JobContext) -> JobResult:
    """Build and send the morning briefing for ``ctx.run_key`` (local date); dedupe
    ``briefing:morning:<date>``."""
    session, settings, user_id = ctx.session, ctx.settings, ctx.user_id
    now = ctx.now()
    _tz, zone = await user_zone(session, settings, user_id)
    local_now = now.astimezone(zone)
    day = _day(ctx, local_now.date())
    start, end = day_bounds(day, zone)
    prefs = await load_planning_prefs(session, settings, user_id)
    await inject_pending(session, settings, user_id, now=now)
    await settle_digests(session, user_id, now=now)

    key = f"{MORNING_KEY_PREFIX}{day.isoformat()}"
    if (existing := await _existing(ctx, key)) is not None:
        return await _finish_existing(ctx, existing, now)
    if not ctx.force and not prefs.morning_briefing_enabled:
        return JobResult("skipped", error_code="disabled")
    service = NotificationService(session, settings, ctx.bot, now=ctx.now)
    missed = not ctx.force and _late(ctx, now) > BRIEFING_MAX_LATE
    linked = await service.is_linked(user_id)
    gate = None if missed or not linked else await _gate(ctx, prefs, local_now, start, end)
    if missed or not linked or gate is not None:
        # Nothing is sent, but the plan is still regenerated (PLAN6 E.1).
        await regenerate_plan(session, settings, user_id, day, now=now)
        await session.commit()
        if missed:
            return JobResult("skipped", error_code="missed")
        if not linked:
            return JobResult("skipped", error_code="telegram_not_linked")
        assert gate is not None
        return gate

    provider = _provider(ctx)
    try:
        briefing = await build_morning(session, settings, user_id, day, now=now, provider=provider)
    finally:
        if provider is not None:
            await provider.aclose()
    body, keyboard = render_morning(briefing)
    draft = NotificationDraft(
        user_id=user_id,
        notification_type=NotificationType.BRIEFING,
        title=briefing_title(briefing),
        message=body,
        payload=morning_payload(briefing, keyboard),
        dedupe_key=key,
    )
    row = await service.notify(draft)  # commits the plan regeneration with the row
    await digest_changes(session, row)
    if row.status is NotificationStatus.SENT:
        await inject(session, settings, row, now=now)
    return _sent_result(
        row,
        len(briefing.refs),
        blocks=len(briefing.blocks),
        tasks=len(briefing.tasks),
        notes=len(briefing.notes),
        focus_note=briefing.focus is not None,
    )


async def run_checkin(ctx: JobContext) -> JobResult:
    """Send the evening check-in when there are items; dedupe ``checkin:<date>``."""
    session, settings, user_id = ctx.session, ctx.settings, ctx.user_id
    now = ctx.now()
    _tz, zone = await user_zone(session, settings, user_id)
    local_now = now.astimezone(zone)
    day = _day(ctx, local_now.date())
    start, end = day_bounds(day, zone)
    prefs = await load_planning_prefs(session, settings, user_id)
    await inject_pending(session, settings, user_id, now=now)

    key = f"checkin:{day.isoformat()}"
    if (existing := await _existing(ctx, key)) is not None:
        return await _finish_existing(ctx, existing, now)
    if not ctx.force:
        if not prefs.evening_checkin_enabled:
            return JobResult("skipped", error_code="disabled")
        cutoff = datetime.combine(day + timedelta(days=1), CHECKIN_CUTOFF, tzinfo=zone)
        if _late(ctx, now) > CHECKIN_MAX_LATE or local_now >= cutoff:
            return JobResult("skipped", error_code="missed")
    message = await build_checkin(session, settings, user_id, day, now=now)
    if not message.items and prefs.checkin_only_when_items:
        return JobResult("skipped", error_code="no_items")
    service = NotificationService(session, settings, ctx.bot, now=ctx.now)
    if not await service.is_linked(user_id):
        return JobResult("skipped", error_code="telegram_not_linked")
    if (gate := await _gate(ctx, prefs, local_now, start, end)) is not None:
        return gate
    body, keyboard = render_checkin(message)
    draft = NotificationDraft(
        user_id=user_id,
        notification_type=NotificationType.CHECK_IN,
        title=checkin_title(message),
        message=body,
        payload=checkin_payload(message, keyboard),
        dedupe_key=key,
    )
    row = await service.notify(draft)
    if row.status is NotificationStatus.SENT:
        await inject(session, settings, row, now=now)
    return _sent_result(row, len(message.items))


async def run_report(ctx: JobContext) -> JobResult:
    """Generate (upsert) the daily report; send it only if the user enabled it."""
    session, settings, user_id = ctx.session, ctx.settings, ctx.user_id
    now = ctx.now()
    _tz, zone = await user_zone(session, settings, user_id)
    local_now = now.astimezone(zone)
    day = _day(ctx, local_now.date())
    start, end = day_bounds(local_now.date(), zone)
    prefs = await load_planning_prefs(session, settings, user_id)
    report = await generate_report(session, settings, user_id, day, now=now, commit=True)
    details: dict[str, int | str | bool] = {
        "revision": report.revision,
        "final": report.status.value == "final",
    }
    if not prefs.daily_report_telegram:
        return JobResult("succeeded", items=1, details=details)
    if not ctx.force and _late(ctx, now) > REPORT_TELEGRAM_MAX_LATE:
        return JobResult("succeeded", items=1, details={**details, "telegram": "too_late"})
    service = NotificationService(session, settings, ctx.bot, now=ctx.now)
    if not await service.is_linked(user_id):
        return JobResult("succeeded", items=1, details={**details, "telegram": "not_linked"})
    if (gate := await _gate(ctx, prefs, local_now, start, end)) is not None:
        return JobResult(
            "succeeded",
            items=1,
            details={**details, "telegram": gate.error_code or "skipped"},
        )
    report_id = report.id
    draft = NotificationDraft(
        user_id=user_id,
        notification_type=NotificationType.DAILY_REPORT,
        title=report_title(report),
        message=render_report(report),
        payload={
            "proactive": True,
            "kind": "daily_report",
            "date": day.isoformat(),
            "timezone": report.timezone,
            "refs": [],
            "report_id": str(report_id),
        },
        dedupe_key=f"report:{day.isoformat()}",
    )
    row = await service.notify(draft)
    from app.models import DailyReport

    stored = await session.get(DailyReport, report_id)
    if stored is not None and stored.notification_id != row.id:
        stored.notification_id = row.id
        await session.commit()
    if row.status is NotificationStatus.SENT:
        await inject(session, settings, row, now=now)
    result = _sent_result(row, 1, **details)
    if result.status == "failed":
        # The report itself is stored; only Telegram failed.
        return JobResult("partial", items=1, error_code=result.error_code, details=details)
    return result

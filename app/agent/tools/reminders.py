"""Reminder tools: set, list, update, cancel, and the per-kind reminder preferences.

Every result states how the reminder will actually be delivered (``delivery``, verbatim,
plus ``delivery_note``): ``telegram_scheduled``, ``automation_not_configured``,
``in_app_only`` or ``google_popup``. A reminder that was sent was accepted by Telegram; that
never means it was read. Results carry no target titles (they may come from documents);
``title`` is the reminder's own user-given text.
"""

import uuid
from datetime import date, datetime, time, timedelta
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.agent.tools.base import PermissionLevel, ToolContext, ToolError, ToolSpec
from app.domain.contracts import ReminderSpec, TargetRef
from app.models import ReminderKind, ReminderOrigin, ReminderStatus, ReminderTargetType
from app.models.reminders import MAX_REMINDER_OFFSET_MINUTES, MAX_REMINDER_OFFSETS
from app.reminders.service import (
    DELIVERY_NOTES,
    PreferenceView,
    ReminderError,
    ReminderService,
)
from app.reminders.timing import local_to_utc, resolve_local

MAX_LIST = 20
_VIEW_KEYS = (
    "id",
    "target_type",
    "target_id",
    "occurrence_date",
    "kind",
    "title",
    "offset_minutes",
    "remind_at",
    "remind_at_local",
    "status",
    "delivery_status",
    "last_error",
)


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _service(ctx: ToolContext) -> ReminderService:
    return ReminderService(ctx.session, ctx.settings, ctx.user_id, now=ctx.now)


def _plain(value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    if hasattr(value, "value") and isinstance(value.value, str):  # StrEnum
        return value.value
    return value


def _tool_view(view: dict[str, Any]) -> dict[str, Any]:
    out = {key: _plain(view[key]) for key in _VIEW_KEYS}
    if view.get("duplicate"):
        out["duplicate"] = True
    return out


def _delivery(label: str, delay: int | None) -> dict[str, Any]:
    return {
        "delivery": label,
        "expected_delay_minutes": delay,
        "delivery_note": DELIVERY_NOTES.get(label, ""),
    }


def _tool_error(exc: ReminderError) -> ToolError:
    return ToolError(f"{exc.message} ({exc.code})")


# --- set_reminder ----------------------------------------------------------------------------


class SetReminderArgs(_Args):
    target_type: ReminderTargetType = Field(
        description="task, schedule_item, class_slot, calendar_event, or custom (no target)."
    )
    target_id: uuid.UUID | None = Field(
        default=None, description="Id of the task/schedule item/class slot/event; null for custom."
    )
    occurrence_date: date | None = Field(
        default=None, description="For class_slot: the local date of that class meeting."
    )
    offsets_minutes: list[int] | None = Field(
        default=None,
        max_length=MAX_REMINDER_OFFSETS,
        description=(
            "Minutes before the item (e.g. [4320, 1440, 120] = 3 days, 1 day, 2 hours). Whole "
            "days snap to the user's reminder hour (09:00 by default). Omit to use the user's "
            "defaults for this kind."
        ),
    )
    remind_at_local: datetime | None = Field(
        default=None,
        description="Absolute time instead of offsets, local wall time 'YYYY-MM-DDTHH:MM'.",
    )
    title: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="What to remind about, in the user's words (required for custom).",
    )
    recurrence_rule: str | None = Field(
        default=None,
        max_length=200,
        description="Custom reminders only: FREQ=DAILY|WEEKLY with INTERVAL, BYDAY, UNTIL.",
    )
    kind: ReminderKind | None = Field(
        default=None, description="Normally omitted: inferred from the target."
    )

    @model_validator(mode="after")
    def _checks(self) -> Self:
        if self.offsets_minutes and self.remind_at_local is not None:
            raise ValueError("give offsets_minutes or remind_at_local, not both")
        for value in self.offsets_minutes or []:
            if not 0 <= value <= MAX_REMINDER_OFFSET_MINUTES:
                raise ValueError(f"offsets must be 0..{MAX_REMINDER_OFFSET_MINUTES} minutes")
        return self


async def set_reminder(ctx: ToolContext, args: SetReminderArgs) -> dict[str, Any]:
    service = _service(ctx)
    tz = await service.timezone()
    target = TargetRef(args.target_type, args.target_id, args.occurrence_date)
    try:
        resolved = await service.resolve_target(target)
        outcome = await service.create(
            ReminderSpec(
                target=target,
                kind=args.kind or resolved.kind,
                offsets_minutes=tuple(args.offsets_minutes or ()),
                remind_at=resolve_local(args.remind_at_local, tz)
                if args.remind_at_local is not None
                else None,
                title=args.title,
                recurrence_rule=args.recurrence_rule,
                origin=ReminderOrigin.AGENT,
            )
        )
    except ReminderError as exc:
        raise _tool_error(exc) from None
    views = await service.describe(
        outcome.reminders,
        duplicates=frozenset(outcome.duplicates),
        delivery=(outcome.delivery, outcome.expected_delay_minutes),
    )
    created_offsets = {r.offset_minutes for r in outcome.reminders}
    skipped = sorted(
        (o for o in (args.offsets_minutes or ()) if o not in created_offsets), reverse=True
    )
    result: dict[str, Any] = {
        "reminders": [_tool_view(v) for v in views],
        "created_count": len(outcome.reminders) - len(outcome.duplicates),
        "duplicate_count": len(outcome.duplicates),
        "timezone": tz.key,
        **_delivery(outcome.delivery, outcome.expected_delay_minutes),
    }
    if skipped:
        result["skipped_offsets_in_past"] = skipped
    return result


# --- list_reminders --------------------------------------------------------------------------


class ListRemindersArgs(_Args):
    status: ReminderStatus | None = None
    from_date: date | None = Field(
        default=None, description="Local date; defaults to today when no status is given."
    )
    to_date: date | None = Field(default=None, description="Local date, inclusive.")
    target_id: uuid.UUID | None = None
    limit: int = Field(default=10, ge=1, le=MAX_LIST)


async def list_reminders(ctx: ToolContext, args: ListRemindersArgs) -> dict[str, Any]:
    service = _service(ctx)
    tz = await service.timezone()
    start_day = args.from_date
    if start_day is None and args.status is None and args.target_id is None:
        start_day = service.now().astimezone(tz).date()
    start = local_to_utc(start_day, time(0, 0), tz) if start_day is not None else None
    end = (
        local_to_utc(args.to_date + timedelta(days=1), time(0, 0), tz)
        if args.to_date is not None
        else None
    )
    rows, total = await service.list_reminders(
        status=args.status, start=start, end=end, target_id=args.target_id, limit=args.limit
    )
    label, delay = await service.delivery_label()
    views = await service.describe(rows, delivery=(label, delay))
    return {
        "count": total,
        "items": [_tool_view(v) for v in views],
        "timezone": tz.key,
        **_delivery(label, delay),
    }


# --- update_reminder -------------------------------------------------------------------------


class UpdateReminderArgs(_Args):
    reminder_id: uuid.UUID
    offset_minutes: int | None = Field(default=None, ge=0, le=MAX_REMINDER_OFFSET_MINUTES)
    remind_at_local: datetime | None = Field(
        default=None, description="Local wall time 'YYYY-MM-DDTHH:MM'."
    )

    @model_validator(mode="after")
    def _one(self) -> Self:
        if (self.offset_minutes is None) == (self.remind_at_local is None):
            raise ValueError("give exactly one of offset_minutes or remind_at_local")
        return self


async def update_reminder(ctx: ToolContext, args: UpdateReminderArgs) -> dict[str, Any]:
    service = _service(ctx)
    tz = await service.timezone()
    try:
        row = await service.update(
            args.reminder_id,
            offset_minutes=args.offset_minutes,
            remind_at=resolve_local(args.remind_at_local, tz)
            if args.remind_at_local is not None
            else None,
        )
    except ReminderError as exc:
        raise _tool_error(exc) from None
    label, delay = await service.delivery_label()
    (view,) = await service.describe([row], delivery=(label, delay))
    return {"updated": True, "reminder": _tool_view(view), **_delivery(label, delay)}


# --- cancel_reminder -------------------------------------------------------------------------


class CancelReminderArgs(_Args):
    reminder_id: uuid.UUID | None = None
    target_id: uuid.UUID | None = Field(
        default=None, description="Cancel the reminders of this item instead (needs all=true)."
    )
    all: bool = False

    @model_validator(mode="after")
    def _one(self) -> Self:
        if (self.reminder_id is None) == (self.target_id is None):
            raise ValueError("give reminder_id, or target_id with all=true")
        if self.target_id is not None and not self.all:
            raise ValueError("cancelling by target_id needs all=true")
        return self


async def cancel_reminder(ctx: ToolContext, args: CancelReminderArgs) -> dict[str, Any]:
    service = _service(ctx)
    note = "Reminders already handed to Telegram cannot be recalled."
    if args.reminder_id is not None:
        try:
            row = await service.cancel(args.reminder_id)
        except ReminderError as exc:
            raise _tool_error(exc) from None
        (view,) = await service.describe([row])
        return {
            "cancelled": row.status is ReminderStatus.CANCELLED,
            "reminder": _tool_view(view),
            "note": note,
        }
    assert args.target_id is not None
    count = await service.cancel_matching(args.target_id)
    return {"cancelled_count": count, "note": note}


# --- preferences -----------------------------------------------------------------------------


class NoArgs(_Args):
    pass


def _pref_dict(view: PreferenceView) -> dict[str, Any]:
    return {
        "kind": view.kind.value,
        "offsets_minutes": list(view.offsets_minutes),
        "enabled": view.enabled,
        "day_offset_time": view.day_offset_time.strftime("%H:%M"),
        "is_default": view.is_default,
        "auto_created": view.auto_created,
    }


async def get_reminder_preferences(ctx: ToolContext, args: NoArgs) -> dict[str, Any]:
    del args
    views = await _service(ctx).preferences()
    return {"preferences": [_pref_dict(v) for v in views]}


class SetReminderPreferencesArgs(_Args):
    kind: ReminderKind
    offsets_minutes: list[int] = Field(max_length=MAX_REMINDER_OFFSETS)
    enabled: bool = True
    day_offset_time: time | None = Field(
        default=None, description="Local 'HH:MM' that whole-day offsets snap to."
    )


async def set_reminder_preferences(
    ctx: ToolContext, args: SetReminderPreferencesArgs
) -> dict[str, Any]:
    try:
        view = await _service(ctx).set_preference(
            args.kind,
            offsets_minutes=args.offsets_minutes,
            enabled=args.enabled,
            day_offset_time=args.day_offset_time,
        )
    except ReminderError as exc:
        raise _tool_error(exc) from None
    return {
        "preference": _pref_dict(view),
        "note": "Applies to reminders created from now on; existing reminders are unchanged.",
    }


TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="set_reminder",
        description=(
            "Set reminders for a task (before its due time), schedule item, class meeting or "
            "calendar event, or a custom reminder at a time. Idempotent: the same request "
            "returns the existing reminder with duplicate=true. Tell the user the local "
            "reminder times and state `delivery` exactly as returned (with delivery_note)."
        ),
        args_model=SetReminderArgs,
        handler=set_reminder,
        permission=PermissionLevel.WRITE,
        access="write",
        returns_untrusted=True,
        action_label="Set a reminder",
    ),
    ToolSpec(
        name="list_reminders",
        description=(
            "List the user's reminders with status. sent_to_telegram means Telegram accepted "
            "the message, not that it was read."
        ),
        args_model=ListRemindersArgs,
        handler=list_reminders,
        permission=PermissionLevel.READ,
        access="read",
        returns_untrusted=True,
        action_label="List your reminders",
    ),
    ToolSpec(
        name="update_reminder",
        description="Move a scheduled reminder to another offset or local time.",
        args_model=UpdateReminderArgs,
        handler=update_reminder,
        permission=PermissionLevel.WRITE,
        access="write",
        returns_untrusted=True,
        action_label="Change a reminder",
    ),
    ToolSpec(
        name="cancel_reminder",
        description=(
            "Cancel a scheduled reminder, or all scheduled reminders of one item "
            "(target_id with all=true). Reminders already sent cannot be recalled."
        ),
        args_model=CancelReminderArgs,
        handler=cancel_reminder,
        permission=PermissionLevel.WRITE,
        access="write",
        returns_untrusted=True,
        action_label="Cancel a reminder",
    ),
    ToolSpec(
        name="get_reminder_preferences",
        description="The user's default reminder offsets per kind (exam, assignment, ...).",
        args_model=NoArgs,
        handler=get_reminder_preferences,
        permission=PermissionLevel.READ,
        access="read",
        action_label="Read your reminder preferences",
    ),
    ToolSpec(
        name="set_reminder_preferences",
        description=(
            "Set the default reminder offsets for one kind (minutes before; whole days snap "
            "to day_offset_time). enabled=false turns automatic reminders off for that kind."
        ),
        args_model=SetReminderPreferencesArgs,
        handler=set_reminder_preferences,
        permission=PermissionLevel.WRITE,
        access="write",
        action_label="Change your reminder preferences",
    ),
)

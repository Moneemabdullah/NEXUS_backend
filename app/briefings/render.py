"""Telegram rendering of the briefing, check-in and report (HTML, <= 4096 characters).

Every piece of dynamic text (task titles, event titles, email senders and subjects, notes,
the AI focus note) goes through ``escape``; only the fixed tags below are produced here.
Messages are cut at whole lines, so a tag is never split.
"""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from app.briefings.checkin import (
    ACTION_ALL,
    ACTION_DONE,
    ACTION_PARTIAL,
    ACTION_TOMORROW,
    CHECKIN_PREFIX,
    CheckinMessage,
)
from app.briefings.common import date_key
from app.briefings.morning import BriefingEntry, MorningBriefing
from app.briefings.proactive import plain_text
from app.domain.contracts import ReportContent
from app.integrations.context.deadlines import safe_zone
from app.integrations.types import WeatherReport
from app.models import DailyReport
from app.telegram.api import InlineKeyboard
from app.telegram.formatting import MAX_MESSAGE_LENGTH, bold, escape, italic

__all__ = [
    "briefing_title",
    "checkin_title",
    "plain_text",
    "render_checkin",
    "render_morning",
    "render_report",
    "report_title",
]

# Room for the bold title the Telegram channel adds above the body.
TITLE_ROOM = 120
BODY_LIMIT = MAX_MESSAGE_LENGTH - TITLE_ROOM
PLAN_OK_PREFIX = "pl:ok:"
TODAY_CALLBACK = "n:today"
BUTTON_TITLE = 18

STATE_ICONS = {
    "done": "✅",
    "partial": "½",
    "skipped": "✖",
    "moved": "➡",
    "cancelled": "✖",
    "in_progress": "▶",
}


def _fit(lines: list[str], limit: int = BODY_LIMIT) -> str:
    """Join whole lines up to ``limit`` characters, then an ellipsis line."""
    out: list[str] = []
    size = 0
    for line in lines:
        if size + len(line) + 1 > limit - 2:
            out.append("…")
            break
        out.append(line)
        size += len(line) + 1
    while out and not out[-1]:
        out.pop()
    return "\n".join(out)


def _hm(value: datetime, zone: ZoneInfo) -> str:
    return value.astimezone(zone).strftime("%H:%M")


def _when(value: datetime, zone: ZoneInfo, today: date) -> str:
    local = value.astimezone(zone)
    if local.date() == today:
        return f"today {local:%H:%M}"
    if (local.date() - today).days == 1:
        return f"tomorrow {local:%H:%M}"
    return f"{local:%a %d %b %H:%M}"


def _weather_line(report: WeatherReport, day: date) -> str | None:
    forecast = next((d for d in report.daily if d.date == day), None)
    parts: list[str] = []
    condition = (forecast.condition if forecast else None) or (
        report.current.condition if report.current else None
    )
    if condition:
        parts.append(condition)
    if (
        forecast
        and forecast.temperature_min_c is not None
        and forecast.temperature_max_c is not None
    ):
        parts.append(f"{forecast.temperature_min_c:.0f}-{forecast.temperature_max_c:.0f}°C")
    elif report.current and report.current.temperature_c is not None:
        parts.append(f"{report.current.temperature_c:.0f}°C")
    if forecast and forecast.precipitation_probability_max is not None:
        parts.append(f"rain {forecast.precipitation_probability_max}%")
    if not parts:
        return None
    stale = " (may be out of date)" if report.stale else ""
    return f"🌤 {escape(report.location.name)}: {escape(', '.join(parts))}{stale}"


def _entry_line(entry: BriefingEntry, zone: ZoneInfo) -> str:
    if entry.starts_at is None:
        when = "all day"
    elif entry.ends_at is not None:
        when = f"{_hm(entry.starts_at, zone)}-{_hm(entry.ends_at, zone)}"
    else:
        when = _hm(entry.starts_at, zone)
    where = f" ({escape(entry.location)})" if entry.location else ""
    label = "" if entry.label in ("Event", "Lecture") else f"{escape(entry.label)}: "
    return f"• {escape(when)} {label}{escape(entry.title)}{where}"


def briefing_title(b: MorningBriefing) -> str:
    return f"☀️ Good morning — {b.day:%A %d %B}"


def render_morning(b: MorningBriefing) -> tuple[str, InlineKeyboard]:
    """The briefing body (the title is sent separately) and its keyboard."""
    zone = safe_zone(b.timezone, "UTC")
    lines: list[str] = []
    if b.weather is not None and (weather := _weather_line(b.weather, b.day)):
        lines += [weather, ""]
    if b.classes:
        lines.append(bold("Classes"))
        lines += [_entry_line(e, zone) for e in b.classes]
        lines.append("")
    if b.events:
        lines.append(bold("Meetings & events"))
        lines += [_entry_line(e, zone) for e in b.events]
        lines.append("")
    if b.conflicts:
        lines.append(bold("⚠️ Conflicts"))
        lines += [
            f"• {escape(c.first)} overlaps {escape(c.second)} ({c.overlap_minutes} min)"
            for c in b.conflicts
        ]
        lines.append("")
    if b.deadlines:
        lines.append(bold("Deadlines"))
        for d in b.deadlines:
            flag = " ⚠️ overdue" if d.overdue else ""
            inferred = "" if d.verified else " (unconfirmed)"
            lines.append(
                f"• {escape(_when(d.due_at, zone, b.day))} {escape(d.title)}{inferred}{flag}"
            )
        lines.append("")
    if b.emails:
        lines.append(bold("Important emails"))
        lines += [f"• {escape(m.sender)} — {escape(m.subject)}" for m in b.emails]
        lines.append("")
    if b.blocks:
        lines.append(bold("Today's plan"))
        for block in b.blocks:
            icon = STATE_ICONS.get(block.status.value, "")
            lines.append(
                f"{block.n}. {_hm(block.starts_at, zone)}-{_hm(block.ends_at, zone)} "
                f"{escape(block.title)}{(' ' + icon) if icon else ''}"
            )
        lines.append("")
    elif not b.plan_available:
        lines += [italic("No plan for today yet."), ""]
    if b.tasks:
        lines.append(bold("Due today & overdue"))
        for task in b.tasks:
            due = _when(task.due_at, zone, b.day)
            flag = " ⚠️ overdue" if task.overdue else ""
            lines.append(f"{task.n}. {escape(task.title)} — due {escape(due)}{flag}")
        lines.append("")
    risk: list[str] = []
    if b.overload_minutes > 0:
        risk.append(f"⚠️ Overloaded: about {b.overload_minutes} min more work than free time.")
    if b.deadline_risk_tasks:
        risk.append(f"⚠️ {b.deadline_risk_tasks} task(s) may miss their deadline.")
    if b.unscheduled_tasks:
        risk.append(f"{b.unscheduled_tasks} task(s) could not be scheduled.")
    if risk:
        lines += [*risk, ""]
    if b.reminders:
        lines.append(bold("Reminders today"))
        lines += [f"• {_hm(r.remind_at, zone)} {escape(r.label)}" for r in b.reminders]
        lines.append("")
    if b.changes:
        lines.append(bold("Updates held overnight"))
        lines += [f"• {escape(c.title)} ({escape(c.kind.replace('_', ' '))})" for c in b.changes]
        lines.append("")
    if b.focus is not None:
        titles = b.task_titles()
        focus = ", ".join(escape(titles[t]) for t in b.focus.task_ids if t in titles)
        lines.append(f"🎯 {italic(b.focus.note)}")
        if focus:
            lines.append(f"Focus on: {focus}")
        lines.append("")
    if b.notes:
        lines += [italic("Notes"), *(f"• {escape(note)}" for note in b.notes)]
    if not lines:
        lines.append("Nothing scheduled and nothing due today.")
    row = []
    if b.blocks:
        row.append({"text": "👍 Plan OK", "callback_data": f"{PLAN_OK_PREFIX}{date_key(b.day)}"})
    row.append({"text": "📅 Today", "callback_data": TODAY_CALLBACK})
    return _fit(lines), {"inline_keyboard": [row]}


def _short(title: str) -> str:
    return title if len(title) <= BUTTON_TITLE else title[: BUTTON_TITLE - 1] + "…"


def checkin_title(c: CheckinMessage) -> str:
    return f"🌙 Evening check-in — {c.day:%A %d %B}"


def render_checkin(c: CheckinMessage) -> tuple[str, InlineKeyboard]:
    """Numbered items with their state; per open item ✅ / ½ / ➡ buttons, plus "All done"."""
    zone = safe_zone(c.timezone, "UTC")
    if not c.items:
        return "Nothing left on today's plan. 🎉", {"inline_keyboard": []}
    lines = [
        "How did today go? Tap a button, or reply in your own words, e.g.",
        italic("“finished 1 and 2, move the rest to tomorrow”"),
        "",
    ]
    rows: list[list[dict[str, str]]] = []
    open_items = 0
    for item in c.items:
        when = (
            f"{_hm(item.starts_at, zone)}-{_hm(item.ends_at, zone)} "
            if item.starts_at is not None and item.ends_at is not None
            else ""
        )
        icon = STATE_ICONS.get(item.status, "")
        lines.append(f"{item.n}. {escape(when)}{escape(item.title)}{(' ' + icon) if icon else ''}")
        if item.status in ("done", "moved", "cancelled", "skipped"):
            continue
        open_items += 1
        hex_id = item.id.hex
        rows.append(
            [
                {
                    "text": f"✅ {item.n}",
                    "callback_data": f"{CHECKIN_PREFIX}{ACTION_DONE}:{hex_id}",
                },
                {
                    "text": f"½ {item.n}",
                    "callback_data": f"{CHECKIN_PREFIX}{ACTION_PARTIAL}:{hex_id}",
                },
                {
                    "text": f"➡ {item.n}",
                    "callback_data": f"{CHECKIN_PREFIX}{ACTION_TOMORROW}:{hex_id}",
                },
            ]
        )
    if open_items:
        rows.append(
            [
                {
                    "text": "✅ All done",
                    "callback_data": f"{CHECKIN_PREFIX}{ACTION_ALL}:{date_key(c.day)}",
                }
            ]
        )
    return _fit(lines), {"inline_keyboard": rows}


RECOMMENDATION_TEXT = {
    "overloaded_tomorrow": "Tomorrow is overloaded: consider moving or dropping something.",
    "moved_3_times": "Some tasks were moved 3+ times: consider reducing scope or re-estimating.",
}
RECOMMENDATION_PREFIX_TEXT = {
    "carried_over_": "{n} task(s) were carried over.",
    "overdue_": "{n} task(s) are overdue.",
    "no_estimates_": "{n} task(s) have no time estimate: add one for a better plan.",
}


def recommendation_text(code: str) -> str | None:
    if code in RECOMMENDATION_TEXT:
        return RECOMMENDATION_TEXT[code]
    for prefix, template in RECOMMENDATION_PREFIX_TEXT.items():
        if code.startswith(prefix) and code[len(prefix) :].isdigit():
            return template.format(n=int(code[len(prefix) :]))
    return None


def report_title(r: DailyReport) -> str:
    return f"📊 Daily report — {r.report_date:%A %d %B}"


def render_report(r: DailyReport) -> str:
    content = ReportContent.model_validate(r.content)
    zone = safe_zone(r.timezone, "UTC")
    lines = [
        f"Planned: {r.planned_count} item(s), {r.planned_minutes} min",
        f"Completed: {r.completed_count} ({r.completed_minutes} min) · Partly: {r.partial_count}"
        f" · Not done: {r.incomplete_count}",
    ]
    if content.minutes_by_category:
        alloc = ", ".join(
            f"{escape(k)} {v} min" for k, v in content.minutes_by_category.items() if v
        )
        if alloc:
            lines.append(f"Time: {alloc}")
    if content.incomplete:
        lines += ["", bold("Not done")]
        lines += [f"• {escape(i.title)}" for i in content.incomplete[:10]]
    if content.upcoming_deadlines:
        lines += ["", bold("Next 7 days")]
        for d in content.upcoming_deadlines[:10]:
            local = d.due_at.astimezone(zone)
            unconfirmed = "" if d.verified else " (unconfirmed)"
            lines.append(f"• {local:%a %d %b %H:%M} {escape(d.title)}{unconfirmed}")
    if content.changes:
        lines += ["", f"{len(content.changes)} significant change(s) were observed today."]
    texts = [t for c in content.recommendations if (t := recommendation_text(c))]
    if texts:
        lines += ["", bold("Tomorrow")]
        lines += [f"• {escape(t)}" for t in texts]
    return _fit(lines)

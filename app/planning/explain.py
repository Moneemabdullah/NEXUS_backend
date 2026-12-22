"""Deterministic English for plan reason codes ("why is this block here?").

The planner stores short codes on each block (``plan_blocks.reason_codes``); this module is
the only place they become words. The model explains a plan only from this output
(``explain_plan_block``), never from its own guesses. ``params`` hold server-computed values
(local times, minutes, counts); nothing user- or document-written is interpolated except
where a caller passes it explicitly.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

# Every code the engine and service emit, in the order they are shown.
REASON_ORDER: tuple[str, ...] = (
    "user_pinned",
    "user_confirmed",
    "kept_from_previous_plan",
    "overdue",
    "due_soon",
    "exam_prep_for",
    "priority",
    "after_dependency",
    "spread_across_days",
    "daily_task_cap",
    "capacity_override",
    "estimate_assumed",
    "carried_over",
    "moved_due_to_conflict",
    "moved_often",
    "focus_break",
    "earliest_free_slot",
)

MAX_EXPLANATION = 500
MOVED_OFTEN_THRESHOLD = 3


def _p(params: Mapping[str, object], key: str, default: str = "") -> str:
    value = params.get(key)
    return default if value is None else str(value)


def render_reason(code: str, params: Mapping[str, object]) -> str:
    """One sentence for ``code``. Unknown codes render generically (never raise)."""
    due = _p(params, "due_local")
    if code == "user_pinned":
        return "You pinned this block, so the planner never moves it."
    if code == "user_confirmed":
        return "You confirmed this block, so it stays unless a new commitment overlaps it."
    if code == "kept_from_previous_plan":
        return "Kept from the previous plan: nothing that affects it has changed."
    if code == "overdue":
        return (
            f"The task is overdue (it was due {due}), so it is scheduled as early as possible."
            if due
            else "The task is overdue, so it is scheduled as early as possible."
        )
    if code == "due_soon":
        return f"The task is due {due}." if due else "The task is due soon."
    if code == "exam_prep_for":
        exam = _p(params, "exam_local")
        return (
            f"Preparation for the exam on {exam}." if exam else "Preparation for an upcoming exam."
        )
    if code == "priority":
        return f"The task has {_p(params, 'priority', 'high')} priority."
    if code == "after_dependency":
        return "Placed after the tasks it depends on are planned."
    if code == "spread_across_days":
        days = _p(params, "spread_days")
        return (
            f"Exam preparation is spread evenly over {days} days before the exam."
            if days
            else "Exam preparation is spread evenly over the days before the exam."
        )
    if code == "daily_task_cap":
        cap = _p(params, "max_task_minutes_per_day")
        return (
            f"At most {cap} minutes of one task are planned per day, so the work is split."
            if cap
            else "One task is limited per day, so the work is split across days."
        )
    if code == "capacity_override":
        return "You limited how much time you have on this day."
    if code == "estimate_assumed":
        minutes = _p(params, "assumed_minutes")
        return (
            f"No estimate was given, so {minutes} minutes were assumed."
            if minutes
            else "No estimate was given, so a default duration was assumed."
        )
    if code == "carried_over":
        return "Carried over from an earlier plan where it was not finished."
    if code == "moved_due_to_conflict":
        return "Moved because a new commitment now overlaps its earlier time."
    if code == "moved_often":
        n = _p(params, "move_count", str(MOVED_OFTEN_THRESHOLD))
        return f"This task has been moved {n} times; consider reducing scope or re-estimating."
    if code == "focus_break":
        return "A break after a long stretch of focused work."
    if code == "earliest_free_slot":
        return "This is the earliest free time that fits."
    return "Placed by the planner."


def order_codes(codes: Sequence[str]) -> list[str]:
    """Unique codes in display order (unknown codes last, in their given order)."""
    seen: list[str] = []
    for code in codes:
        if code not in seen:
            seen.append(code)
    rank = {code: i for i, code in enumerate(REASON_ORDER)}
    return sorted(seen, key=lambda c: (rank.get(c, len(REASON_ORDER)), seen.index(c)))


def explain_codes(codes: Sequence[str], params: Mapping[str, object]) -> list[tuple[str, str]]:
    """``[(code, sentence)]`` in display order."""
    return [(code, render_reason(code, params)) for code in order_codes(codes)]


def explanation_text(codes: Sequence[str], params: Mapping[str, object]) -> str:
    """The sentences joined, at most ``MAX_EXPLANATION`` characters (stored on the block)."""
    text = " ".join(sentence for _, sentence in explain_codes(codes, params))
    if len(text) <= MAX_EXPLANATION:
        return text
    return text[: MAX_EXPLANATION - 1].rstrip() + "…"

"""Drift guard for the Phase 6 seams between workstreams.

Every cross-module call below is a direct import (no lazy loading that could silently turn
a rename into "feature unavailable"). These tests bind the exact positional arity and
keyword names each caller uses against the target's signature, so a renamed parameter
fails here instead of at runtime.
"""

from __future__ import annotations

import inspect
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest

from app.briefings import common
from app.briefings.proactive import inject_pending
from app.models.enums import PENDING_TASK_STATUSES, SCHEDULABLE_TASK_STATUSES, TaskStatus
from app.planning.preferences import load_prefs
from app.planning.service import CarryOverResult, PlanningService
from app.reminders.service import ReminderService
from app.scheduling.conflicts import busy_intervals
from app.scheduling.memory import build_working_memory
from app.tasks.service import UPDATABLE_FIELDS, TaskService

_ = object()  # placeholder argument: only names and arity are checked


def _binds(fn: Callable[..., Any], positional: int, *keywords: str) -> None:
    inspect.signature(fn).bind(*([_] * positional), **dict.fromkeys(keywords, _))


SEAMS: list[tuple[str, Callable[..., Any], int, tuple[str, ...]]] = [
    # (caller, target, positional args incl. self, keyword names)
    ("briefings.common.build_service", TaskService, 3, ("now",)),
    ("briefings.common.build_service", PlanningService, 3, ("now",)),
    ("monitoring._ensure_assignment_tasks", TaskService, 3, ("now",)),
    ("monitoring._ensure_assignment_tasks", TaskService.ensure_assignment_tasks, 1, ("commit",)),
    ("briefings.checkin._Tasks.complete", TaskService.set_status, 3, ()),
    (
        "briefings.checkin._Tasks.progress",
        TaskService.record_progress,
        2,
        ("progress_percent", "spent_minutes_delta"),
    ),
    ("planning.carry_over_unfinished", TaskService.update, 2, ("not_before",)),
    (
        "briefings.morning/checkin regenerate",
        PlanningService.generate,
        1,
        ("start", "days", "trigger", "commit"),
    ),
    (
        "briefings.checkin._carry_over",
        PlanningService.carry_over_unfinished,
        3,
        ("task_ids", "scope", "regenerate"),
    ),
    ("api.v1.tasks / agent tool carry-over", PlanningService.carry_over_unfinished, 3, ()),
    ("tasks._apply_assignment_reminders", ReminderService, 3, ("now",)),
    ("tasks._apply_assignment_reminders", ReminderService.apply_defaults, 3, ()),
    ("briefings.common.load_planning_prefs", load_prefs, 3, ()),
    ("conversations._working_memory", build_working_memory, 5, ()),
    ("reminders.jobs.inject_pending", inject_pending, 3, ("now", "limit")),
    ("planning.inputs.busy_intervals", busy_intervals, 5, ()),
]


@pytest.mark.parametrize(
    ("caller", "target", "positional", "keywords"),
    SEAMS,
    ids=[f"{c}->{getattr(t, '__qualname__', t)}" for c, t, _p, _k in SEAMS],
)
def test_seam_signature(
    caller: str, target: Callable[..., Any], positional: int, keywords: tuple[str, ...]
) -> None:
    try:
        _binds(target, positional, *keywords)
    except TypeError as exc:  # pragma: no cover - the failure message is the point
        pytest.fail(f"{caller} no longer matches {target!r}: {exc}")


def test_task_update_accepts_not_before() -> None:
    assert "not_before" in UPDATABLE_FIELDS


def test_carry_over_result_fields() -> None:
    fields = {f for f in CarryOverResult.__dataclass_fields__}
    assert {"from_date", "carried_block_ids", "task_ids", "plan"} <= fields


def test_briefing_service_specs_are_the_real_classes() -> None:
    assert common.TASK_SERVICE is TaskService
    assert common.PLANNING_SERVICE is PlanningService


def test_build_service_raises_on_signature_mismatch() -> None:
    class Narrow:
        def __init__(self, session: Any) -> None:
            pass

    with pytest.raises(TypeError):
        common.build_service(
            Narrow,  # type: ignore[type-var]
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            uuid.uuid4(),
            lambda: datetime.now(UTC),
        )


def test_pending_statuses_are_shared() -> None:
    import app.briefings.checkin as checkin
    import app.briefings.morning as morning
    import app.briefings.report as report

    assert TaskStatus.BLOCKED in PENDING_TASK_STATUSES
    assert SCHEDULABLE_TASK_STATUSES == PENDING_TASK_STATUSES - {TaskStatus.BLOCKED}
    for module in (checkin, morning, report):
        assert module.PENDING_TASK_STATUSES is PENDING_TASK_STATUSES

"""Planning preferences: load (row or defaults) and update (optimistic concurrency).

A missing ``planning_preferences`` row means "defaults", with the profile's workday seeding
the focus window. The row is created on the first update. Every update bumps ``revision``
(automation jobs recompute their next run when it changes) and marks the user's plans dirty.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, time
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError
from app.core.logging import get_logger
from app.domain.contracts import (
    DayOverrideJSON,
    PlanningPrefs,
    TimeWindowJSON,
    weekday_overrides_json,
    windows_json,
)
from app.models import UserProfile
from app.models.planning import PlanningPreferences
from app.planning.dirty import mark_plans_dirty
from app.schemas.planning import PlanningPreferencesPatch

logger = get_logger(__name__)


class PreferencesError(AppError):
    status_code = 422
    code = "invalid_preferences"


class RevisionConflictError(AppError):
    status_code = 409
    code = "revision_conflict"


async def get_row(
    session: AsyncSession, user_id: uuid.UUID, *, lock: bool = False
) -> PlanningPreferences | None:
    stmt = select(PlanningPreferences).where(PlanningPreferences.user_id == user_id)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return await session.scalar(stmt)


async def _profile_workday(
    session: AsyncSession, user_id: uuid.UUID
) -> tuple[time | None, time | None]:
    row = (
        await session.execute(
            select(UserProfile.workday_start, UserProfile.workday_end).where(
                UserProfile.user_id == user_id
            )
        )
    ).first()
    return (row[0], row[1]) if row is not None else (None, None)


async def default_prefs(session: AsyncSession, user_id: uuid.UUID) -> PlanningPrefs:
    start, end = await _profile_workday(session, user_id)
    return PlanningPrefs.defaults(start, end)


async def load_prefs(
    session: AsyncSession, settings: Settings, user_id: uuid.UUID
) -> PlanningPrefs:
    """The stored row as ``PlanningPrefs``, else the defaults. A row whose JSON no longer
    validates falls back to the defaults (logged without content)."""
    del settings
    row = await get_row(session, user_id)
    if row is not None:
        try:
            return PlanningPrefs.from_row(row)
        except (ValueError, ValidationError):
            logger.warning("planning_prefs_invalid", user_id=str(user_id))
    return await default_prefs(session, user_id)


def _row_values(prefs: PlanningPrefs) -> dict[str, Any]:
    return {
        "focus_start": prefs.focus_start,
        "focus_end": prefs.focus_end,
        "weekday_overrides": weekday_overrides_json(prefs.weekday_overrides),
        "breaks": windows_json(prefs.breaks),
        "personal_time": windows_json(prefs.personal_time),
    }


async def ensure_row(
    session: AsyncSession, user_id: uuid.UUID, *, lock: bool = False
) -> PlanningPreferences:
    """The user's row, created from the defaults when missing (concurrency-safe)."""
    row = await get_row(session, user_id, lock=lock)
    if row is not None:
        return row
    prefs = await default_prefs(session, user_id)
    values = {"id": uuid.uuid4(), "user_id": user_id, **_row_values(prefs)}
    dialect = session.get_bind().dialect.name
    insert = pg_insert if dialect == "postgresql" else sqlite_insert
    await session.execute(
        insert(PlanningPreferences)
        .values(**values)
        .on_conflict_do_nothing(index_elements=["user_id"])
    )
    row = await get_row(session, user_id, lock=lock)
    assert row is not None
    return row


def _store(name: str, value: Any) -> Any:
    if name == "weekday_overrides":
        overrides: Mapping[str, DayOverrideJSON | None] = value
        return weekday_overrides_json({int(k): v for k, v in overrides.items()})
    if name in ("breaks", "personal_time"):
        windows: list[TimeWindowJSON] = value
        return windows_json(tuple(windows))
    return value


async def update_prefs(
    session: AsyncSession,
    user_id: uuid.UUID,
    patch: PlanningPreferencesPatch | Mapping[str, Any],
    expected_revision: int | None,
    *,
    now: datetime | None = None,
) -> PlanningPreferences:
    """Apply ``patch`` (only the fields it sets). ``expected_revision`` None skips the
    concurrency check (tools: the assistant always edits the latest). Raises
    ``RevisionConflictError`` (409) or ``PreferencesError`` (422). Flushes; never commits."""
    if not isinstance(patch, PlanningPreferencesPatch):
        try:
            patch = PlanningPreferencesPatch.model_validate(dict(patch))
        except ValidationError as exc:
            raise PreferencesError(
                "Invalid planning preferences.",
                details=[{"loc": list(e["loc"]), "message": e["msg"]} for e in exc.errors()[:10]],
            ) from None
    changes = patch.changes()
    row = await ensure_row(session, user_id, lock=True)
    if expected_revision is not None and row.revision != expected_revision:
        raise RevisionConflictError(
            "The preferences changed since they were read; reload and try again.",
            details={"revision": row.revision},
        )
    focus_start = changes.get("focus_start") or row.focus_start
    focus_end = changes.get("focus_end") or row.focus_end
    if focus_end <= focus_start:
        raise PreferencesError("focus_end must be after focus_start.")
    min_block = changes.get("min_block_minutes") or row.min_block_minutes
    max_block = changes.get("max_block_minutes") or row.max_block_minutes
    if max_block < min_block:
        raise PreferencesError("max_block_minutes must be at least min_block_minutes.")
    for name, value in changes.items():
        if value is None and name != "weekday_overrides":
            raise PreferencesError(f"{name} cannot be null.")
        setattr(row, name, _store(name, value if value is not None else {}))
    if changes:
        row.revision += 1
        await mark_plans_dirty(session, user_id, from_day=None, now=now or datetime.now(UTC))
    await session.flush()
    return row


def prefs_payload(prefs: PlanningPrefs) -> dict[str, Any]:
    """JSON-ready dict of every preference (times "HH:MM")."""

    def fmt(value: Any) -> Any:
        if isinstance(value, time):
            return value.strftime("%H:%M")
        return value

    payload: dict[str, Any] = {}
    for name in PlanningPrefs.__dataclass_fields__:
        value = getattr(prefs, name)
        if name == "weekday_overrides":
            payload[name] = weekday_overrides_json(value)
        elif name in ("breaks", "personal_time"):
            payload[name] = windows_json(value)
        elif hasattr(value, "value"):
            payload[name] = value.value
        else:
            payload[name] = fmt(value)
    return payload

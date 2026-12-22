"""Leases and bookkeeping for ``integration_sync_states``.

A sync of one resource runs only while holding its lease: ``acquire`` is a conditional
UPDATE (or INSERT) committed immediately, so two concurrent requests never sync the same
resource. Every method commits: sync progress must survive a later failure in the request.
No in-memory state; safe on serverless.
"""

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import inspect, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.core.config import SYNC_REQUEST_LIMIT_SECONDS, Settings
from app.core.logging import get_logger
from app.models import Integration, IntegrationSyncState
from app.utils.redaction import redact_text

# Used when the caller passes no lease length. Longer than any sync can run:
# GOOGLE_SYNC_BUDGET_SECONDS + 2 * GOOGLE_API_TIMEOUT_SECONDS is at most
# SYNC_REQUEST_LIMIT_SECONDS - SYNC_OVERHEAD_SECONDS (260) by config validation.
DEFAULT_LEASE_SECONDS = 270
# Slack on top of budget + 2 * API timeout (database work between HTTP calls).
LEASE_MARGIN_SECONDS = 30.0

logger = get_logger(__name__)


def lease_seconds_for(settings: Settings, *, remaining_budget: float | None = None) -> float:
    """Lease length for a sync: the (remaining) budget plus the worst overrun (one API request
    and one token refresh, each bounded by GOOGLE_API_TIMEOUT_SECONDS) plus a margin.
    ``remaining_budget`` defaults to GOOGLE_SYNC_BUDGET_SECONDS and is clamped to
    [0, SYNC_REQUEST_LIMIT_SECONDS]: no request can run longer than that."""
    budget = settings.google_sync_budget_seconds if remaining_budget is None else remaining_budget
    budget = min(max(budget, 0.0), SYNC_REQUEST_LIMIT_SECONDS)  # also maps inf to the cap
    return budget + 2 * settings.google_api_timeout_seconds + LEASE_MARGIN_SECONDS


class SyncStateRepository:
    """``succeed`` / ``fail`` / ``release`` / ``renew`` write with a conditional
    ``UPDATE ... WHERE id = :id``: if the row is gone (the integration was disconnected
    meanwhile) they log and return False instead of raising. Attribute changes the caller
    made on ``state`` beforehand (e.g. ``state.cursor = ...``) are written by the same
    UPDATE, never by an ORM flush (which would raise StaleDataError for a deleted row)."""

    def __init__(
        self, session: AsyncSession, now: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        self.session = session
        self.now = now

    async def get(self, integration_id: uuid.UUID, resource: str) -> IntegrationSyncState | None:
        return await self.session.scalar(
            select(IntegrationSyncState)
            .where(
                IntegrationSyncState.integration_id == integration_id,
                IntegrationSyncState.resource == resource,
            )
            .execution_options(populate_existing=True)
        )

    async def acquire(
        self,
        integration: Integration,
        resource: str,
        *,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
    ) -> IntegrationSyncState | None:
        """Take the resource's lease. None if another request holds an unexpired lease or a
        rate-limit ``retry_after`` is still in the future. Never rolls back the caller's
        session: a lost insert race only rolls back its own savepoint."""
        now = self.now()
        until = now + timedelta(seconds=lease_seconds)
        integration_id, user_id = integration.id, integration.user_id
        state = await self.get(integration_id, resource)
        if state is None:
            state = IntegrationSyncState(
                integration_id=integration_id,
                user_id=user_id,
                resource=resource,
                lease_expires_at=until,
                last_attempt_at=now,
            )
            try:
                async with self.session.begin_nested():
                    self.session.add(state)
            except IntegrityError:
                # Created concurrently: the other request holds it. Only the savepoint was
                # rolled back (and ``state`` expunged); the outer transaction is intact.
                await self.session.commit()
                return None
            await self.session.commit()
            return state
        if state.retry_after is not None and _aware(state.retry_after) > now:
            return None
        result = await self.session.execute(
            update(IntegrationSyncState)
            .where(
                IntegrationSyncState.id == state.id,
                or_(
                    IntegrationSyncState.lease_expires_at.is_(None),
                    IntegrationSyncState.lease_expires_at <= now,
                ),
            )
            .values(lease_expires_at=until, last_attempt_at=now)
            .execution_options(synchronize_session=False)
        )
        await self.session.commit()
        if result.rowcount != 1:  # type: ignore[attr-defined]
            return None
        return await self.get(integration_id, resource)

    async def renew(self, state: IntegrationSyncState, *, lease_seconds: float) -> bool:
        """Extend a lease this request still holds. False when it was lost: expired and taken
        by another request, released, or the row is gone. Commits."""
        now = self.now()
        held_until = state.lease_expires_at
        if held_until is None or _aware(held_until) <= now:
            return False
        until = now + timedelta(seconds=lease_seconds)
        return await self._write(
            state,
            {"lease_expires_at": until},
            IntegrationSyncState.lease_expires_at == held_until,
            event="renew",
        )

    async def succeed(
        self,
        state: IntegrationSyncState,
        *,
        cursor: str | None,
        items: int,
        error_code: str | None = None,
    ) -> bool:
        """Record a success and release the lease. ``error_code`` notes a partial run (the
        stored data is valid, but not everything was synced). False if the row is gone."""
        return await self._write(
            state,
            {
                "cursor": cursor,
                "items_synced": items,
                "last_success_at": self.now(),
                "last_error": error_code,
                "consecutive_failures": 0,
                "retry_after": None,
                "lease_expires_at": None,
            },
            event="succeed",
        )

    async def fail(
        self,
        state: IntegrationSyncState,
        *,
        error_code: str,
        description: str | None = None,
        retry_after_seconds: float | None = None,
        reset_cursor: bool = False,
    ) -> bool:
        """Record a failure and release the lease. ``description`` must already be free of
        secrets and email content; it is redacted and truncated again here. False if the row
        is gone."""
        values: dict[str, Any] = {
            "last_error": (
                f"{error_code}: {redact_text(description, max_length=200)}"
                if description
                else error_code
            ),
            "consecutive_failures": (state.consecutive_failures or 0) + 1,
            "lease_expires_at": None,
            "retry_after": (
                self.now() + timedelta(seconds=retry_after_seconds) if retry_after_seconds else None
            ),
        }
        if reset_cursor:
            values["cursor"] = None
        return await self._write(state, values, event="fail")

    async def release(self, state: IntegrationSyncState) -> bool:
        """Release the lease. False if the row is gone."""
        return await self._write(state, {"lease_expires_at": None}, event="release")

    async def _write(
        self,
        state: IntegrationSyncState,
        values: dict[str, Any],
        *condition: Any,
        event: str,
    ) -> bool:
        # Pending attribute changes the caller made on ``state`` go into the same UPDATE.
        pending: dict[str, Any] = {}
        originals: dict[str, Any] = {}
        for attr in inspect(state).attrs:
            history = attr.history
            if history.added:
                pending[attr.key] = history.added[0]
                originals[attr.key] = history.deleted[0] if history.deleted else None
        merged = {**pending, **values}
        state_id = state.id
        result = await self.session.execute(
            update(IntegrationSyncState)
            .where(IntegrationSyncState.id == state_id, *condition)
            .values(**merged)
            .execution_options(synchronize_session=False)
        )
        written: bool = result.rowcount == 1  # type: ignore[attr-defined]
        if written:
            for key, value in merged.items():
                set_committed_value(state, key, value)
        else:
            # Gone (integration disconnected) or, for renew, the lease was lost. Restore the
            # caller's edits to their loaded values so no ORM flush ever touches the row.
            for key, original in originals.items():
                set_committed_value(state, key, original)
            logger.info("sync_state_write_skipped", operation=event, reason="row_gone_or_lost")
        await self.session.commit()
        return written

    async def list_for_user(self, user_id: uuid.UUID) -> list[IntegrationSyncState]:
        rows = await self.session.scalars(
            select(IntegrationSyncState)
            .where(IntegrationSyncState.user_id == user_id)
            .order_by(IntegrationSyncState.resource)
        )
        return list(rows.all())


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)

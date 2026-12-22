"""Leases and bookkeeping of ``integration_sync_states`` (SQLite and PostgreSQL)."""

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.attributes import set_committed_value

from app.core.config import SYNC_REQUEST_LIMIT_SECONDS
from app.integrations.sync_state import (
    DEFAULT_LEASE_SECONDS,
    LEASE_MARGIN_SECONDS,
    SyncStateRepository,
    lease_seconds_for,
)
from app.models import Integration, IntegrationProvider, IntegrationSyncState, User
from app.utils.redaction import REDACTED
from app.utils.time import ensure_aware
from tests.fakes import FIXED_NOW, make_user
from tests.google_fakes import ACCESS_TOKEN, REFRESH_TOKEN, assert_no_secrets, google_settings

Factory = async_sessionmaker[AsyncSession]


class Clock:
    def __init__(self, now: datetime = FIXED_NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now = self.now + timedelta(**delta)


async def connected(session: AsyncSession, user: User | None = None) -> Integration:
    user = user or await make_user(session)
    integration = Integration(user_id=user.id, provider=IntegrationProvider.GOOGLE)
    session.add(integration)
    await session.commit()
    return integration


def repo(session: AsyncSession, clock: Callable[[], datetime]) -> SyncStateRepository:
    return SyncStateRepository(session, now=clock)


def at(value: datetime | None) -> datetime | None:
    return None if value is None else ensure_aware(value)


async def test_acquire_creates_state(db_session: AsyncSession) -> None:
    clock = Clock()
    integration = await connected(db_session)
    r = repo(db_session, clock)
    assert await r.get(integration.id, "gmail") is None

    state = await r.acquire(integration, "gmail", lease_seconds=120)

    assert state is not None
    assert state.integration_id == integration.id
    assert state.user_id == integration.user_id
    assert state.resource == "gmail"
    assert at(state.lease_expires_at) == FIXED_NOW + timedelta(seconds=120)
    assert at(state.last_attempt_at) == FIXED_NOW
    assert state.consecutive_failures == 0 and state.cursor is None
    stored = await r.get(integration.id, "gmail")
    assert stored is not None and stored.id == state.id


async def test_default_lease_length(db_session: AsyncSession) -> None:
    integration = await connected(db_session)
    state = await repo(db_session, Clock()).acquire(integration, "classroom")
    assert state is not None
    assert at(state.lease_expires_at) == FIXED_NOW + timedelta(seconds=DEFAULT_LEASE_SECONDS)


async def test_second_acquire_while_leased_returns_none(db_session: AsyncSession) -> None:
    clock = Clock()
    integration = await connected(db_session)
    r = repo(db_session, clock)
    first = await r.acquire(integration, "gmail", lease_seconds=60)
    assert first is not None
    clock.advance(seconds=59)
    assert await r.acquire(integration, "gmail", lease_seconds=60) is None
    # The holder's lease is untouched by the failed attempt.
    stored = await r.get(integration.id, "gmail")
    assert stored is not None and at(stored.lease_expires_at) == FIXED_NOW + timedelta(seconds=60)
    # Another resource of the same integration is independent.
    assert await r.acquire(integration, "calendar:primary") is not None


async def test_expired_lease_is_reacquirable(db_session: AsyncSession) -> None:
    clock = Clock()
    integration = await connected(db_session)
    r = repo(db_session, clock)
    first = await r.acquire(integration, "gmail", lease_seconds=60)
    assert first is not None
    clock.advance(seconds=60)  # expiry is inclusive
    second = await r.acquire(integration, "gmail", lease_seconds=30)
    assert second is not None and second.id == first.id
    assert at(second.lease_expires_at) == clock.now + timedelta(seconds=30)
    assert at(second.last_attempt_at) == clock.now


async def test_released_lease_is_reacquirable(db_session: AsyncSession) -> None:
    clock = Clock()
    integration = await connected(db_session)
    r = repo(db_session, clock)
    state = await r.acquire(integration, "gmail")
    assert state is not None
    await r.release(state)
    stored = await r.get(integration.id, "gmail")
    assert stored is not None and stored.lease_expires_at is None
    assert await r.acquire(integration, "gmail") is not None


async def test_retry_after_in_future_blocks_acquire(db_session: AsyncSession) -> None:
    clock = Clock()
    integration = await connected(db_session)
    r = repo(db_session, clock)
    state = await r.acquire(integration, "gmail")
    assert state is not None
    await r.fail(state, error_code="external_rate_limited", retry_after_seconds=120)
    assert state.lease_expires_at is None

    clock.advance(seconds=119)
    assert await r.acquire(integration, "gmail") is None
    clock.advance(seconds=1)
    assert await r.acquire(integration, "gmail") is not None


async def test_succeed_resets_failures_and_stores_cursor(db_session: AsyncSession) -> None:
    clock = Clock()
    integration = await connected(db_session)
    r = repo(db_session, clock)
    state = await r.acquire(integration, "calendar:primary")
    assert state is not None
    await r.fail(state, error_code="external_service_error", retry_after_seconds=1)
    clock.advance(seconds=5)
    state = await r.acquire(integration, "calendar:primary")
    assert state is not None and state.consecutive_failures == 1

    clock.advance(seconds=3)
    await r.succeed(state, cursor="sync-token-2", items=17)

    stored = await r.get(integration.id, "calendar:primary")
    assert stored is not None
    assert stored.cursor == "sync-token-2"
    assert stored.items_synced == 17
    assert at(stored.last_success_at) == clock.now
    assert stored.last_error is None
    assert stored.consecutive_failures == 0
    assert stored.retry_after is None
    assert stored.lease_expires_at is None
    # Lease released: the next sync can start right away.
    assert await r.acquire(integration, "calendar:primary") is not None


async def test_succeed_with_no_cursor_clears_it(db_session: AsyncSession) -> None:
    integration = await connected(db_session)
    r = repo(db_session, Clock())
    state = await r.acquire(integration, "classroom")
    assert state is not None
    await r.succeed(state, cursor="c1", items=1)
    state = await r.acquire(integration, "classroom")
    assert state is not None
    await r.succeed(state, cursor=None, items=0)
    stored = await r.get(integration.id, "classroom")
    assert stored is not None and stored.cursor is None


async def test_fail_increments_redacts_and_sets_retry_after(db_session: AsyncSession) -> None:
    clock = Clock()
    integration = await connected(db_session)
    r = repo(db_session, clock)
    state = await r.acquire(integration, "gmail")
    assert state is not None
    await r.succeed(state, cursor="history-1", items=3)
    state = await r.acquire(integration, "gmail")
    assert state is not None

    leaked = f"upstream said Bearer {ACCESS_TOKEN} and token {ACCESS_TOKEN}"
    await r.fail(
        state, error_code="external_service_error", description=leaked, retry_after_seconds=30
    )

    stored = await r.get(integration.id, "gmail")
    assert stored is not None
    assert stored.consecutive_failures == 1
    assert stored.last_error is not None
    assert stored.last_error.startswith("external_service_error: ")
    assert REDACTED in stored.last_error
    assert_no_secrets(stored.last_error)
    assert at(stored.retry_after) == FIXED_NOW + timedelta(seconds=30)
    assert stored.lease_expires_at is None
    assert stored.cursor == "history-1"  # kept unless reset_cursor

    clock.advance(seconds=30)
    state = await r.acquire(integration, "gmail")
    assert state is not None
    await r.fail(state, error_code="external_timeout")
    stored = await r.get(integration.id, "gmail")
    assert stored is not None
    assert stored.consecutive_failures == 2
    assert stored.last_error == "external_timeout"
    assert stored.retry_after is None


async def test_fail_truncates_long_descriptions(db_session: AsyncSession) -> None:
    integration = await connected(db_session)
    r = repo(db_session, Clock())
    state = await r.acquire(integration, "gmail")
    assert state is not None
    await r.fail(state, error_code="x", description="a" * 5000)
    stored = await r.get(integration.id, "gmail")
    assert stored is not None and stored.last_error is not None
    assert len(stored.last_error) <= len("x: ") + 200


async def test_fail_with_reset_cursor(db_session: AsyncSession) -> None:
    """A 410 Gone (expired syncToken / historyId) restarts with a full sync."""
    integration = await connected(db_session)
    r = repo(db_session, Clock())
    state = await r.acquire(integration, "calendar:primary")
    assert state is not None
    await r.succeed(state, cursor="stale-token", items=5)
    state = await r.acquire(integration, "calendar:primary")
    assert state is not None
    await r.fail(state, error_code="cursor_expired", reset_cursor=True)
    stored = await r.get(integration.id, "calendar:primary")
    assert stored is not None
    assert stored.cursor is None
    assert stored.consecutive_failures == 1
    assert stored.retry_after is None


async def test_list_for_user_is_isolated_and_sorted(db_session: AsyncSession) -> None:
    alice_integration = await connected(db_session)
    bob_integration = await connected(db_session)
    r = repo(db_session, Clock())
    for resource in ("gmail", "calendar:primary", "classroom"):
        assert await r.acquire(alice_integration, resource) is not None
    assert await r.acquire(bob_integration, "gmail") is not None

    alice_states = await r.list_for_user(alice_integration.user_id)
    assert [s.resource for s in alice_states] == ["calendar:primary", "classroom", "gmail"]
    assert {s.user_id for s in alice_states} == {alice_integration.user_id}
    bob_states = await r.list_for_user(bob_integration.user_id)
    assert [(s.resource, s.integration_id) for s in bob_states] == [("gmail", bob_integration.id)]
    stranger = await make_user(db_session)
    assert await r.list_for_user(stranger.id) == []


async def test_state_survives_a_later_rollback(db_session: AsyncSession) -> None:
    """Every method commits: progress persists even if the request's own work fails."""
    integration = await connected(db_session)
    r = repo(db_session, Clock())
    state = await r.acquire(integration, "gmail")
    assert state is not None
    await r.succeed(state, cursor="kept", items=1)
    await db_session.rollback()
    stored = await r.get(integration.id, "gmail")
    assert stored is not None and stored.cursor == "kept"


# --- lost insert race, deleted rows, renew, lease length ---------------------------------------


async def test_lost_insert_race_keeps_the_outer_session_usable(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock()
    integration = await connected(db_session)
    r = repo(db_session, clock)
    holder = await r.acquire(integration, "gmail")
    assert holder is not None
    # Another request inserted the row between our SELECT and INSERT: get() saw nothing.
    real_get = r.get
    calls = [0]

    async def stale_get(integration_id: object, resource: str) -> IntegrationSyncState | None:
        calls[0] += 1
        return None if calls[0] == 1 else await real_get(integration.id, resource)

    monkeypatch.setattr(r, "get", stale_get)
    pending_user = await make_user(db_session)  # loaded objects must stay usable
    pending_user.display_name = "Changed before acquire"

    assert await r.acquire(integration, "gmail") is None

    # Nothing was expired or rolled back: attribute access needs no lazy load (no
    # MissingGreenlet) and the caller's pending change was kept and committed.
    assert integration.user_id == holder.user_id
    assert pending_user.display_name == "Changed before acquire"
    await db_session.commit()
    assert (
        await db_session.scalar(select(User.display_name).where(User.id == pending_user.id))
        == "Changed before acquire"
    )
    stored = await real_get(integration.id, "gmail")
    assert stored is not None and stored.id == holder.id
    assert at(stored.lease_expires_at) == at(holder.lease_expires_at)


@pytest.mark.parametrize("operation", ["succeed", "fail", "release", "renew"])
async def test_writes_to_a_deleted_row_are_skipped(
    db_session: AsyncSession, operation: str
) -> None:
    clock = Clock()
    integration = await connected(db_session)
    r = repo(db_session, clock)
    state = await r.acquire(integration, "gmail")
    assert state is not None
    # disconnect() deleted the row (e.g. from another request) while the sync ran.
    await db_session.execute(
        delete(IntegrationSyncState).where(IntegrationSyncState.id == state.id)
    )
    await db_session.commit()
    state.cursor = "edited-by-the-caller"  # a pending edit must not reach an ORM flush

    if operation == "succeed":
        written = await r.succeed(state, cursor="c", items=1)
    elif operation == "fail":
        written = await r.fail(state, error_code="external_timeout")
    elif operation == "release":
        written = await r.release(state)
    else:
        written = await r.renew(state, lease_seconds=60)
    assert written is False

    await db_session.commit()  # nothing left to flush for the gone row
    assert await r.get(integration.id, "gmail") is None
    assert integration.user_id is not None  # session still usable


async def test_writes_include_pending_caller_edits(db_session: AsyncSession) -> None:
    integration = await connected(db_session)
    r = repo(db_session, Clock())
    state = await r.acquire(integration, "gmail")
    assert state is not None
    state.cursor = "history-9"
    state.items_synced = 4
    assert await r.release(state) is True
    stored = await r.get(integration.id, "gmail")
    assert stored is not None
    assert (stored.cursor, stored.items_synced, stored.lease_expires_at) == ("history-9", 4, None)


async def test_succeed_records_partial_error_code(db_session: AsyncSession) -> None:
    integration = await connected(db_session)
    r = repo(db_session, Clock())
    state = await r.acquire(integration, "classroom")
    assert state is not None
    assert await r.succeed(state, cursor=None, items=3, error_code="budget_exhausted") is True
    stored = await r.get(integration.id, "classroom")
    assert stored is not None and stored.last_error == "budget_exhausted"
    assert stored.last_success_at is not None and stored.lease_expires_at is None


async def test_renew_extends_a_held_lease(db_session: AsyncSession) -> None:
    clock = Clock()
    integration = await connected(db_session)
    r = repo(db_session, clock)
    state = await r.acquire(integration, "gmail", lease_seconds=60)
    assert state is not None
    clock.advance(seconds=50)
    assert await r.renew(state, lease_seconds=60) is True
    assert at(state.lease_expires_at) == clock.now + timedelta(seconds=60)
    clock.advance(seconds=30)  # past the original lease, within the renewed one
    assert await r.acquire(integration, "gmail") is None
    assert await r.renew(state, lease_seconds=60) is True


async def test_renew_fails_once_the_lease_is_lost(db_session: AsyncSession) -> None:
    clock = Clock()
    integration = await connected(db_session)
    r = repo(db_session, clock)
    mine = await r.acquire(integration, "gmail", lease_seconds=60)
    assert mine is not None
    clock.advance(seconds=61)
    assert await r.renew(mine, lease_seconds=60) is False  # expired
    theirs = await r.acquire(integration, "gmail", lease_seconds=60)  # another request
    assert theirs is not None
    their_until = theirs.lease_expires_at
    # A holder whose (stale) copy shows another lease cannot extend the current one.
    set_committed_value(mine, "lease_expires_at", clock.now + timedelta(seconds=10))
    assert await r.renew(mine, lease_seconds=600) is False
    stored = await r.get(integration.id, "gmail")
    assert stored is not None and at(stored.lease_expires_at) == at(their_until)
    assert await r.release(stored) is True
    assert await r.renew(stored, lease_seconds=60) is False  # released


def test_lease_length_follows_budget_and_api_timeout() -> None:
    settings = google_settings(google_sync_budget_seconds=60, google_api_timeout_seconds=15)
    assert lease_seconds_for(settings) == 60 + 2 * 15 + LEASE_MARGIN_SECONDS
    assert lease_seconds_for(settings, remaining_budget=10) == 10 + 30 + LEASE_MARGIN_SECONDS
    assert lease_seconds_for(settings, remaining_budget=-5) == 30 + LEASE_MARGIN_SECONDS
    capped = lease_seconds_for(settings, remaining_budget=float("inf"))
    assert capped == SYNC_REQUEST_LIMIT_SECONDS + 30 + LEASE_MARGIN_SECONDS
    widest = google_settings(google_sync_budget_seconds=200, google_api_timeout_seconds=30)
    assert lease_seconds_for(widest) >= 200 + 2 * 30
    # The fallback default outlasts every configuration the settings accept.
    assert DEFAULT_LEASE_SECONDS > 200 + 2 * 30


# --- concurrency (PostgreSQL: real row locks and a real unique index) -------------------------


def require_postgres(factory: Factory) -> None:
    bind = factory.kw.get("bind")
    if bind is None or bind.dialect.name != "postgresql":
        pytest.skip("concurrent sessions need PostgreSQL")


async def test_concurrent_acquire_of_existing_state_one_wins(session_factory: Factory) -> None:
    require_postgres(session_factory)
    clock = Clock()
    async with session_factory() as setup:
        integration = await connected(setup)
        state = await repo(setup, clock).acquire(integration, "gmail")
        assert state is not None
        await repo(setup, clock).release(state)

    async def attempt() -> IntegrationSyncState | None:
        async with session_factory() as session:
            return await repo(session, clock).acquire(integration, "gmail")

    for _ in range(3):
        results = await asyncio.gather(*(attempt() for _ in range(6)))
        winners = [r for r in results if r is not None]
        assert len(winners) == 1
        async with session_factory() as session:
            r = repo(session, clock)
            held = await r.get(integration.id, "gmail")
            assert held is not None
            await r.release(held)


async def test_concurrent_first_acquire_one_wins(session_factory: Factory) -> None:
    require_postgres(session_factory)
    clock = Clock()
    async with session_factory() as setup:
        integration = await connected(setup)

    async def attempt() -> IntegrationSyncState | None:
        async with session_factory() as session:
            return await repo(session, clock).acquire(integration, "calendar:primary")

    results = await asyncio.gather(*(attempt() for _ in range(6)))
    assert len([r for r in results if r is not None]) == 1
    async with session_factory() as session:
        states = await repo(session, clock).list_for_user(integration.user_id)
    assert [s.resource for s in states] == ["calendar:primary"]


async def test_fail_redacts_refresh_token_looking_strings(db_session: AsyncSession) -> None:
    integration = await connected(db_session)
    r = repo(db_session, Clock())
    state = await r.acquire(integration, "gmail")
    assert state is not None
    await r.fail(state, error_code="oauth_failed", description=f"refresh {REFRESH_TOKEN} failed")
    stored = await r.get(integration.id, "gmail")
    assert stored is not None
    assert_no_secrets(stored.last_error)

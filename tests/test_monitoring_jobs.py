"""Result paths of the monitoring automation handlers (``app.monitoring.jobs``) that the
happy-path tests in test_monitoring_service.py do not reach: reauthorization required, not
connected (before and during the sync), an IntegrationError from the coordinator, every
source failing, a partial failure, and the weather job without a location.

Google sources are replaced by ``FakeSyncs``; nothing reaches the network."""

from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.integrations.errors import (
    ExternalRateLimitError,
    IntegrationNotConnectedError,
)
from app.integrations.sync import REAUTH_CODE, SyncCoordinator
from app.models import Integration, IntegrationStatus, Notification, User
from app.monitoring import jobs
from tests.fakes import make_user
from tests.google_fakes import connect_google, google_settings
from tests.telegram_fakes import FakeBot
from tests.test_monitoring_service import Clock, job_context
from tests.test_sync_coordinator import FakeSyncs, link_telegram

ALL_SOURCES = ("calendar", "classroom", "gmail")


@pytest.fixture
def settings() -> Settings:
    return google_settings()


@pytest.fixture
async def user(db_session: AsyncSession) -> User:
    return await make_user(db_session)


@pytest.fixture
def fakes(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> FakeSyncs:
    fake = FakeSyncs(db_session)
    fake.install(monkeypatch)
    return fake


async def set_status(
    session: AsyncSession, user: User, status: IntegrationStatus, last_error: str | None
) -> None:
    integration = await session.scalar(select(Integration).where(Integration.user_id == user.id))
    assert integration is not None
    integration.status = status
    integration.last_error = last_error
    await session.commit()


async def notification_count(session: AsyncSession, user: User) -> int:
    return int(
        await session.scalar(
            select(func.count()).select_from(Notification).where(Notification.user_id == user.id)
        )
        or 0
    )


# --- run_google_sync ---------------------------------------------------------------------------


async def test_reauthorization_required_skips_without_syncing(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    await connect_google(db_session, user, settings)
    await set_status(
        db_session, user, IntegrationStatus.ERROR, f"{REAUTH_CODE}: refresh token revoked"
    )
    ctx = job_context(db_session, settings, user, FakeBot(), Clock())
    outcome = await jobs.run_google_sync(ctx)
    assert (outcome.status, outcome.error_code) == ("skipped", REAUTH_CODE)
    assert fakes.calls == []


async def test_other_integration_error_state_still_syncs(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    """Only a dead refresh token stops the job; another stored error is retried."""
    await connect_google(db_session, user, settings)
    await set_status(db_session, user, IntegrationStatus.ERROR, "external_timeout: slow")
    outcome = await jobs.run_google_sync(
        job_context(db_session, settings, user, FakeBot(), Clock())
    )
    assert outcome.status == "succeeded"
    assert fakes.calls == list(ALL_SOURCES)


@pytest.mark.parametrize("status", [IntegrationStatus.REVOKED, IntegrationStatus.NOT_CONNECTED])
async def test_revoked_or_disconnected_integration_is_not_connected(
    db_session: AsyncSession,
    settings: Settings,
    user: User,
    fakes: FakeSyncs,
    status: IntegrationStatus,
) -> None:
    await connect_google(db_session, user, settings)
    await set_status(db_session, user, status, None)
    outcome = await jobs.run_google_sync(
        job_context(db_session, settings, user, FakeBot(), Clock())
    )
    assert (outcome.status, outcome.error_code) == ("skipped", "not_connected")
    assert fakes.calls == []


async def test_not_connected_during_sync_is_skipped(
    db_session: AsyncSession, settings: Settings, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    await connect_google(db_session, user, settings)

    async def gone(self: SyncCoordinator, **_kwargs: Any) -> Any:
        raise IntegrationNotConnectedError("Google is not connected.")

    monkeypatch.setattr(SyncCoordinator, "sync", gone)
    outcome = await jobs.run_google_sync(
        job_context(db_session, settings, user, FakeBot(), Clock())
    )
    assert (outcome.status, outcome.error_code) == ("skipped", "not_connected")


async def test_integration_error_from_the_coordinator_fails_with_its_code(
    db_session: AsyncSession, settings: Settings, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    await connect_google(db_session, user, settings)
    budgets: list[float] = []

    async def limited(self: SyncCoordinator, *, notify: bool, budget_seconds: float) -> Any:
        assert notify is False
        budgets.append(budget_seconds)
        raise ExternalRateLimitError("Google rate limit PRIVATE-DETAIL")

    monkeypatch.setattr(SyncCoordinator, "sync", limited)
    outcome = await jobs.run_google_sync(
        job_context(db_session, settings, user, FakeBot(), Clock())
    )
    assert outcome.status == "failed"
    assert outcome.error_code == ExternalRateLimitError.code
    assert "PRIVATE-DETAIL" not in repr(outcome)
    assert budgets and budgets[0] <= 25 - jobs.SYNC_RESERVE_SECONDS
    # The job rolled back: its session is still usable.
    assert await db_session.scalar(select(func.count()).select_from(Integration)) == 1


async def test_all_sources_failed(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    await connect_google(db_session, user, settings)
    await link_telegram(db_session, user)
    fakes.failures = {name: "external_unavailable" for name in ALL_SOURCES}
    outcome = await jobs.run_google_sync(
        job_context(db_session, settings, user, FakeBot(), Clock())
    )
    assert outcome.status == "failed"
    assert outcome.error_code == "external_unavailable"
    assert outcome.items == 0
    services = outcome.details["services"]
    assert isinstance(services, int) and services >= 1
    assert outcome.details["failed_services"] == services
    assert await notification_count(db_session, user) == 0


async def test_all_sources_failed_needing_reauthorization(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    await connect_google(db_session, user, settings)
    fakes.failures = {name: "external_unavailable" for name in ALL_SOURCES}
    fakes.failures["classroom"] = REAUTH_CODE
    outcome = await jobs.run_google_sync(
        job_context(db_session, settings, user, FakeBot(), Clock())
    )
    assert (outcome.status, outcome.error_code) == ("failed", REAUTH_CODE)


async def test_one_source_failed_is_partial(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    await connect_google(db_session, user, settings)
    fakes.failures = {"gmail": "external_timeout"}
    outcome = await jobs.run_google_sync(
        job_context(db_session, settings, user, FakeBot(), Clock())
    )
    assert (outcome.status, outcome.error_code) == ("partial", "external_timeout")
    assert outcome.details["failed_services"] == 1


# --- run_weather -------------------------------------------------------------------------------


@pytest.mark.parametrize("location", [None, ""])
async def test_weather_without_location_is_skipped(
    db_session: AsyncSession, user: User, location: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.monitoring.service import MonitoringService

    async def never(self: MonitoringService) -> list[Any]:
        raise AssertionError("observe_weather must not run without a location")

    monkeypatch.setattr(MonitoringService, "observe_weather", never)
    cfg = google_settings(weather_default_location=location)
    outcome = await jobs.run_weather(job_context(db_session, cfg, user, FakeBot(), Clock()))
    assert (outcome.status, outcome.error_code, outcome.items) == ("skipped", "no_location", 0)

"""SyncCoordinator: service selection, budget, deadline refresh, notifications and
ensure_fresh (SQLite and, with $TEST_DATABASE_URL, PostgreSQL). No network: service syncs
are replaced with canned results, and the end-to-end test uses FakeHttp."""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.integrations.context.deadlines import DeadlineService
from app.integrations.errors import (
    ExternalServiceError,
    IntegrationNotConnectedError,
    ReauthorizationRequiredError,
)
from app.integrations.google.calendar import CalendarService
from app.integrations.google.classroom import CLASSROOM_API, ClassroomService
from app.integrations.google.gmail import GmailService
from app.integrations.google.http import GOOGLE_TOKEN_URL, GoogleApiClient
from app.integrations.sync import SyncCoordinator
from app.integrations.types import SourceName, SyncResult
from app.models import (
    DataSource,
    DeadlineVerification,
    EventCategory,
    ExtractedDeadline,
    Integration,
    IntegrationStatus,
    IntegrationSyncState,
    Notification,
    NotificationStatus,
    NotificationType,
    TelegramAccount,
    User,
)
from app.notifications.service import NotificationDraft, NotificationService
from app.utils.time import ensure_aware
from tests.fakes import FIXED_NOW, fixed_now, make_user
from tests.google_fakes import FakeHttp, connect_google, google_settings, use_google
from tests.telegram_fakes import FakeBot
from tests.test_deadlines import add_coursework, add_email, add_event, local

SOURCES: dict[str, SourceName] = {
    "calendar": "google_calendar",
    "classroom": "google_classroom",
    "gmail": "gmail",
}


@dataclass
class FakeSyncs:
    """Replaces CalendarService/ClassroomService/GmailService.sync with canned results."""

    session: AsyncSession
    calls: list[str] = field(default_factory=list)
    deadlines: list[float] = field(default_factory=list)
    new_ids: dict[str, list[uuid.UUID]] = field(default_factory=dict)
    changed_ids: dict[str, list[uuid.UUID]] = field(default_factory=dict)
    errors: dict[str, Exception] = field(default_factory=dict)
    # name -> error_code: return a failed result with that code (and record it on the state).
    failures: dict[str, str] = field(default_factory=dict)
    outcome: str = "succeeded"
    before: dict[str, Callable[[], Awaitable[None]]] = field(default_factory=dict)
    on_call: Callable[[str], None] | None = None

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name, cls in (
            ("calendar", CalendarService),
            ("classroom", ClassroomService),
            ("gmail", GmailService),
        ):
            monkeypatch.setattr(cls, "sync", self._make(name))

    def _make(self, name: str) -> Callable[..., Awaitable[list[SyncResult]]]:
        fake = self

        async def sync(
            service: Any, client: GoogleApiClient, *, deadline: float
        ) -> list[SyncResult]:
            fake.calls.append(name)
            fake.deadlines.append(deadline)
            if fake.on_call is not None:
                fake.on_call(name)
            if name in fake.before:
                await fake.before[name]()
            if name in fake.errors:
                raise fake.errors[name]
            integration = await client.integration()
            resource = "calendar:primary" if name == "calendar" else name
            if name in fake.failures:
                code = fake.failures[name]
                failed = await fake.session.scalar(
                    select(IntegrationSyncState).where(
                        IntegrationSyncState.integration_id == integration.id,
                        IntegrationSyncState.resource == resource,
                    )
                )
                if failed is None:
                    failed = IntegrationSyncState(
                        integration_id=integration.id, user_id=service.user_id, resource=resource
                    )
                    fake.session.add(failed)
                failed.last_attempt_at = service.now()
                failed.last_error = code
                await fake.session.commit()
                return [
                    SyncResult.model_validate(
                        {
                            "source": SOURCES[name],
                            "resource": resource,
                            "outcome": "failed",
                            "error_code": code,
                            "finished_at": service.now(),
                        }
                    )
                ]
            state = await fake.session.scalar(
                select(IntegrationSyncState).where(
                    IntegrationSyncState.integration_id == integration.id,
                    IntegrationSyncState.resource == resource,
                )
            )
            if state is None:
                state = IntegrationSyncState(
                    integration_id=integration.id, user_id=service.user_id, resource=resource
                )
                fake.session.add(state)
            state.last_attempt_at = service.now()
            state.last_success_at = service.now()
            state.last_error = None
            await fake.session.commit()
            return [
                SyncResult.model_validate(
                    {
                        "source": SOURCES[name],
                        "resource": resource,
                        "outcome": fake.outcome,
                        "new_item_ids": fake.new_ids.get(name, []),
                        "changed_item_ids": fake.changed_ids.get(name, []),
                        "finished_at": service.now(),
                    }
                )
            ]

        return sync


@dataclass
class Clock:
    value: datetime = FIXED_NOW

    def __call__(self) -> datetime:
        return self.value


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


async def link_telegram(session: AsyncSession, user: User) -> int:
    chat_id = uuid.uuid4().int % 10**12 + 1
    session.add(
        TelegramAccount(
            user_id=user.id,
            telegram_user_id=chat_id,
            telegram_chat_id=chat_id,
            is_active=True,
            linked_at=FIXED_NOW,
        )
    )
    await session.commit()
    return chat_id


def coordinator(
    session: AsyncSession,
    settings: Settings,
    user: User | uuid.UUID,
    *,
    bot: FakeBot | None = None,
    now: Callable[[], datetime] = fixed_now,
) -> SyncCoordinator:
    user_id = user if isinstance(user, uuid.UUID) else user.id
    return SyncCoordinator(session, settings, user_id, now=now, bot=bot)


async def notification_count(session: AsyncSession, user: User) -> int:
    return int(
        await session.scalar(
            select(func.count()).select_from(Notification).where(Notification.user_id == user.id)
        )
        or 0
    )


async def integration_of(session: AsyncSession, user: User) -> Integration:
    row = await session.scalar(
        select(Integration)
        .where(Integration.user_id == user.id)
        .execution_options(populate_existing=True)
    )
    assert row is not None
    return row


# --- service selection ---------------------------------------------------------------------


async def test_runs_only_granted_services(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    await connect_google(db_session, user, settings, services=["calendar", "gmail"])

    report = await coordinator(db_session, settings, user).sync()

    assert fakes.calls == ["calendar", "gmail"]
    outcomes = {r.source: (r.outcome, r.error_code) for r in report.results}
    assert outcomes["google_classroom"] == ("skipped", "insufficient_scope")
    assert outcomes["google_calendar"] == ("succeeded", None)
    assert outcomes["gmail"] == ("succeeded", None)
    assert report.started_at == FIXED_NOW and report.notifications_sent == 0
    integration = await integration_of(db_session, user)
    assert integration.last_synced_at is not None
    assert ensure_aware(integration.last_synced_at) == FIXED_NOW


async def test_requested_services_only(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    await connect_google(db_session, user, settings)
    report = await coordinator(db_session, settings, user).sync(["gmail"])
    assert fakes.calls == ["gmail"]
    assert [r.source for r in report.results] == ["gmail"]


async def test_not_connected_raises(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    with pytest.raises(IntegrationNotConnectedError):
        await coordinator(db_session, settings, user).sync()
    assert fakes.calls == []


async def test_budget_is_respected(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    await connect_google(db_session, user, settings)
    sync = coordinator(db_session, settings, user)
    ticks = {"now": 1000.0}
    sync.monotonic = lambda: ticks["now"]

    def spend(name: str) -> None:
        if name == "calendar":
            ticks["now"] += 31.0  # calendar used up the whole budget

    fakes.on_call = spend
    report = await sync.sync(budget_seconds=30.0)

    assert fakes.calls == ["calendar"]
    assert fakes.deadlines == [1030.0]
    skipped = [(r.source, r.outcome, r.error_code) for r in report.results[1:]]
    assert skipped == [
        ("google_classroom", "skipped", "budget_exhausted"),
        ("gmail", "skipped", "budget_exhausted"),
    ]


async def test_default_budget_comes_from_settings(
    db_session: AsyncSession, user: User, fakes: FakeSyncs
) -> None:
    settings = google_settings(google_sync_budget_seconds=42)
    await connect_google(db_session, user, settings)
    sync = coordinator(db_session, settings, user)
    sync.monotonic = lambda: 10.0
    await sync.sync(["calendar"])
    assert fakes.deadlines == [52.0]


async def test_last_synced_at_not_set_when_nothing_succeeded(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    await connect_google(db_session, user, settings)
    fakes.outcome = "failed"
    await coordinator(db_session, settings, user).sync()
    assert (await integration_of(db_session, user)).last_synced_at is None


async def test_unexpected_service_error_becomes_failed_result(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    await connect_google(db_session, user, settings)
    fakes.errors["calendar"] = ExternalServiceError("boom")
    report = await coordinator(db_session, settings, user).sync()
    assert fakes.calls == ["calendar", "classroom", "gmail"]
    assert (report.results[0].outcome, report.results[0].error_code) == (
        "failed",
        "external_service_error",
    )


async def test_raised_reauthorization_becomes_result_and_stops_the_run(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    await connect_google(db_session, user, settings)
    fakes.errors["calendar"] = ReauthorizationRequiredError("reconnect")
    report = await coordinator(db_session, settings, user).sync()
    assert fakes.calls == ["calendar"]
    assert [(r.resource, r.outcome, r.error_code) for r in report.results] == [
        ("calendar", "failed", "reauthorization_required"),
        ("classroom", "skipped", "reauthorization_required"),
        ("gmail", "skipped", "reauthorization_required"),
    ]


async def test_deadlines_are_refreshed_after_sync(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    await connect_google(db_session, user, settings)

    async def store_coursework() -> None:
        await add_coursework(db_session, user, "cw-1", "Lab", due_at=FIXED_NOW + timedelta(days=1))

    fakes.before["classroom"] = store_coursework
    await coordinator(db_session, settings, user).sync()
    rows = (await db_session.scalars(select(ExtractedDeadline))).all()
    assert [r.source_external_id for r in rows] == ["cw-1"]


async def test_reauthorization_result_skips_the_rest_and_keeps_earlier_results(
    db_session: AsyncSession,
    settings: Settings,
    user: User,
    fakes: FakeSyncs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await connect_google(db_session, user, settings)
    refreshes: list[int] = []
    original = DeadlineService.refresh

    async def counting(self: DeadlineService) -> list[uuid.UUID]:
        refreshes.append(1)
        return await original(self)

    monkeypatch.setattr(DeadlineService, "refresh", counting)
    fakes.failures["classroom"] = "reauthorization_required"
    report = await coordinator(db_session, settings, user).sync()
    assert fakes.calls == ["calendar", "classroom"]
    assert [(r.resource, r.outcome, r.error_code) for r in report.results] == [
        ("calendar:primary", "succeeded", None),
        ("classroom", "failed", "reauthorization_required"),
        ("gmail", "skipped", "reauthorization_required"),
    ]
    assert refreshes == [1]  # deadlines still refreshed
    # The calendar success still counts.
    assert (await integration_of(db_session, user)).last_synced_at is not None


async def test_reauthorization_is_reported_the_same_for_one_or_all_services(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    await connect_google(db_session, user, settings)
    fakes.failures["calendar"] = "reauthorization_required"
    one = await coordinator(db_session, settings, user).sync(["calendar"])
    every = await coordinator(db_session, settings, user).sync()
    assert [(r.outcome, r.error_code) for r in one.results] == [
        ("failed", "reauthorization_required")
    ]
    assert [(r.outcome, r.error_code) for r in every.results] == [
        ("failed", "reauthorization_required"),
        ("skipped", "reauthorization_required"),
        ("skipped", "reauthorization_required"),
    ]
    assert fakes.calls == ["calendar", "calendar"]


async def test_end_to_end_revoked_token_calls_token_endpoint_once(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    await connect_google(db_session, user, settings, expires_at=FIXED_NOW - timedelta(minutes=1))
    http = FakeHttp().add("POST", GOOGLE_TOKEN_URL, status=400, json={"error": "invalid_grant"})
    with use_google(http):
        report = await coordinator(db_session, settings, user).sync()
    assert len(http.calls("POST", "/token")) == 1
    assert [(r.source, r.outcome, r.error_code) for r in report.results] == [
        ("google_calendar", "failed", "reauthorization_required"),
        ("google_classroom", "skipped", "reauthorization_required"),
        ("gmail", "skipped", "reauthorization_required"),
    ]
    integration = await integration_of(db_session, user)
    assert integration.status == IntegrationStatus.ERROR

    # ensure_fresh now answers from the stored state: no network at all.
    with use_google(http):
        status = await coordinator(db_session, settings, user).ensure_fresh("gmail")
    assert (status.freshness, status.error_code) == ("error", "reauthorization_required")
    assert len(http.calls("POST", "/token")) == 1 and len(http.requests) == 1


# --- notifications -----------------------------------------------------------------------


async def seed_updates(session: AsyncSession, user: User, fakes: FakeSyncs) -> None:
    work = await add_coursework(
        session, user, "cw-1", "Lab <report>", due_at=FIXED_NOW + timedelta(days=1)
    )
    done = await add_coursework(
        session,
        user,
        "cw-done",
        "Already done",
        due_at=FIXED_NOW + timedelta(days=1),
        submission_state="TURNED_IN",
    )
    important = await add_email(
        session,
        user,
        "m1",
        "Exam <b>moved</b>",
        snippet="SECRET-SNIPPET-TEXT",
        sender="Prof <prof@example.edu>",
        important=True,
    )
    boring = await add_email(session, user, "m2", "Newsletter", important=False)
    await add_email(
        session, user, "m3", "Form submission deadline", snippet="due tomorrow 11:59 PM"
    )
    soon = await add_event(session, user, "soon", "Team sync", local(2026, 12, 23, 10, 0))
    cancelled = await add_event(
        session, user, "gone", "Seminar", local(2026, 12, 24, 10, 0), status="cancelled"
    )
    far = await add_event(session, user, "far", "Far away", local(2027, 1, 10, 10, 0))
    await add_event(
        session,
        user,
        "dl",
        "Visa form",
        FIXED_NOW + timedelta(days=2),
        category=EventCategory.DEADLINE,
        category_source="calendar",
    )
    fakes.new_ids = {"classroom": [work.id, done.id], "gmail": [important.id, boring.id]}
    fakes.changed_ids = {"calendar": [soon.id, cancelled.id, far.id]}


async def test_notifications_are_sent_once(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    await connect_google(db_session, user, settings)
    chat_id = await link_telegram(db_session, user)
    await seed_updates(db_session, user, fakes)
    bot = FakeBot()

    report = await coordinator(db_session, settings, user, bot=bot).sync(notify=True)

    rows = (
        await db_session.scalars(select(Notification).where(Notification.user_id == user.id))
    ).all()
    types = sorted(r.notification_type.value for r in rows)
    assert types == sorted(
        [
            NotificationType.ASSIGNMENT.value,
            NotificationType.EMAIL.value,
            NotificationType.CALENDAR_CHANGE.value,
            NotificationType.CALENDAR_CHANGE.value,
            NotificationType.DEADLINE.value,  # email "due tomorrow 11:59 PM" (0.65)
            NotificationType.DEADLINE.value,  # deadline calendar (0.8)
        ]
    )
    assert report.notifications_sent == 6 == len(bot.texts)
    assert all(r.status == NotificationStatus.SENT for r in rows)
    assert all(c["chat_id"] == chat_id for c in bot.sent())
    keys = {r.dedupe_key for r in rows}
    assert {k.split(":")[0] for k in keys if k} == {"assignment", "email", "calendar", "deadline"}

    text = "\n".join(bot.texts)
    assert "Lab &lt;report&gt;" in text and "Lab <report>" not in text
    assert "Exam &lt;b&gt;moved&lt;/b&gt;" in text
    assert "Prof &lt;prof@example.edu&gt;" in text
    assert "SECRET-SNIPPET-TEXT" not in text
    assert "Newsletter" not in text and "Already done" not in text
    assert "Far away" not in text
    assert "Event cancelled" in text

    # A retried sync with the same results never repeats a message.
    again = await coordinator(db_session, settings, user, bot=bot).sync(notify=True)
    assert again.notifications_sent == 0
    assert len(bot.texts) == 6
    assert await notification_count(db_session, user) == 6


async def test_calendar_change_key_follows_new_time(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    await connect_google(db_session, user, settings)
    await link_telegram(db_session, user)
    event = await add_event(db_session, user, "e", "Standup", local(2026, 12, 23, 10, 0))
    fakes.changed_ids = {"calendar": [event.id]}
    bot = FakeBot()
    await coordinator(db_session, settings, user, bot=bot).sync(["calendar"], notify=True)
    event.starts_at = local(2026, 12, 23, 11, 0)
    event.ends_at = local(2026, 12, 23, 12, 0)
    await db_session.commit()
    await coordinator(db_session, settings, user, bot=bot).sync(["calendar"], notify=True)
    assert len(bot.texts) == 2
    assert "11:00" in bot.texts[1]


async def test_notification_cap_with_summary(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    await connect_google(db_session, user, settings)
    await link_telegram(db_session, user)
    ids = [
        (await add_coursework(db_session, user, f"cw-{i:02d}", f"Work {i:02d}", due_at=None)).id
        for i in range(15)
    ]
    fakes.new_ids = {"classroom": ids}
    bot = FakeBot()

    report = await coordinator(db_session, settings, user, bot=bot).sync(notify=True)

    assert report.notifications_sent == 11
    assert len(bot.texts) == 11
    assert "5 more updates" in bot.texts[-1]
    assert "Work 09" in bot.texts[9] and "Work 10" not in "\n".join(bot.texts[:10])

    again = await coordinator(db_session, settings, user, bot=bot).sync(notify=True)
    assert again.notifications_sent == 0
    assert len(bot.texts) == 11


async def test_unlinked_telegram_is_skipped_silently(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    await connect_google(db_session, user, settings)
    await seed_updates(db_session, user, fakes)
    bot = FakeBot()
    report = await coordinator(db_session, settings, user, bot=bot).sync(notify=True)
    assert report.notifications_sent == 0
    assert bot.calls == []
    assert await notification_count(db_session, user) == 0
    assert all(r.outcome == "succeeded" for r in report.results)


async def test_notify_false_or_no_bot_sends_nothing(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    await connect_google(db_session, user, settings)
    await link_telegram(db_session, user)
    await seed_updates(db_session, user, fakes)
    bot = FakeBot()
    await coordinator(db_session, settings, user, bot=bot).sync()
    await coordinator(db_session, settings, user).sync(notify=True)
    assert bot.calls == []
    assert await notification_count(db_session, user) == 0


async def test_notifications_only_for_own_records_and_owner(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    other = await make_user(db_session)
    await link_telegram(db_session, other)
    await connect_google(db_session, user, settings)
    await link_telegram(db_session, user)
    theirs = await add_coursework(
        db_session, other, "cw-x", "Their work", due_at=FIXED_NOW + timedelta(days=1)
    )
    fakes.new_ids = {"classroom": [theirs.id]}
    bot = FakeBot()
    report = await coordinator(db_session, settings, user, bot=bot).sync(notify=True)
    assert report.notifications_sent == 0
    assert bot.calls == []
    assert await notification_count(db_session, other) == 0


# --- ensure_fresh / status ---------------------------------------------------------------


async def test_ensure_fresh_skips_when_fresh_and_syncs_when_stale(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    await connect_google(db_session, user, settings)
    clock = Clock()

    status = await coordinator(db_session, settings, user, now=clock).ensure_fresh("gmail")
    assert fakes.calls == ["gmail"]  # never synced -> synced now
    assert status.freshness == "fresh" and status.source == "gmail"

    clock.value = FIXED_NOW + timedelta(minutes=10)
    status = await coordinator(db_session, settings, user, now=clock).ensure_fresh("gmail")
    assert fakes.calls == ["gmail"]
    assert status.freshness == "fresh"

    clock.value = FIXED_NOW + timedelta(minutes=settings.google_sync_stale_minutes + 1)
    status = await coordinator(db_session, settings, user, now=clock).ensure_fresh("gmail")
    assert fakes.calls == ["gmail", "gmail"]
    assert status.freshness == "fresh"
    assert status.last_success_at == clock.value


async def test_ensure_fresh_never_raises(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    uid = user.id  # ensure_fresh rolls back on errors, expiring loaded objects
    status = await coordinator(db_session, settings, uid).ensure_fresh("calendar")
    assert status.freshness == "not_connected"
    assert fakes.calls == []

    await connect_google(db_session, user, settings, services=["calendar"])
    status = await coordinator(db_session, settings, uid).ensure_fresh("gmail")
    assert status.freshness == "missing_scope"
    assert fakes.calls == []

    fakes.errors["calendar"] = ReauthorizationRequiredError("reconnect")
    status = await coordinator(db_session, settings, uid).ensure_fresh("calendar")
    assert status.freshness == "error"
    assert status.error_code == "reauthorization_required"

    fakes.errors["calendar"] = ExternalServiceError("down")
    status = await coordinator(db_session, settings, uid).ensure_fresh("calendar")
    # the failed service recorded no state in this fake: still never synced, no raise
    assert status.freshness == "never_synced"


async def test_ensure_fresh_does_not_sync_while_reauthorization_is_required(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    uid = user.id
    integration = await connect_google(db_session, user, settings)
    integration.status = IntegrationStatus.ERROR
    integration.last_error = "reauthorization_required"
    await db_session.commit()

    status = await coordinator(db_session, settings, uid).ensure_fresh("calendar")
    assert (status.freshness, status.error_code) == ("error", "reauthorization_required")
    assert fakes.calls == []

    # Another ERROR reason (not reauthorization) still tries to sync.
    integration = await integration_of(db_session, user)
    integration.last_error = "something_else"
    await db_session.commit()
    await coordinator(db_session, settings, uid).ensure_fresh("calendar")
    assert fakes.calls == ["calendar"]


async def test_ensure_fresh_treats_partial_classroom_run_as_fresh(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    integration = await connect_google(db_session, user, settings)
    db_session.add(
        IntegrationSyncState(
            integration_id=integration.id,
            user_id=user.id,
            resource="classroom",
            last_attempt_at=FIXED_NOW,
            last_success_at=FIXED_NOW,
            last_error="budget_exhausted",
            cursor="course:c1",
        )
    )
    await db_session.commit()
    clock = Clock(FIXED_NOW + timedelta(minutes=1))
    status = await coordinator(db_session, settings, user, now=clock).ensure_fresh("classroom")
    assert (status.freshness, status.error_code) == ("fresh", "budget_exhausted")
    assert fakes.calls == []

    # Stale by time: synced again (and resumes from its cursor inside the service).
    clock.value = FIXED_NOW + timedelta(minutes=settings.google_sync_stale_minutes + 1)
    await coordinator(db_session, settings, user, now=clock).ensure_fresh("classroom")
    assert fakes.calls == ["classroom"]


async def test_status_lists_resources(
    db_session: AsyncSession, settings: Settings, user: User, fakes: FakeSyncs
) -> None:
    assert await coordinator(db_session, settings, user).status() == []
    await connect_google(db_session, user, settings)
    await coordinator(db_session, settings, user).sync()
    items = {i.resource: i for i in await coordinator(db_session, settings, user).status()}
    assert set(items) == {"calendar:primary", "classroom", "gmail"}
    assert items["calendar:primary"].source == "google_calendar"
    assert all(i.freshness == "fresh" for i in items.values())
    other = await make_user(db_session)
    assert await coordinator(db_session, settings, other).status() == []


# --- end to end with FakeHttp ------------------------------------------------------------


async def test_end_to_end_classroom_sync_notifies_once(
    db_session: AsyncSession, settings: Settings, user: User
) -> None:
    await connect_google(
        db_session,
        user,
        settings,
        services=["classroom"],
        expires_at=FIXED_NOW + timedelta(days=30),
    )
    await link_telegram(db_session, user)
    http = FakeHttp()
    http.add(
        "GET",
        CLASSROOM_API + "/courses",
        json={"courses": [{"id": "c1", "name": "CSE 101", "courseState": "ACTIVE"}]},
    )
    base = CLASSROOM_API + "/courses/c1"
    http.add(
        "GET",
        base + "/courseWork",
        json={
            "courseWork": [
                {
                    "id": "w1",
                    "title": "Problem set 1",
                    "state": "PUBLISHED",
                    "workType": "ASSIGNMENT",
                    "alternateLink": "https://classroom.google.com/w/w1",
                    "creationTime": "2026-12-20T00:00:00Z",
                    "updateTime": "2026-12-20T00:00:00Z",
                    "dueDate": {"year": 2026, "month": 12, "day": 24},
                    "dueTime": {"hours": 17, "minutes": 0},
                }
            ]
        },
    )
    http.add(
        "GET",
        base + "/courseWork/-/studentSubmissions",
        json={"studentSubmissions": [{"id": "s1", "courseWorkId": "w1", "state": "CREATED"}]},
    )
    http.add("GET", base + "/announcements", json={"announcements": []})
    bot = FakeBot()

    with use_google(http):
        report = await coordinator(db_session, settings, user, bot=bot).sync(notify=True)
        again = await coordinator(db_session, settings, user, bot=bot).sync(notify=True)

    classroom = [r for r in report.results if r.source == "google_classroom"]
    assert classroom and classroom[0].outcome == "succeeded"
    skipped = {r.source: r.error_code for r in report.results if r.outcome == "skipped"}
    assert skipped == {"google_calendar": "insufficient_scope", "gmail": "insufficient_scope"}
    deadlines = (await db_session.scalars(select(ExtractedDeadline))).all()
    assert [d.source_external_id for d in deadlines] == ["w1"]
    # one assignment notification; the deadline for the same coursework is not repeated
    assert report.notifications_sent == 1
    assert "Problem set 1" in bot.texts[0] and "CSE 101" in bot.texts[0]
    assert again.notifications_sent == 0 and len(bot.texts) == 1
    records = await db_session.scalar(
        select(func.count())
        .select_from(ExtractedDeadline)
        .where(ExtractedDeadline.user_id == user.id)
    )
    assert records == 1


# --- deadline notification filters and failure isolation --------------------------------------


async def add_deadline(
    session: AsyncSession,
    user: User,
    key: str,
    title: str,
    *,
    due_at: datetime,
    confidence: float,
    verification: DeadlineVerification = DeadlineVerification.INFERRED,
) -> ExtractedDeadline:
    row = ExtractedDeadline(
        user_id=user.id,
        source=DataSource.GMAIL,
        source_external_id=key,
        extractor="email_date_pattern",
        title=title,
        due_at=due_at,
        confidence=confidence,
        verification=verification,
        extracted_at=FIXED_NOW,
    )
    session.add(row)
    await session.commit()
    return row


def new_deadlines(monkeypatch: pytest.MonkeyPatch, rows: list[ExtractedDeadline]) -> None:
    ids = [r.id for r in rows]

    async def refresh(self: DeadlineService, *args: Any, **kwargs: Any) -> list[uuid.UUID]:
        return ids

    monkeypatch.setattr(DeadlineService, "refresh", refresh)


async def test_deadline_notifications_skip_low_confidence_and_far_deadlines(
    db_session: AsyncSession,
    settings: Settings,
    user: User,
    fakes: FakeSyncs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await connect_google(db_session, user, settings)
    await link_telegram(db_session, user)
    soon = FIXED_NOW + timedelta(days=1)
    rows = [
        await add_deadline(db_session, user, "low", "Low confidence", due_at=soon, confidence=0.4),
        await add_deadline(
            db_session,
            user,
            "far",
            "Far inferred",
            due_at=FIXED_NOW + timedelta(days=10),
            confidence=0.9,
        ),
        await add_deadline(
            db_session,
            user,
            "far-v",
            "Far verified",
            due_at=FIXED_NOW + timedelta(days=10),
            confidence=1.0,
            verification=DeadlineVerification.VERIFIED,
        ),
        await add_deadline(
            db_session,
            user,
            "past",
            "Already past",
            due_at=FIXED_NOW - timedelta(hours=1),
            confidence=0.9,
        ),
        await add_deadline(
            db_session,
            user,
            "low-v",
            "Verified low",
            due_at=soon,
            confidence=0.1,
            verification=DeadlineVerification.VERIFIED,
        ),
        await add_deadline(
            db_session, user, "ok", "Confident inferred", due_at=soon, confidence=0.6
        ),
    ]
    new_deadlines(monkeypatch, rows)
    bot = FakeBot()

    report = await coordinator(db_session, settings, user, bot=bot).sync(["gmail"], notify=True)

    text = "\n".join(bot.texts)
    assert report.notifications_sent == 2 == len(bot.texts)
    assert "Verified low" in text and "Confident inferred" in text  # threshold is inclusive
    for skipped in ("Low confidence", "Far inferred", "Far verified", "Already past"):
        assert skipped not in text
    assert "(inferred, confidence 60%)" in text


async def test_failing_notify_does_not_fail_the_sync(
    db_session: AsyncSession,
    settings: Settings,
    user: User,
    fakes: FakeSyncs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await connect_google(db_session, user, settings)
    await link_telegram(db_session, user)

    async def broken(self: SyncCoordinator, *args: Any) -> int:
        raise RuntimeError("telegram exploded")

    monkeypatch.setattr(SyncCoordinator, "_notify", broken)
    report = await coordinator(db_session, settings, user, bot=FakeBot()).sync(notify=True)
    assert report.notifications_sent == 0
    assert [r.outcome for r in report.results] == ["succeeded"] * 3
    assert (await integration_of(db_session, user)).last_synced_at is not None


async def test_one_failing_draft_does_not_stop_the_others(
    db_session: AsyncSession,
    settings: Settings,
    user: User,
    fakes: FakeSyncs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await connect_google(db_session, user, settings)
    await link_telegram(db_session, user)
    soon = FIXED_NOW + timedelta(days=1)
    rows = [
        await add_deadline(
            db_session,
            user,
            f"d{i}",
            f"Deadline {i}",
            due_at=soon + timedelta(hours=i),
            confidence=1.0,
            verification=DeadlineVerification.VERIFIED,
        )
        for i in range(3)
    ]
    new_deadlines(monkeypatch, rows)
    original = NotificationService.notify

    async def flaky(self: NotificationService, draft: NotificationDraft) -> Notification:
        if "Deadline 1" in draft.message:
            raise RuntimeError("one bad draft")
        return await original(self, draft)

    monkeypatch.setattr(NotificationService, "notify", flaky)
    bot = FakeBot()
    report = await coordinator(db_session, settings, user, bot=bot).sync(["gmail"], notify=True)
    assert report.notifications_sent == 2
    text = "\n".join(bot.texts)
    assert "Deadline 0" in text and "Deadline 2" in text and "Deadline 1" not in text
    assert [r.outcome for r in report.results] == ["succeeded"]

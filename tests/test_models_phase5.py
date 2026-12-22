"""Phase 5 models (Google integration, external records, deadlines, sync state, weather cache)
on SQLite and, when $TEST_DATABASE_URL is set, on migrated PostgreSQL."""

import re
import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import DateTime, TextClause, Uuid, bindparam, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import BindParameter

from app.database.base import Base
from app.models import (
    CalendarEvent,
    DataSource,
    DeadlineStatus,
    DeadlineVerification,
    EventCategory,
    ExternalRecord,
    ExternalRecordType,
    ExtractedDeadline,
    Integration,
    IntegrationProvider,
    IntegrationSyncState,
    Notification,
    NotificationChannel,
    NotificationType,
    OAuthState,
    User,
    WeatherCache,
)
from tests.fakes import FIXED_NOW, make_user

# --- enums and metadata (no database) --------------------------------------------------------


@pytest.mark.parametrize(
    ("enum_cls", "values"),
    [
        (EventCategory, ["university", "work", "personal", "deadline", "other"]),
        (ExternalRecordType, ["course", "coursework", "announcement", "email"]),
        (DeadlineVerification, ["verified", "inferred"]),
        (DeadlineStatus, ["open", "dismissed", "confirmed"]),
    ],
)
def test_phase5_enum_values(enum_cls: Any, values: list[str]) -> None:
    assert [m.value for m in enum_cls] == values


def test_new_provider_and_notification_values() -> None:
    assert IntegrationProvider.GOOGLE.value == "google"
    assert {"assignment", "email", "deadline", "calendar_change"} <= {
        m.value for m in NotificationType
    }
    # The legacy per-service providers stay valid for existing rows.
    assert {"gmail", "google_calendar", "google_classroom"} <= {
        m.value for m in IntegrationProvider
    }


@pytest.mark.parametrize(
    ("model", "table_name"),
    [
        (OAuthState, "oauth_states"),
        (IntegrationSyncState, "integration_sync_states"),
        (ExternalRecord, "external_records"),
        (ExtractedDeadline, "extracted_deadlines"),
        (WeatherCache, "weather_cache"),
    ],
)
def test_models_registered_in_metadata(model: Any, table_name: str) -> None:
    assert model.__table__ is Base.metadata.tables[table_name]


@pytest.mark.parametrize(
    ("table_name", "columns"),
    [
        ("external_records", ["user_id", "source", "record_type", "external_id"]),
        ("extracted_deadlines", ["user_id", "source", "source_external_id", "extractor"]),
        ("integration_sync_states", ["integration_id", "resource"]),
        ("oauth_states", ["state_hash"]),
        ("weather_cache", ["cache_key"]),
    ],
)
def test_unique_key_columns(table_name: str, columns: list[str]) -> None:
    from sqlalchemy import UniqueConstraint

    table = Base.metadata.tables[table_name]
    (uq,) = (c for c in table.constraints if isinstance(c, UniqueConstraint))
    assert [c.name for c in uq.columns] == columns


@pytest.mark.parametrize(
    ("table_name", "column", "values"),
    [
        ("calendar_events", "category", {m.value for m in EventCategory}),
        ("oauth_states", "provider", {m.value for m in IntegrationProvider}),
        ("external_records", "source", {m.value for m in DataSource}),
        ("external_records", "record_type", {m.value for m in ExternalRecordType}),
        ("extracted_deadlines", "verification", {"verified", "inferred"}),
        ("extracted_deadlines", "status", {"open", "dismissed", "confirmed"}),
        ("integrations", "provider", {m.value for m in IntegrationProvider}),
    ],
)
def test_phase5_enum_columns_store_values(table_name: str, column: str, values: set[str]) -> None:
    col_type = Base.metadata.tables[table_name].c[column].type
    assert set(getattr(col_type, "enums", [])) == values
    assert getattr(col_type, "native_enum", True) is False


def test_oauth_state_stores_only_hash_and_encrypted_verifier() -> None:
    columns = set(Base.metadata.tables["oauth_states"].c.keys())
    assert {"state_hash", "encrypted_code_verifier"} <= columns
    assert not columns & {"state", "code_verifier", "code"}


def test_external_records_never_hold_a_body_column() -> None:
    columns = set(Base.metadata.tables["external_records"].c.keys())
    assert not columns & {"body", "html", "raw", "payload"}


# --- helpers ---------------------------------------------------------------------------------


async def add_integration(
    session: AsyncSession, user: User, provider: IntegrationProvider = IntegrationProvider.GOOGLE
) -> Integration:
    integration = Integration(user_id=user.id, provider=provider)
    session.add(integration)
    await session.commit()
    return integration


def record(user: User, integration: Integration | None = None, **values: Any) -> ExternalRecord:
    fields: dict[str, Any] = {
        "user_id": user.id,
        "integration_id": integration.id if integration else None,
        "source": DataSource.GMAIL,
        "record_type": ExternalRecordType.EMAIL,
        "external_id": "msg-1",
        "title": "Subject",
        "first_seen_at": FIXED_NOW,
        "last_seen_at": FIXED_NOW,
    }
    fields.update(values)
    return ExternalRecord(**fields)


def deadline(user: User, **values: Any) -> ExtractedDeadline:
    fields: dict[str, Any] = {
        "user_id": user.id,
        "source": DataSource.GMAIL,
        "source_external_id": "msg-1",
        "extractor": "email_date_pattern",
        "title": "Report due",
        "due_at": FIXED_NOW + timedelta(days=2),
        "confidence": 0.6,
        "verification": DeadlineVerification.INFERRED,
        "extracted_at": FIXED_NOW,
    }
    fields.update(values)
    return ExtractedDeadline(**fields)


def event(user: User, **values: Any) -> CalendarEvent:
    fields: dict[str, Any] = {
        "user_id": user.id,
        "title": "Lecture",
        "starts_at": FIXED_NOW,
        "ends_at": FIXED_NOW + timedelta(hours=1),
    }
    fields.update(values)
    return CalendarEvent(**fields)


async def expect_integrity_error(session: AsyncSession, obj: Any, match: str | None = None) -> None:
    session.add(obj)
    with pytest.raises(IntegrityError, match=match):
        await session.commit()
    await session.rollback()


async def count_rows(session: AsyncSession, model: Any, user_id: uuid.UUID) -> int:
    return int(
        await session.scalar(
            select(func.count()).select_from(model).where(model.user_id == user_id)
        )
        or 0
    )


_UUID_PARAMS = ("id", "u", "i", "r")


def sql(statement: str) -> TextClause:
    """Raw SQL with typed parameters, so UUIDs and datetimes bind on SQLite and Postgres."""
    clause = text(statement)
    names = set(re.findall(r":(\w+)", statement))
    params: list[BindParameter[Any]] = [
        bindparam(name, type_=Uuid()) for name in _UUID_PARAMS if name in names
    ]
    if "now" in names:
        params.append(bindparam("now", type_=DateTime(timezone=True)))
    return clause.bindparams(*params)


# --- defaults --------------------------------------------------------------------------------


async def test_orm_defaults(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    integration = await add_integration(db_session, user)
    ev = event(user)
    rec = record(user, integration)
    dl = deadline(user)
    state = IntegrationSyncState(integration_id=integration.id, user_id=user.id, resource="gmail")
    oauth = OAuthState(
        user_id=user.id,
        provider=IntegrationProvider.GOOGLE,
        state_hash="a" * 64,
        encrypted_code_verifier="cipher",
        expires_at=FIXED_NOW + timedelta(minutes=10),
    )
    db_session.add_all([ev, rec, dl, state, oauth])
    await db_session.commit()
    for obj in (integration, ev, rec, dl, state, oauth):
        await db_session.refresh(obj)

    assert integration.settings == {}
    assert ev.category is EventCategory.OTHER
    assert ev.category_source == "default"
    assert ev.status == "confirmed"
    assert ev.calendar_id is None and ev.recurring_event_id is None
    assert rec.data == {} and rec.due_has_time is False and rec.removed_at is None
    assert dl.status is DeadlineStatus.OPEN and dl.due_has_time is True
    assert state.consecutive_failures == 0 and state.items_synced == 0
    assert state.cursor is None and state.lease_expires_at is None
    assert oauth.requested_scopes == [] and oauth.used_at is None
    assert oauth.created_at is not None


async def test_server_defaults_without_orm(db_session: AsyncSession) -> None:
    """Rows written by plain SQL (e.g. a migration backfill) get the same defaults."""
    user = await make_user(db_session)
    integration_id, event_id, record_id, deadline_id = (uuid.uuid4() for _ in range(4))
    params = {"u": user.id, "now": FIXED_NOW}
    await db_session.execute(
        sql("INSERT INTO integrations (id, user_id, provider) VALUES (:id, :u, 'google')"),
        {**params, "id": integration_id},
    )
    await db_session.execute(
        sql(
            "INSERT INTO calendar_events (id, user_id, title, starts_at, ends_at) "
            "VALUES (:id, :u, 'e', :now, :now)"
        ),
        {**params, "id": event_id},
    )
    await db_session.execute(
        sql(
            "INSERT INTO external_records (id, user_id, source, record_type, external_id, title, "
            "first_seen_at, last_seen_at) VALUES (:id, :u, 'gmail', 'email', 'x', 't', :now, :now)"
        ),
        {**params, "id": record_id},
    )
    await db_session.execute(
        sql(
            "INSERT INTO extracted_deadlines (id, user_id, source, source_external_id, extractor, "
            "title, due_at, confidence, verification, extracted_at) "
            "VALUES (:id, :u, 'gmail', 'x', 'e', 't', :now, 0.5, 'inferred', :now)"
        ),
        {**params, "id": deadline_id},
    )
    await db_session.commit()

    loaded_integration = await db_session.get(Integration, integration_id)
    loaded_event = await db_session.get(CalendarEvent, event_id)
    loaded_record = await db_session.get(ExternalRecord, record_id)
    loaded_deadline = await db_session.get(ExtractedDeadline, deadline_id)
    assert loaded_integration is not None and loaded_integration.settings == {}
    assert loaded_event is not None
    assert loaded_event.category is EventCategory.OTHER
    assert (loaded_event.category_source, loaded_event.status) == ("default", "confirmed")
    assert loaded_record is not None and loaded_record.data == {}
    assert loaded_record.due_has_time is False
    assert loaded_deadline is not None and loaded_deadline.status is DeadlineStatus.OPEN


async def test_json_columns_round_trip(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    integration = await add_integration(db_session, user)
    integration.settings = {"calendar_categories": {"primary": "work", "uni@group": "university"}}
    rec = record(user, integration, data={"labels": ["IMPORTANT"], "course": {"name": "Math"}})
    cache = WeatherCache(
        cache_key="forecast:23.8103,90.4125:Asia/Dhaka",
        payload={"daily": {"temperature_2m_max": [30.5]}},
        fetched_at=FIXED_NOW,
        expires_at=FIXED_NOW + timedelta(minutes=30),
    )
    db_session.add_all([rec, cache])
    await db_session.commit()
    db_session.expunge_all()

    loaded = await db_session.get(Integration, integration.id)
    assert loaded is not None
    assert loaded.settings["calendar_categories"]["uni@group"] == "university"
    loaded_record = await db_session.get(ExternalRecord, rec.id)
    assert loaded_record is not None and loaded_record.data["course"] == {"name": "Math"}
    loaded_cache = await db_session.scalar(
        select(WeatherCache).where(WeatherCache.cache_key == cache.cache_key)
    )
    assert loaded_cache is not None
    assert loaded_cache.payload == {"daily": {"temperature_2m_max": [30.5]}}


async def test_new_enum_values_persist(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await add_integration(db_session, user, IntegrationProvider.GOOGLE)
    for kind in (
        NotificationType.ASSIGNMENT,
        NotificationType.EMAIL,
        NotificationType.DEADLINE,
        NotificationType.CALENDAR_CHANGE,
    ):
        db_session.add(
            Notification(
                user_id=user.id,
                channel=NotificationChannel.TELEGRAM,
                notification_type=kind,
                title="t",
                message="m",
            )
        )
    for category in EventCategory:
        db_session.add(event(user, category=category, external_id=f"ev-{category.value}"))
    await db_session.commit()
    stored = set(
        (
            await db_session.scalars(
                select(Notification.notification_type).where(Notification.user_id == user.id)
            )
        ).all()
    )
    assert stored == {"assignment", "email", "deadline", "calendar_change"}
    categories = set(
        (
            await db_session.scalars(
                select(CalendarEvent.category).where(CalendarEvent.user_id == user.id)
            )
        ).all()
    )
    assert categories == set(EventCategory)


# --- unique keys -----------------------------------------------------------------------------


async def test_external_record_unique_per_user_source_type_id(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    user_id = user.id
    other = await make_user(db_session)
    db_session.add_all(
        [
            record(user),
            record(other),  # another user
            record(user, record_type=ExternalRecordType.ANNOUNCEMENT),  # another type
            record(
                user,
                source=DataSource.GOOGLE_CLASSROOM,
                record_type=ExternalRecordType.EMAIL,
            ),  # another source
            record(user, external_id="msg-2"),
        ]
    )
    await db_session.commit()
    await expect_integrity_error(db_session, record(user, title="duplicate"))
    assert await count_rows(db_session, ExternalRecord, user_id) == 4


async def test_extracted_deadline_unique_per_extractor(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    user_id = user.id
    other = await make_user(db_session)
    db_session.add_all(
        [
            deadline(user),
            deadline(other),
            deadline(user, extractor="classroom_due_date"),
            deadline(user, source_external_id="msg-2"),
            deadline(user, source=DataSource.GOOGLE_CALENDAR),
        ]
    )
    await db_session.commit()
    await expect_integrity_error(db_session, deadline(user, title="again"))
    assert await count_rows(db_session, ExtractedDeadline, user_id) == 4


async def test_sync_state_unique_per_integration_resource(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    integration = await add_integration(db_session, user)
    other_integration = await add_integration(db_session, user, IntegrationProvider.GITHUB)
    db_session.add_all(
        [
            IntegrationSyncState(integration_id=integration.id, user_id=user.id, resource="gmail"),
            IntegrationSyncState(
                integration_id=integration.id, user_id=user.id, resource="calendar:primary"
            ),
            IntegrationSyncState(
                integration_id=other_integration.id, user_id=user.id, resource="gmail"
            ),
        ]
    )
    await db_session.commit()
    await expect_integrity_error(
        db_session,
        IntegrationSyncState(integration_id=integration.id, user_id=user.id, resource="gmail"),
    )


async def test_oauth_state_hash_unique_across_users(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    other = await make_user(db_session)

    def state(owner: User, state_hash: str) -> OAuthState:
        return OAuthState(
            user_id=owner.id,
            provider=IntegrationProvider.GOOGLE,
            state_hash=state_hash,
            encrypted_code_verifier="cipher",
            expires_at=FIXED_NOW,
        )

    db_session.add_all([state(user, "a" * 64), state(user, "b" * 64)])
    await db_session.commit()
    await expect_integrity_error(db_session, state(other, "a" * 64))


async def test_weather_cache_key_unique(db_session: AsyncSession) -> None:
    def entry() -> WeatherCache:
        return WeatherCache(
            cache_key="geocode:dhaka", payload={}, fetched_at=FIXED_NOW, expires_at=FIXED_NOW
        )

    db_session.add(entry())
    await db_session.commit()
    await expect_integrity_error(db_session, entry())


# --- checks ----------------------------------------------------------------------------------


@pytest.mark.parametrize("confidence", [0.0, 0.5, 1.0])
async def test_confidence_bounds_accepted(db_session: AsyncSession, confidence: float) -> None:
    user = await make_user(db_session)
    db_session.add(deadline(user, confidence=confidence))
    await db_session.commit()


@pytest.mark.parametrize("confidence", [-0.01, 1.01, 2.0])
async def test_confidence_out_of_range_rejected(
    db_session: AsyncSession, confidence: float
) -> None:
    user = await make_user(db_session)
    await expect_integrity_error(
        db_session, deadline(user, confidence=confidence), "ck_extracted_deadlines_confidence_range"
    )


@pytest.mark.parametrize(
    ("statement", "constraint"),
    [
        (
            "INSERT INTO calendar_events (id, user_id, title, starts_at, ends_at, category) "
            "VALUES (:id, :u, 'e', :now, :now, 'school')",
            "ck_calendar_events_event_category",
        ),
        (
            "INSERT INTO calendar_events (id, user_id, title, starts_at, ends_at, category) "
            "VALUES (:id, :u, 'e', :now, :now, 'OTHER')",
            "ck_calendar_events_event_category",
        ),
        (
            "INSERT INTO integrations (id, user_id, provider) VALUES (:id, :u, 'GOOGLE')",
            "ck_integrations_integration_provider",
        ),
        (
            "INSERT INTO notifications (id, user_id, channel, notification_type, title, message) "
            "VALUES (:id, :u, 'telegram', 'homework', 't', 'm')",
            "ck_notifications_notification_type",
        ),
        (
            "INSERT INTO oauth_states (id, user_id, provider, state_hash, "
            "encrypted_code_verifier, expires_at) VALUES (:id, :u, 'facebook', 'h', 'v', :now)",
            "ck_oauth_states_oauth_state_provider",
        ),
        (
            "INSERT INTO external_records (id, user_id, source, record_type, external_id, title, "
            "first_seen_at, last_seen_at) "
            "VALUES (:id, :u, 'outlook', 'email', 'x', 't', :now, :now)",
            "ck_external_records_external_record_source",
        ),
        (
            "INSERT INTO external_records (id, user_id, source, record_type, external_id, title, "
            "first_seen_at, last_seen_at) "
            "VALUES (:id, :u, 'gmail', 'thread', 'x', 't', :now, :now)",
            "ck_external_records_external_record_type",
        ),
        (
            "INSERT INTO extracted_deadlines (id, user_id, source, source_external_id, extractor, "
            "title, due_at, confidence, verification, extracted_at) "
            "VALUES (:id, :u, 'gmail', 'x', 'e', 't', :now, 0.5, 'guessed', :now)",
            "ck_extracted_deadlines_deadline_verification",
        ),
        (
            "INSERT INTO extracted_deadlines (id, user_id, source, source_external_id, extractor, "
            "title, due_at, confidence, verification, status, extracted_at) "
            "VALUES (:id, :u, 'gmail', 'x', 'e', 't', :now, 0.5, 'inferred', 'done', :now)",
            "ck_extracted_deadlines_deadline_status",
        ),
        (
            "INSERT INTO extracted_deadlines (id, user_id, source, source_external_id, extractor, "
            "title, due_at, confidence, verification, extracted_at) "
            "VALUES (:id, :u, 'outlook', 'x', 'e', 't', :now, 0.5, 'inferred', :now)",
            "ck_extracted_deadlines_deadline_source",
        ),
    ],
)
async def test_enum_checks_reject_unknown_values(
    db_session: AsyncSession, statement: str, constraint: str
) -> None:
    user = await make_user(db_session)
    with pytest.raises(IntegrityError, match=constraint):
        await db_session.execute(
            sql(statement), {"id": uuid.uuid4(), "u": user.id, "now": FIXED_NOW}
        )
    await db_session.rollback()


# --- foreign keys and cascades (database level) --------------------------------------------


async def populate(session: AsyncSession, user: User) -> tuple[Integration, ExternalRecord]:
    integration = await add_integration(session, user)
    rec = record(user, integration)
    ev = event(user, source=DataSource.GOOGLE_CALENDAR, external_id="ev-1")
    session.add_all([rec, ev])
    await session.flush()
    session.add_all(
        [
            deadline(user, external_record_id=rec.id),
            deadline(
                user,
                source=DataSource.GOOGLE_CALENDAR,
                source_external_id="ev-1",
                extractor="calendar_deadline_event",
                calendar_event_id=ev.id,
                confidence=1.0,
                verification=DeadlineVerification.VERIFIED,
            ),
            IntegrationSyncState(integration_id=integration.id, user_id=user.id, resource="gmail"),
            OAuthState(
                user_id=user.id,
                provider=IntegrationProvider.GOOGLE,
                state_hash=uuid.uuid4().hex,
                encrypted_code_verifier="cipher",
                expires_at=FIXED_NOW,
            ),
        ]
    )
    await session.commit()
    return integration, rec


PHASE5_USER_MODELS = (ExternalRecord, ExtractedDeadline, IntegrationSyncState, OAuthState)


async def test_user_delete_cascades_phase5_rows(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    keep = await make_user(db_session)
    user_id, keep_id = user.id, keep.id
    await populate(db_session, user)
    await populate(db_session, keep)

    await db_session.execute(sql("DELETE FROM users WHERE id = :id"), {"id": user.id})
    await db_session.commit()

    for model in PHASE5_USER_MODELS:
        assert await count_rows(db_session, model, user_id) == 0, model
        assert await count_rows(db_session, model, keep_id) > 0, model
    assert await count_rows(db_session, ExtractedDeadline, keep_id) == 2


async def test_integration_delete_nulls_records_and_cascades_sync_state(
    db_session: AsyncSession,
) -> None:
    user = await make_user(db_session)
    user_id = user.id
    integration, rec = await populate(db_session, user)

    await db_session.execute(sql("DELETE FROM integrations WHERE id = :id"), {"id": integration.id})
    await db_session.commit()
    db_session.expunge_all()

    loaded = await db_session.get(ExternalRecord, rec.id)
    assert loaded is not None and loaded.integration_id is None
    assert await count_rows(db_session, IntegrationSyncState, user_id) == 0
    assert await count_rows(db_session, ExtractedDeadline, user_id) == 2  # untouched


async def test_external_record_delete_cascades_its_deadlines(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    _, rec = await populate(db_session, user)

    await db_session.execute(sql("DELETE FROM external_records WHERE id = :id"), {"id": rec.id})
    await db_session.commit()

    remaining = (
        await db_session.scalars(
            select(ExtractedDeadline.extractor).where(ExtractedDeadline.user_id == user.id)
        )
    ).all()
    assert list(remaining) == ["calendar_deadline_event"]


async def test_calendar_event_delete_cascades_its_deadlines(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await populate(db_session, user)

    await db_session.execute(sql("DELETE FROM calendar_events WHERE user_id = :u"), {"u": user.id})
    await db_session.commit()

    remaining = (
        await db_session.scalars(
            select(ExtractedDeadline.extractor).where(ExtractedDeadline.user_id == user.id)
        )
    ).all()
    assert list(remaining) == ["email_date_pattern"]


async def test_foreign_keys_enforced(db_session: AsyncSession) -> None:
    await expect_integrity_error(
        db_session,
        IntegrationSyncState(integration_id=uuid.uuid4(), user_id=uuid.uuid4(), resource="gmail"),
    )

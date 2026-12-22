"""Credential encryption (Fernet, key rotation) and the encrypted Google credential store."""

import json
import uuid
from datetime import timedelta

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import Uuid, bindparam, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.crypto import CredentialCipher, CredentialDecryptionError
from app.integrations.errors import IntegrationNotConfiguredError, IntegrationNotConnectedError
from app.integrations.google.credentials import (
    REAUTH_ERROR,
    GoogleCredentials,
    GoogleCredentialStore,
)
from app.models import Integration, IntegrationProvider, IntegrationStatus, User
from tests.fakes import FIXED_NOW, make_user
from tests.google_fakes import (
    ACCESS_TOKEN,
    REFRESH_TOKEN,
    TEST_FERNET_KEY,
    TEST_FERNET_KEY_2,
    assert_no_secrets,
    google_settings,
)

SCOPES = ["https://www.googleapis.com/auth/calendar.readonly"]
NEW_ACCESS_TOKEN = "ya29.rotated-access-token-DO-NOT-LEAK"  # noqa: S105 (fake)
NEW_REFRESH_TOKEN = "1//rotated-refresh-token-DO-NOT-LEAK"  # noqa: S105 (fake)
PLAINTEXT = json.dumps({"access_token": ACCESS_TOKEN, "refresh_token": REFRESH_TOKEN})


def creds(
    access_token: str = ACCESS_TOKEN, refresh_token: str | None = REFRESH_TOKEN
) -> GoogleCredentials:
    return GoogleCredentials(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=FIXED_NOW + timedelta(hours=1),
        scopes=list(SCOPES),
    )


# --- CredentialCipher ------------------------------------------------------------------------


def test_round_trip() -> None:
    cipher = CredentialCipher([TEST_FERNET_KEY])
    token = cipher.encrypt(PLAINTEXT)
    assert cipher.decrypt(token) == PLAINTEXT
    assert ACCESS_TOKEN not in token and REFRESH_TOKEN not in token


def test_round_trip_unicode() -> None:
    cipher = CredentialCipher([TEST_FERNET_KEY])
    assert cipher.decrypt(cipher.encrypt("ঢাকা ✓")) == "ঢাকা ✓"


def test_ciphertext_differs_per_call() -> None:
    cipher = CredentialCipher([TEST_FERNET_KEY])
    first, second = cipher.encrypt(PLAINTEXT), cipher.encrypt(PLAINTEXT)
    assert first != second
    assert cipher.decrypt(first) == cipher.decrypt(second) == PLAINTEXT


def test_wrong_key_raises_decryption_error() -> None:
    token = CredentialCipher([TEST_FERNET_KEY]).encrypt(PLAINTEXT)
    with pytest.raises(CredentialDecryptionError) as exc_info:
        CredentialCipher([TEST_FERNET_KEY_2]).decrypt(token)
    assert exc_info.value.code == "credential_decryption_failed"
    assert_no_secrets(exc_info.value, exc_info.value.message, exc_info.value.details)
    assert TEST_FERNET_KEY not in str(exc_info.value)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda t: t[:-4] + ("AAAA" if not t.endswith("AAAA") else "BBBB"),  # bad HMAC
        lambda t: t[:20] + ("x" if t[20] != "x" else "y") + t[21:],  # flipped byte
        lambda t: t[: len(t) // 2],  # truncated
        lambda _t: "not-a-fernet-token",
        lambda _t: "",
        lambda _t: "ünicode-garbage",
    ],
)
def test_tampered_ciphertext_raises_decryption_error(mutate: object) -> None:
    cipher = CredentialCipher([TEST_FERNET_KEY])
    token = cipher.encrypt(PLAINTEXT)
    assert callable(mutate)
    tampered = mutate(token)
    assert tampered != token
    with pytest.raises(CredentialDecryptionError):
        cipher.decrypt(tampered)
    with pytest.raises(CredentialDecryptionError):
        cipher.rotate(tampered)


def test_key_rotation() -> None:
    old = CredentialCipher([TEST_FERNET_KEY])
    old_token = old.encrypt(PLAINTEXT)

    # Step 1: prepend a new primary key; the old key still decrypts old ciphertext.
    both = CredentialCipher([TEST_FERNET_KEY_2, TEST_FERNET_KEY])
    assert both.decrypt(old_token) == PLAINTEXT
    # New ciphertext uses the new primary key: the old key alone cannot read it.
    new_token = both.encrypt(PLAINTEXT)
    with pytest.raises(CredentialDecryptionError):
        old.decrypt(new_token)
    assert CredentialCipher([TEST_FERNET_KEY_2]).decrypt(new_token) == PLAINTEXT

    # Step 2: re-encrypt stored values with the primary key.
    rotated = both.rotate(old_token)
    assert rotated != old_token
    with pytest.raises(CredentialDecryptionError):
        old.decrypt(rotated)

    # Step 3: remove the old key; the rotated value still decrypts, the stale one does not.
    new_only = CredentialCipher([TEST_FERNET_KEY_2])
    assert new_only.decrypt(rotated) == PLAINTEXT
    with pytest.raises(CredentialDecryptionError):
        new_only.decrypt(old_token)


def test_rotation_through_settings() -> None:
    old_token = CredentialCipher.from_settings(google_settings()).encrypt(PLAINTEXT)
    settings = google_settings(
        google_token_encryption_key=f" {TEST_FERNET_KEY_2} , {TEST_FERNET_KEY} ,"
    )
    assert settings.google_encryption_keys == [TEST_FERNET_KEY_2, TEST_FERNET_KEY]
    cipher = CredentialCipher.from_settings(settings)
    rotated = cipher.rotate(old_token)
    after = CredentialCipher.from_settings(
        google_settings(google_token_encryption_key=TEST_FERNET_KEY_2)
    )
    assert after.decrypt(rotated) == PLAINTEXT


def test_constructor_rejects_empty_and_invalid_keys() -> None:
    with pytest.raises(ValueError, match="At least one"):
        CredentialCipher([])
    with pytest.raises(ValueError, match="Invalid Fernet key") as exc_info:
        CredentialCipher(["short-not-a-key"])
    assert "short-not-a-key" not in str(exc_info.value)


@pytest.mark.parametrize("value", [None, "", "   ", " , ,"])
def test_missing_key_is_not_configured(value: str | None) -> None:
    settings = google_settings(google_token_encryption_key=value)
    assert settings.google_encryption_keys == []
    assert CredentialCipher.is_configured(settings) is False
    with pytest.raises(IntegrationNotConfiguredError) as exc_info:
        CredentialCipher.from_settings(settings)
    error = exc_info.value
    assert error.code == "integration_not_configured"
    assert error.status_code == 503
    assert error.details == {"missing": ["GOOGLE_TOKEN_ENCRYPTION_KEY"]}


@pytest.mark.parametrize(
    "value",
    [
        "not-a-fernet-key-secret-value!",
        f"{TEST_FERNET_KEY},not-a-fernet-key-secret-value!",
        "c2hvcnQ=",  # valid base64, wrong length
    ],
)
def test_invalid_key_is_not_configured_and_never_revealed(value: str) -> None:
    settings = google_settings(google_token_encryption_key=value)
    assert CredentialCipher.is_configured(settings) is False
    with pytest.raises(IntegrationNotConfiguredError) as exc_info:
        CredentialCipher.from_settings(settings)
    error = exc_info.value
    assert error.details == {"invalid": ["GOOGLE_TOKEN_ENCRYPTION_KEY"]}
    rendered = f"{error} {error.message} {error.details!r} {error!r}"
    for part in value.split(","):
        assert part not in rendered
    assert error.__cause__ is None and error.__suppress_context__


def test_is_configured_with_valid_key() -> None:
    assert CredentialCipher.is_configured(google_settings()) is True
    generated = Fernet.generate_key().decode()
    assert CredentialCipher.is_configured(google_settings(google_token_encryption_key=generated))


def test_settings_repr_hides_key() -> None:
    settings = google_settings()
    assert TEST_FERNET_KEY not in repr(settings)
    assert TEST_FERNET_KEY not in str(settings.model_dump())


# --- GoogleCredentials -----------------------------------------------------------------------


def test_credentials_repr_and_str_hide_tokens() -> None:
    value = creds()
    for rendered in (repr(value), str(value), f"{value}", f"{value!r}", repr([value])):
        assert_no_secrets(rendered)
        assert "GoogleCredentials(" in rendered


def test_credentials_json_round_trip() -> None:
    value = creds()
    loaded = GoogleCredentials.from_json(value.to_json())
    assert loaded.access_token == ACCESS_TOKEN
    assert loaded.refresh_token == REFRESH_TOKEN
    assert loaded.expires_at == value.expires_at
    assert loaded.scopes == SCOPES
    assert loaded.token_type == "Bearer"  # noqa: S105 (a token type)


def test_expires_within() -> None:
    value = creds()
    assert value.expires_within(FIXED_NOW, 3600) is True
    assert value.expires_within(FIXED_NOW, 3599) is False
    value.expires_at = None
    assert value.expires_within(FIXED_NOW, 10**9) is False
    naive = creds()
    naive.expires_at = (FIXED_NOW + timedelta(seconds=30)).replace(tzinfo=None)
    assert naive.expires_within(FIXED_NOW, 60) is True


# --- GoogleCredentialStore -------------------------------------------------------------------


def store(session: AsyncSession, **overrides: object) -> GoogleCredentialStore:
    return GoogleCredentialStore(session, google_settings(**overrides), now=lambda: FIXED_NOW)


async def save(session: AsyncSession, user: User, value: GoogleCredentials) -> Integration:
    integration = await store(session).save(
        user.id, value, account_label="owner@example.com", external_account_id="sub-1"
    )
    await session.commit()
    return integration


async def raw_credentials(session: AsyncSession, user_id: uuid.UUID) -> str | None:
    """The stored column as the database holds it (no ORM)."""
    value = await session.scalar(
        text(
            "SELECT encrypted_credentials FROM integrations "
            "WHERE user_id = :u AND provider = 'google'"
        )
        .bindparams(bindparam("u", type_=Uuid()))
        .columns(),
        {"u": user_id},
    )
    return None if value is None else str(value)


async def test_save_then_load(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    integration = await save(db_session, user, creds())

    assert integration.provider is IntegrationProvider.GOOGLE
    assert integration.status is IntegrationStatus.CONNECTED
    assert integration.account_label == "owner@example.com"
    assert integration.external_account_id == "sub-1"
    assert integration.scopes == SCOPES
    assert integration.last_error is None

    db_session.expunge_all()
    loaded_integration, loaded = await store(db_session).load(user.id)
    assert loaded_integration.id == integration.id
    assert loaded.access_token == ACCESS_TOKEN
    assert loaded.refresh_token == REFRESH_TOKEN
    assert loaded.scopes == SCOPES
    assert loaded.expires_at == FIXED_NOW + timedelta(hours=1)
    expires = loaded_integration.token_expires_at
    assert expires is not None
    assert expires.replace(tzinfo=None) == (FIXED_NOW + timedelta(hours=1)).replace(tzinfo=None)


async def test_raw_column_never_contains_plaintext(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await save(db_session, user, creds())
    raw = await raw_credentials(db_session, user.id)
    assert raw is not None
    assert_no_secrets(raw)
    assert "access_token" not in raw and "refresh_token" not in raw
    # It is ciphertext of the configured key.
    decrypted = json.loads(CredentialCipher([TEST_FERNET_KEY]).decrypt(raw))
    assert decrypted["access_token"] == ACCESS_TOKEN
    # Every other column of the row is free of tokens too.
    row = (
        await db_session.execute(text("SELECT * FROM integrations WHERE provider = 'google'"))
    ).one()
    assert_no_secrets(*tuple(row))


async def test_update_tokens_reencrypts_and_recovers_error(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    s = store(db_session)
    await save(db_session, user, creds())
    integration, _ = await s.load(user.id, for_update=True)
    before = await raw_credentials(db_session, user.id)
    await s.mark_reauthorization_required(integration)
    await db_session.commit()
    status_before: IntegrationStatus = integration.status
    assert status_before is IntegrationStatus.ERROR
    assert integration.last_error == REAUTH_ERROR

    refreshed = creds(access_token=NEW_ACCESS_TOKEN, refresh_token=REFRESH_TOKEN)
    refreshed.expires_at = FIXED_NOW + timedelta(hours=2)
    refreshed.scopes = [*SCOPES, "https://www.googleapis.com/auth/gmail.readonly"]
    await s.update_tokens(integration, refreshed)
    await db_session.commit()

    assert integration.status is IntegrationStatus.CONNECTED
    assert integration.last_error is None
    assert integration.scopes == refreshed.scopes
    after = await raw_credentials(db_session, user.id)
    assert after != before
    assert after is not None and NEW_ACCESS_TOKEN not in after
    db_session.expunge_all()
    _, loaded = await store(db_session).load(user.id)
    assert loaded.access_token == NEW_ACCESS_TOKEN
    assert loaded.refresh_token == REFRESH_TOKEN
    assert loaded.expires_at == FIXED_NOW + timedelta(hours=2)


async def test_error_state_still_loads(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    s = store(db_session)
    integration = await save(db_session, user, creds())
    await s.mark_reauthorization_required(integration)
    await db_session.commit()
    loaded_integration, loaded = await s.load(user.id)
    assert loaded_integration.status is IntegrationStatus.ERROR
    assert loaded.access_token == ACCESS_TOKEN


async def test_reconnect_without_refresh_token_keeps_old_one(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    first = await save(db_session, user, creds())
    second = await save(db_session, user, creds(access_token=NEW_ACCESS_TOKEN, refresh_token=None))
    assert second.id == first.id  # same row, replaced
    _, loaded = await store(db_session).load(user.id)
    assert loaded.access_token == NEW_ACCESS_TOKEN
    assert loaded.refresh_token == REFRESH_TOKEN


async def test_reconnect_with_new_refresh_token_replaces_it(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await save(db_session, user, creds())
    await save(db_session, user, creds(NEW_ACCESS_TOKEN, NEW_REFRESH_TOKEN))
    _, loaded = await store(db_session).load(user.id)
    assert loaded.refresh_token == NEW_REFRESH_TOKEN


async def test_reconnect_after_clear_has_no_refresh_token(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    s = store(db_session)
    await save(db_session, user, creds())
    await s.clear(user.id)
    await db_session.commit()
    await save(db_session, user, creds(NEW_ACCESS_TOKEN, None))
    _, loaded = await store(db_session).load(user.id)
    assert loaded.refresh_token is None


async def test_reconnect_over_undecryptable_credentials(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await save(db_session, user, creds())
    # The key changed without rotation: the old value is unusable and simply replaced.
    other = GoogleCredentialStore(
        db_session, google_settings(google_token_encryption_key=TEST_FERNET_KEY_2)
    )
    with pytest.raises(CredentialDecryptionError):
        await other.load(user.id)
    await other.save(
        user.id, creds(NEW_ACCESS_TOKEN, None), account_label=None, external_account_id=None
    )
    await db_session.commit()
    _, loaded = await other.load(user.id)
    assert loaded.access_token == NEW_ACCESS_TOKEN
    assert loaded.refresh_token is None


async def test_reconnect_other_account_never_reuses_refresh_token(
    db_session: AsyncSession,
) -> None:
    user = await make_user(db_session)
    await save(db_session, user, creds())  # account sub-1
    result = await store(db_session).save_replacing(
        user.id,
        creds(NEW_ACCESS_TOKEN, None),
        account_label="other@example.com",
        external_account_id="sub-2",
    )
    await db_session.commit()
    integration, replaced = result.integration, result.replaced_refresh_token
    assert result.account_changed is True
    _, loaded = await store(db_session).load(user.id)
    assert loaded.access_token == NEW_ACCESS_TOKEN
    assert loaded.refresh_token is None  # sub-1's token is not attached to sub-2
    assert integration.external_account_id == "sub-2"
    assert replaced == REFRESH_TOKEN  # handed back for revocation


async def test_reconnect_unknown_account_never_reuses_refresh_token(
    db_session: AsyncSession,
) -> None:
    user = await make_user(db_session)
    await save(db_session, user, creds())
    result = await store(db_session).save_replacing(
        user.id, creds(NEW_ACCESS_TOKEN, None), account_label=None, external_account_id=None
    )
    await db_session.commit()
    replaced = result.replaced_refresh_token
    assert result.account_changed is True  # a known account replaced by an unknown one
    _, loaded = await store(db_session).load(user.id)
    assert loaded.refresh_token is None
    assert replaced == REFRESH_TOKEN


async def test_save_replacing_reports_replaced_refresh_token(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    s = store(db_session)

    async def step(refresh_token: str | None) -> tuple[str | None, bool]:
        result = await s.save_replacing(
            user.id,
            creds(NEW_ACCESS_TOKEN, refresh_token),
            account_label=None,
            external_account_id="sub-1",
        )
        return result.replaced_refresh_token, result.account_changed

    assert await step(REFRESH_TOKEN) == (None, False)  # nothing stored before
    assert await step(None) == (None, False)  # same account: the stored token is kept
    assert await step(REFRESH_TOKEN) == (None, False)  # Google returned the same token
    assert await step(NEW_REFRESH_TOKEN) == (REFRESH_TOKEN, False)
    await db_session.commit()
    _, loaded = await s.load(user.id)
    assert loaded.refresh_token == NEW_REFRESH_TOKEN


@pytest.mark.parametrize("status", [IntegrationStatus.NOT_CONNECTED, IntegrationStatus.REVOKED])
async def test_clear_removes_credentials(
    db_session: AsyncSession, status: IntegrationStatus
) -> None:
    user = await make_user(db_session)
    s = store(db_session)
    await save(db_session, user, creds())
    cleared = await s.clear(user.id, status=status)
    await db_session.commit()
    assert cleared is not None
    assert cleared.status is status
    assert cleared.encrypted_credentials is None
    assert cleared.token_expires_at is None
    assert cleared.scopes == []
    assert await raw_credentials(db_session, user.id) is None
    with pytest.raises(IntegrationNotConnectedError):
        await s.load(user.id)


async def test_clear_without_connection_returns_none(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    assert await store(db_session).clear(user.id) is None


@pytest.mark.parametrize("status", [IntegrationStatus.NOT_CONNECTED, IntegrationStatus.REVOKED])
async def test_status_without_connection_is_not_connected(
    db_session: AsyncSession, status: IntegrationStatus
) -> None:
    """Even with ciphertext left on the row, a non-connected status never loads."""
    user = await make_user(db_session)
    integration = await save(db_session, user, creds())
    integration.status = status
    await db_session.commit()
    with pytest.raises(IntegrationNotConnectedError) as exc_info:
        await store(db_session).load(user.id)
    assert exc_info.value.code == "integration_not_connected"


async def test_load_without_row_is_not_connected(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    with pytest.raises(IntegrationNotConnectedError):
        await store(db_session).load(user.id)


async def test_load_ignores_other_providers(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    cipher = CredentialCipher([TEST_FERNET_KEY])
    db_session.add(
        Integration(
            user_id=user.id,
            provider=IntegrationProvider.GMAIL,
            status=IntegrationStatus.CONNECTED,
            encrypted_credentials=cipher.encrypt(creds().to_json()),
        )
    )
    await db_session.commit()
    with pytest.raises(IntegrationNotConnectedError):
        await store(db_session).load(user.id)


async def test_user_isolation(db_session: AsyncSession) -> None:
    alice = await make_user(db_session)
    bob = await make_user(db_session)
    await save(db_session, alice, creds())

    s = store(db_session)
    with pytest.raises(IntegrationNotConnectedError):
        await s.load(bob.id)
    assert await s.get_integration(bob.id) is None
    assert await s.clear(bob.id) is None

    await save(db_session, bob, creds(NEW_ACCESS_TOKEN, NEW_REFRESH_TOKEN))
    _, alice_creds = await s.load(alice.id)
    _, bob_creds = await s.load(bob.id)
    assert alice_creds.access_token == ACCESS_TOKEN
    assert bob_creds.access_token == NEW_ACCESS_TOKEN
    assert bob_creds.refresh_token == NEW_REFRESH_TOKEN

    await s.clear(bob.id)
    await db_session.commit()
    _, alice_again = await s.load(alice.id)
    assert alice_again.refresh_token == REFRESH_TOKEN
    rows = (await db_session.scalars(select(Integration))).all()
    assert {r.user_id for r in rows} == {alice.id, bob.id}


async def test_store_without_key_is_not_configured(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    s = store(db_session, google_token_encryption_key=None)
    with pytest.raises(IntegrationNotConfiguredError):
        await s.save(user.id, creds(), account_label=None, external_account_id=None)
    await db_session.rollback()


async def test_store_with_rotated_keys_reads_old_and_writes_new(db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    await save(db_session, user, creds())  # encrypted with TEST_FERNET_KEY
    rotated = store(
        db_session, google_token_encryption_key=f"{TEST_FERNET_KEY_2},{TEST_FERNET_KEY}"
    )
    integration, loaded = await rotated.load(user.id)
    await rotated.update_tokens(integration, loaded)
    await db_session.commit()
    new_only = store(db_session, google_token_encryption_key=TEST_FERNET_KEY_2)
    _, after = await new_only.load(user.id)
    assert after.access_token == ACCESS_TOKEN

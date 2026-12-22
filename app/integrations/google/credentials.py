"""Encrypted storage of the Google OAuth credentials on the ``integrations`` row
(provider = GOOGLE). Tokens exist in plaintext only in memory.

Stored format: ``CredentialCipher.encrypt(json.dumps({...}))`` with keys access_token,
refresh_token, token_type, expires_at (ISO 8601 or null) and scopes. ``Integration.scopes``
and ``token_expires_at`` mirror the non-secret parts for status queries.

No method commits: the caller owns the transaction.
"""

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.integrations.crypto import CredentialCipher, CredentialDecryptionError
from app.integrations.errors import IntegrationNotConnectedError
from app.models import Integration, IntegrationProvider, IntegrationStatus

REAUTH_ERROR = "reauthorization_required"


@dataclass(frozen=True)
class SaveResult:
    integration: Integration
    # The previously stored refresh token when it is no longer kept (to revoke after commit).
    replaced_refresh_token: str | None
    # The stored connection belonged to another Google account (known, different sub).
    account_changed: bool


@dataclass
class GoogleCredentials:
    access_token: str
    refresh_token: str | None
    expires_at: datetime | None
    scopes: list[str] = field(default_factory=list)
    token_type: str = "Bearer"  # noqa: S105 (a token *type*, not a secret)

    def __repr__(self) -> str:  # never print tokens
        return f"GoogleCredentials(expires_at={self.expires_at!r}, scopes={self.scopes!r})"

    __str__ = __repr__

    def to_json(self) -> str:
        return json.dumps(
            {
                "access_token": self.access_token,
                "refresh_token": self.refresh_token,
                "token_type": self.token_type,
                "expires_at": self.expires_at.isoformat() if self.expires_at else None,
                "scopes": self.scopes,
            }
        )

    @classmethod
    def from_json(cls, raw: str) -> "GoogleCredentials":
        data = json.loads(raw)
        expires = data.get("expires_at")
        return cls(
            access_token=str(data["access_token"]),
            refresh_token=data.get("refresh_token"),
            expires_at=datetime.fromisoformat(expires) if expires else None,
            scopes=[str(s) for s in data.get("scopes") or []],
            token_type=str(data.get("token_type") or "Bearer"),
        )

    def expires_within(self, now: datetime, seconds: float) -> bool:
        if self.expires_at is None:
            return False
        expires = self.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        return (expires - now).total_seconds() <= seconds


class GoogleCredentialStore:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.session = session
        self.settings = settings
        self.now = now
        self._cipher: CredentialCipher | None = None

    @property
    def cipher(self) -> CredentialCipher:
        if self._cipher is None:
            self._cipher = CredentialCipher.from_settings(self.settings)
        return self._cipher

    async def get_integration(
        self, user_id: uuid.UUID, *, for_update: bool = False
    ) -> Integration | None:
        query = select(Integration).where(
            Integration.user_id == user_id, Integration.provider == IntegrationProvider.GOOGLE
        )
        if for_update:
            # FOR NO KEY UPDATE: rows referencing the integration (sync states, records) can
            # still be inserted while a token refresh holds this lock across a network call.
            query = query.with_for_update(key_share=True)
        return await self.session.scalar(query.execution_options(populate_existing=True))

    async def load(
        self, user_id: uuid.UUID, *, for_update: bool = False
    ) -> tuple[Integration, GoogleCredentials]:
        """The connected integration and its decrypted credentials.

        Raises IntegrationNotConnectedError (no row / not connected / no credentials) or
        CredentialDecryptionError. A row in ERROR state still loads: the caller may retry a
        refresh; ReauthorizationRequiredError is raised by the HTTP client on invalid_grant.
        """
        integration = await self.get_integration(user_id, for_update=for_update)
        if (
            integration is None
            or integration.encrypted_credentials is None
            or integration.status not in (IntegrationStatus.CONNECTED, IntegrationStatus.ERROR)
        ):
            raise IntegrationNotConnectedError("Google is not connected.")
        creds = GoogleCredentials.from_json(self.cipher.decrypt(integration.encrypted_credentials))
        return integration, creds

    async def save(
        self,
        user_id: uuid.UUID,
        creds: GoogleCredentials,
        *,
        account_label: str | None,
        external_account_id: str | None,
    ) -> Integration:
        """Create or replace the user's Google connection (status CONNECTED). See
        ``save_replacing``; the replaced refresh token is dropped without revocation."""
        result = await self.save_replacing(
            user_id, creds, account_label=account_label, external_account_id=external_account_id
        )
        return result.integration

    async def save_replacing(
        self,
        user_id: uuid.UUID,
        creds: GoogleCredentials,
        *,
        account_label: str | None,
        external_account_id: str | None,
    ) -> SaveResult:
        """Create or replace the user's Google connection (status CONNECTED).

        A reconnect without a new refresh token keeps the stored one (Google only returns a
        refresh token on first consent or with prompt=consent), but only for the same Google
        account (``external_account_id`` known and equal): tokens of two accounts never mix.

        The result carries the previously stored refresh token when it is no longer kept, so
        the caller can revoke it at Google after committing (no network call here), and
        whether the row previously belonged to another Google account (a stored
        ``external_account_id`` that differs from the new one), so the caller can drop that
        account's synced data.
        """
        integration = await self.get_integration(user_id, for_update=True)
        previous: GoogleCredentials | None = None
        if integration is None:
            integration = Integration(user_id=user_id, provider=IntegrationProvider.GOOGLE)
            self.session.add(integration)
        elif integration.encrypted_credentials is not None:
            try:
                previous = GoogleCredentials.from_json(
                    self.cipher.decrypt(integration.encrypted_credentials)
                )
            except (CredentialDecryptionError, ValueError, KeyError):
                previous = None  # unusable old credentials are simply replaced
        account_changed = (
            integration.external_account_id is not None
            and integration.external_account_id != external_account_id
        )
        same_account = (
            integration.external_account_id is not None
            and external_account_id is not None
            and integration.external_account_id == external_account_id
        )
        if creds.refresh_token is None and previous is not None and same_account:
            creds.refresh_token = previous.refresh_token
        replaced: str | None = None
        if (
            previous is not None
            and previous.refresh_token
            and previous.refresh_token != creds.refresh_token
        ):
            replaced = previous.refresh_token
        self._apply(integration, creds)
        integration.status = IntegrationStatus.CONNECTED
        integration.account_label = account_label
        integration.external_account_id = external_account_id
        integration.last_error = None
        await self.session.flush()
        return SaveResult(integration, replaced, account_changed)

    async def update_tokens(self, integration: Integration, creds: GoogleCredentials) -> None:
        """Store refreshed tokens on an already loaded (ideally locked) row."""
        self._apply(integration, creds)
        if integration.status == IntegrationStatus.ERROR:
            integration.status = IntegrationStatus.CONNECTED
            integration.last_error = None
        await self.session.flush()

    async def mark_reauthorization_required(self, integration: Integration) -> None:
        integration.status = IntegrationStatus.ERROR
        integration.last_error = REAUTH_ERROR
        await self.session.flush()

    async def clear(
        self, user_id: uuid.UUID, *, status: IntegrationStatus = IntegrationStatus.NOT_CONNECTED
    ) -> Integration | None:
        """Delete the stored credentials (row kept for status/history)."""
        integration = await self.get_integration(user_id, for_update=True)
        if integration is None:
            return None
        integration.encrypted_credentials = None
        integration.token_expires_at = None
        integration.scopes = []
        integration.status = status
        integration.last_error = None
        await self.session.flush()
        return integration

    def _apply(self, integration: Integration, creds: GoogleCredentials) -> None:
        integration.encrypted_credentials = self.cipher.encrypt(creds.to_json())
        integration.token_expires_at = creds.expires_at
        integration.scopes = list(creds.scopes)

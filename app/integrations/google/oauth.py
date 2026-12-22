"""Google OAuth 2.0 authorization-code flow with PKCE and single-use state. (Workstream B)

Contract:
- ``start``: requires ``settings.google_oauth_configured`` and a valid encryption key
  (IntegrationNotConfiguredError otherwise). Creates an ``OAuthState`` row: state =
  secrets.token_urlsafe(32), only its SHA-256 stored; PKCE S256 verifier
  (secrets.token_urlsafe(64)) stored encrypted; expires after
  GOOGLE_OAUTH_STATE_TTL_MINUTES; older unused states of the user are deleted; commits.
  URL: https://accounts.google.com/o/oauth2/v2/auth with response_type=code, client_id,
  redirect_uri, scope (exact ``scopes_for(services, capabilities)``), state,
  code_challenge(+method S256), access_type=offline, include_granted_scopes=false,
  prompt=consent, plus login_hint when exactly one account is allowed
  (``settings.google_allowed_accounts``). In production an allow-list
  (GOOGLE_ALLOWED_ACCOUNT_EMAILS or OWNER_EMAIL) is required.
  Because include_granted_scopes=false makes the new grant replace the old one, a user with a
  stored connection is asked for the union of what is already granted (services and
  capabilities) and what is requested: adding ``calendar_write`` never drops read access.
- ``complete``: looks up the state by hash (SELECT ... FOR UPDATE), rejects unknown, used or
  expired (OAuthStateError); marks it used and commits BEFORE exchanging (single use even if
  the exchange fails). A Google ``error`` param -> OAuthCallbackError (code = the error, e.g.
  access_denied). Exchanges the code (token_request with grant_type=authorization_code,
  code_verifier, redirect_uri). Granted scopes = the token response's ``scope``; any scope
  outside ALLOWED_SCOPES -> revoke the token and OAuthCallbackError("unexpected_scope").
  Reads the account email from the userinfo endpoint (or the id_token is NOT trusted without
  verification: use userinfo). With an allow-list the userinfo email must be on it and
  verified, else the token is revoked and OAuthCallbackError("google_account_not_allowed")
  (the email is never echoed). Saves via GoogleCredentialStore.save_replacing; when the
  stored connection belonged to another Google account, that account's sync states and
  Google-derived data are deleted in the same transaction (as with purge_data). Commits;
  then best-effort revokes a replaced refresh token.
- ``disconnect``: deletes stored credentials (status NOT_CONNECTED, committed before the
  sync-state rows are deleted so a running sync sees the disconnect); with ``revoke=True``
  first revokes the refresh token (or access token) at GOOGLE_REVOKE_URL; a failed revoke
  still clears local credentials and is reported. Also deletes the user's
  IntegrationSyncState rows and unused OAuth states (a pending flow cannot complete after a
  disconnect). Synced data stays unless ``purge_data=True`` (then delete the user's
  external_records, extracted_deadlines, google_calendar calendar_events and Google-derived
  notifications: assignment, email, deadline, calendar_change).
- Identity comes only from the state row (the callback is an unauthenticated browser
  request); nothing in the callback query can choose the user.
"""

import base64
import hashlib
import secrets
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.logging import get_logger
from app.integrations.crypto import CredentialCipher, CredentialDecryptionError
from app.integrations.errors import (
    IntegrationNotConfiguredError,
    OAuthCallbackError,
    OAuthStateError,
)
from app.integrations.google.credentials import GoogleCredentials, GoogleCredentialStore
from app.integrations.google.http import (
    GOOGLE_REVOKE_URL,
    GOOGLE_USERINFO_URL,
    TokenEndpointError,
    token_request,
)
from app.integrations.google.scopes import (
    ALL_CAPABILITIES,
    ALL_SERVICES,
    ALLOWED_SCOPES,
    GoogleCapability,
    GoogleService,
    granted_capabilities,
    granted_services,
    normalize_scopes,
    scopes_for,
)
from app.integrations.transport import google_http_client
from app.models import (
    CalendarEvent,
    DataSource,
    ExternalRecord,
    ExtractedDeadline,
    Integration,
    IntegrationProvider,
    IntegrationSyncState,
    Notification,
    NotificationType,
    OAuthState,
)
from app.utils.time import ensure_aware

logger = get_logger(__name__)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"

# The only callback error codes ever surfaced; anything else Google sends is "oauth_failed"
# (the raw ``error`` value is attacker-controllable and never reflected).
ACCESS_DENIED = "access_denied"
OAUTH_FAILED = "oauth_failed"
UNEXPECTED_SCOPE = "unexpected_scope"
ACCOUNT_NOT_ALLOWED = "google_account_not_allowed"

# Upper bound for callback parameters; Google's values are far shorter.
MAX_CALLBACK_PARAM_LENGTH = 2048

_GOOGLE_SOURCES = (DataSource.GMAIL, DataSource.GOOGLE_CLASSROOM, DataSource.GOOGLE_CALENDAR)
# Notifications built from Google data; deleted with it on purge.
_GOOGLE_NOTIFICATION_TYPES = (
    NotificationType.ASSIGNMENT,
    NotificationType.EMAIL,
    NotificationType.DEADLINE,
    NotificationType.CALENDAR_CHANGE,
)
CONNECTED_AT_KEY = "connected_at"


@dataclass(frozen=True)
class AuthorizationStart:
    authorization_url: str
    expires_at: datetime
    scopes: list[str]


@dataclass(frozen=True)
class DisconnectResult:
    revoked: bool  # revocation confirmed by Google
    revoke_error: str | None  # e.g. "external_service_error" when revoke failed
    data_purged: bool


def configuration_problems(settings: Settings) -> dict[str, list[str]]:
    """Names (never values) of missing or invalid Google settings; empty when usable."""
    missing: list[str] = []
    invalid: list[str] = []
    if not settings.google_client_id:
        missing.append("GOOGLE_CLIENT_ID")
    secret = settings.google_client_secret
    if secret is None or not secret.get_secret_value():
        missing.append("GOOGLE_CLIENT_SECRET")
    if not settings.google_redirect_uri:
        missing.append("GOOGLE_REDIRECT_URI")
    elif not missing and not settings.google_oauth_configured:
        invalid.append("GOOGLE_REDIRECT_URI")
    if not settings.google_encryption_keys:
        missing.append("GOOGLE_TOKEN_ENCRYPTION_KEY")
    elif not CredentialCipher.is_configured(settings):
        invalid.append("GOOGLE_TOKEN_ENCRYPTION_KEY")
    if not settings.google_oauth_return_url_ok:
        invalid.append("GOOGLE_OAUTH_RETURN_URL")
    if settings.environment == "production" and settings.google_allowed_accounts is None:
        # Without an allow-list anyone holding an authorization URL could connect any account.
        missing.append("GOOGLE_ALLOWED_ACCOUNT_EMAILS")
    problems: dict[str, list[str]] = {}
    if missing:
        problems["missing"] = missing
    if invalid:
        problems["invalid"] = invalid
    return problems


def require_configured(settings: Settings) -> None:
    problems = configuration_problems(settings)
    if problems:
        names = ", ".join(problems.get("missing", []) + problems.get("invalid", []))
        raise IntegrationNotConfiguredError(
            f"Google integration is not configured: {names}.", details=problems
        )


def hash_state(state: str) -> str:
    return hashlib.sha256(state.encode()).hexdigest()


def code_challenge(verifier: str) -> str:
    """PKCE S256: base64url(sha256(verifier)) without padding."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _callback_error(code: str, message: str) -> OAuthCallbackError:
    exc = OAuthCallbackError(message)
    exc.code = code
    return exc


async def revoke_token(settings: Settings, token: str) -> str | None:
    """Revoke ``token`` at Google. None when revoked (or already invalid), else a safe
    error code. Never raises for upstream failures."""
    try:
        async with google_http_client(settings) as client:
            response = await client.post(GOOGLE_REVOKE_URL, data={"token": token})
    except httpx.TimeoutException:
        logger.warning("google_revoke_failed", error_code="external_timeout")
        return "external_timeout"
    except httpx.HTTPError:
        logger.warning("google_revoke_failed", error_code="external_service_error")
        return "external_service_error"
    if response.status_code == 200:
        return None
    if response.status_code == 400:
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and body.get("error") == "invalid_token":
            return None  # already revoked or expired
    logger.warning(
        "google_revoke_failed", error_code="external_service_error", status=response.status_code
    )
    return "external_service_error"


class GoogleOAuthService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.session = session
        self.settings = settings
        self.now = now

    async def start(
        self,
        user_id: uuid.UUID,
        services: list[GoogleService] | None = None,
        *,
        capabilities: list[GoogleCapability] | None = None,
    ) -> AuthorizationStart:
        """``services`` None means all of calendar, classroom and gmail. ``capabilities``
        (e.g. ``calendar_write``) are only requested when asked for. With a stored
        connection, its granted services and capabilities are requested again too."""
        require_configured(self.settings)
        cipher = CredentialCipher.from_settings(self.settings)
        wanted_services = set(ALL_SERVICES if services is None else services)
        wanted_capabilities = set(capabilities or ())
        current = await GoogleCredentialStore(
            self.session, self.settings, self.now
        ).get_integration(user_id)
        if current is not None and current.encrypted_credentials is not None:
            granted = list(current.scopes or [])
            wanted_services.update(granted_services(granted))
            wanted_capabilities.update(granted_capabilities(granted))
        scopes = scopes_for(
            [s for s in ALL_SERVICES if s in wanted_services],
            [c for c in ALL_CAPABILITIES if c in wanted_capabilities],
        )
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)
        now = self.now()
        expires_at = now + timedelta(minutes=self.settings.google_oauth_state_ttl_minutes)

        await self.session.execute(
            delete(OAuthState).where(
                OAuthState.user_id == user_id,
                OAuthState.provider == IntegrationProvider.GOOGLE,
            )
        )
        self.session.add(
            OAuthState(
                user_id=user_id,
                provider=IntegrationProvider.GOOGLE,
                state_hash=hash_state(state),
                encrypted_code_verifier=cipher.encrypt(verifier),
                requested_scopes=scopes,
                expires_at=expires_at,
                created_at=now,
            )
        )
        await self.session.commit()

        params = {
            "response_type": "code",
            "client_id": self.settings.google_client_id or "",
            "redirect_uri": self.settings.google_redirect_uri or "",
            "scope": " ".join(scopes),
            "state": state,
            "code_challenge": code_challenge(verifier),
            "code_challenge_method": "S256",
            "access_type": "offline",
            "include_granted_scopes": "false",
            "prompt": "consent",
        }
        allowed = self.settings.google_allowed_accounts
        if allowed is not None and len(allowed) == 1:
            params["login_hint"] = next(iter(allowed))
        logger.info("google_oauth_started", user_id=str(user_id), scope_count=len(scopes))
        return AuthorizationStart(
            authorization_url=f"{GOOGLE_AUTH_URL}?{urlencode(params)}",
            expires_at=expires_at,
            scopes=scopes,
        )

    async def _consume_state(self, state: str | None) -> OAuthState:
        """Find, validate and mark the state used (committed) — single use."""
        if not state or len(state) > MAX_CALLBACK_PARAM_LENGTH:
            raise OAuthStateError("The authorization request is invalid or has expired.")
        row = await self.session.scalar(
            select(OAuthState)
            .where(
                OAuthState.state_hash == hash_state(state),
                OAuthState.provider == IntegrationProvider.GOOGLE,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if row is None or row.used_at is not None:
            await self.session.commit()  # release the row lock; nothing changed
            raise OAuthStateError("The authorization request is invalid or has expired.")
        now = self.now()
        expired = ensure_aware(row.expires_at) <= now
        row.used_at = now
        await self.session.commit()
        if expired:
            raise OAuthStateError("The authorization request is invalid or has expired.")
        return row

    async def complete(
        self, *, state: str | None, code: str | None, error: str | None
    ) -> Integration:
        require_configured(self.settings)
        row = await self._consume_state(state)
        user_id = row.user_id
        if error:
            reason = ACCESS_DENIED if error == ACCESS_DENIED else OAUTH_FAILED
            logger.info("google_oauth_callback_error", user_id=str(user_id), reason=reason)
            raise _callback_error(reason, "Google authorization was not granted.")
        if not code or len(code) > MAX_CALLBACK_PARAM_LENGTH:
            raise _callback_error(OAUTH_FAILED, "Google authorization failed.")

        store = GoogleCredentialStore(self.session, self.settings, self.now)
        try:
            verifier = store.cipher.decrypt(row.encrypted_code_verifier)
        except CredentialDecryptionError:
            raise _callback_error(OAUTH_FAILED, "Google authorization failed.") from None

        async with google_http_client(self.settings) as client:
            try:
                tokens = await token_request(
                    client,
                    self.settings,
                    {
                        "grant_type": "authorization_code",
                        "code": code,
                        "code_verifier": verifier,
                        "redirect_uri": self.settings.google_redirect_uri or "",
                    },
                )
            except TokenEndpointError as exc:
                logger.warning(
                    "google_code_exchange_failed",
                    user_id=str(user_id),
                    status=exc.status_code,
                    error_code=exc.error if exc.error.isidentifier() else "unknown",
                )
                raise _callback_error(OAUTH_FAILED, "Google authorization failed.") from None

            access_token = tokens.get("access_token")
            if not isinstance(access_token, str) or not access_token:
                raise _callback_error(OAUTH_FAILED, "Google authorization failed.")
            refresh_token = tokens.get("refresh_token")
            if not isinstance(refresh_token, str) or not refresh_token:
                refresh_token = None
            raw_scope = tokens.get("scope")
            granted = normalize_scopes(
                [s for s in raw_scope.split() if s]
                if isinstance(raw_scope, str)
                else list(row.requested_scopes)
            )
            unexpected = [s for s in granted if s not in ALLOWED_SCOPES]
            if unexpected:
                await revoke_token(self.settings, refresh_token or access_token)
                logger.warning(
                    "google_oauth_unexpected_scope",
                    user_id=str(user_id),
                    unexpected_count=len(unexpected),
                    # Scope names are public identifiers, never secrets; cap the length.
                    unexpected_scopes=[scope[:120] for scope in unexpected[:10]],
                )
                raise _callback_error(
                    UNEXPECTED_SCOPE, "Google granted scopes NEXUS did not request."
                )

            expires_in = tokens.get("expires_in")
            now = self.now()
            expires_at = (
                now + timedelta(seconds=int(expires_in))
                if isinstance(expires_in, int | float) and not isinstance(expires_in, bool)
                else None
            )
            account_label, account_id, verified = await self._userinfo(client, access_token)
            if not self._account_allowed(account_label, verified):
                await revoke_token(self.settings, refresh_token or access_token)
                logger.warning("google_oauth_account_not_allowed", user_id=str(user_id))
                raise _callback_error(
                    ACCOUNT_NOT_ALLOWED, "This Google account is not allowed to connect."
                )

        saved = await store.save_replacing(
            user_id,
            GoogleCredentials(
                access_token=access_token,
                refresh_token=refresh_token,
                expires_at=expires_at,
                scopes=granted,
            ),
            account_label=account_label,
            external_account_id=account_id,
        )
        integration = saved.integration
        if saved.account_changed:
            # Another Google account replaced the stored one: its cursors and synced data
            # (and notifications built from it) must not be mixed with the new account's.
            await self._drop_sync_states(user_id, integration.id)
            await self._purge_google_data(user_id)
            logger.info("google_account_changed_data_purged", user_id=str(user_id))
        integration.settings = {**(integration.settings or {}), CONNECTED_AT_KEY: now.isoformat()}
        await self.session.commit()
        logger.info("google_oauth_connected", user_id=str(user_id), scope_count=len(granted))
        if saved.replaced_refresh_token is not None:
            # Best effort, after the commit: a failure is logged (never the token) by
            # revoke_token and does not undo the new connection.
            if await revoke_token(self.settings, saved.replaced_refresh_token) is not None:
                logger.warning("google_replaced_token_revoke_failed", user_id=str(user_id))
        return integration

    def _account_allowed(self, email: str | None, verified: bool) -> bool:
        """With an allow-list (GOOGLE_ALLOWED_ACCOUNT_EMAILS or OWNER_EMAIL) the userinfo
        email must be on it and verified by Google. Without one (never in production, see
        configuration_problems) any account may connect."""
        allowed = self.settings.google_allowed_accounts
        if allowed is None:
            return True
        return email is not None and verified and email.strip().lower() in allowed

    async def _userinfo(
        self, client: httpx.AsyncClient, access_token: str
    ) -> tuple[str | None, str | None, bool]:
        """(email, subject, email_verified) from the userinfo endpoint; (None, None, False)
        when unavailable."""
        try:
            response = await client.get(
                GOOGLE_USERINFO_URL, headers={"Authorization": f"Bearer {access_token}"}
            )
            data: Any = response.json() if response.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            data = None
        if not isinstance(data, dict):
            logger.warning("google_userinfo_unavailable")
            return None, None, False
        email = data.get("email")
        sub = data.get("sub")
        # Only a JSON true counts (userinfo v2 "verified_email", OIDC "email_verified").
        verified = data.get("email_verified") is True or data.get("verified_email") is True
        return (
            email[:320] if isinstance(email, str) and email else None,
            sub[:255] if isinstance(sub, str) and sub else None,
            verified,
        )

    async def disconnect(
        self, user_id: uuid.UUID, *, revoke: bool, purge_data: bool = False
    ) -> DisconnectResult:
        store = GoogleCredentialStore(self.session, self.settings, self.now)
        revoked = False
        revoke_error: str | None = None
        integration = await store.get_integration(user_id)
        if revoke and integration is not None and integration.encrypted_credentials:
            token: str | None = None
            try:
                creds = GoogleCredentials.from_json(
                    store.cipher.decrypt(integration.encrypted_credentials)
                )
                token = creds.refresh_token or creds.access_token
            except IntegrationNotConfiguredError:
                revoke_error = "integration_not_configured"
            except (CredentialDecryptionError, ValueError, KeyError):
                revoke_error = "credential_decryption_failed"
            if token:
                # Outside any row lock: the network call must not hold the integration row.
                revoke_error = await revoke_token(self.settings, token)
                revoked = revoke_error is None

        cleared = await store.clear(user_id)
        if cleared is not None:
            cleared.account_label = None
            cleared.external_account_id = None
            cleared.settings = {
                k: v for k, v in (cleared.settings or {}).items() if k != CONNECTED_AT_KEY
            }
        # A flow started before the disconnect must not be able to reconnect afterwards.
        await self.session.execute(
            delete(OAuthState).where(
                OAuthState.user_id == user_id,
                OAuthState.provider == IntegrationProvider.GOOGLE,
                OAuthState.used_at.is_(None),
            )
        )
        # Commit the disconnected status first: a sync running concurrently re-checks the
        # integration and stops, before its sync-state rows disappear below.
        await self.session.commit()
        if cleared is not None:
            await self._drop_sync_states(user_id, cleared.id)
        if purge_data:
            await self._purge_google_data(user_id)
        await self.session.commit()
        logger.info(
            "google_disconnected",
            user_id=str(user_id),
            revoke_requested=revoke,
            revoked=revoked,
            revoke_error=revoke_error,
            data_purged=purge_data,
        )
        return DisconnectResult(revoked=revoked, revoke_error=revoke_error, data_purged=purge_data)

    async def _drop_sync_states(self, user_id: uuid.UUID, integration_id: uuid.UUID) -> None:
        await self.session.execute(
            delete(IntegrationSyncState).where(
                IntegrationSyncState.user_id == user_id,
                IntegrationSyncState.integration_id == integration_id,
            )
        )

    async def _purge_google_data(self, user_id: uuid.UUID) -> None:
        """Delete the user's Google-derived data (no commit): notifications built from it,
        extracted deadlines, external records and google_calendar events."""
        await self.session.execute(
            delete(Notification).where(
                Notification.user_id == user_id,
                Notification.notification_type.in_(_GOOGLE_NOTIFICATION_TYPES),
            )
        )
        await self.session.execute(
            delete(ExtractedDeadline).where(
                ExtractedDeadline.user_id == user_id,
                ExtractedDeadline.source.in_(_GOOGLE_SOURCES),
            )
        )
        await self.session.execute(
            delete(ExternalRecord).where(
                ExternalRecord.user_id == user_id,
                ExternalRecord.source.in_(_GOOGLE_SOURCES),
            )
        )
        await self.session.execute(
            delete(CalendarEvent).where(
                CalendarEvent.user_id == user_id,
                CalendarEvent.source == DataSource.GOOGLE_CALENDAR,
            )
        )

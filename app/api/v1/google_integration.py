"""Google integration endpoints: start the OAuth flow, receive Google's redirect, report
status, disconnect and revoke.

Every route except ``/callback`` requires the authenticated owner. The callback is a browser
redirect from Google: it is unauthenticated and the user comes only from the single-use
state row. Responses never contain tokens, codes, the state or the client secret, and the
callback never reflects any query value.
"""

import re
from datetime import datetime
from typing import Annotated
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Body, Depends, Query, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse

from app.core.auth import CurrentUser
from app.core.config import Settings, get_app_settings
from app.core.logging import get_logger
from app.database.session import DbSession
from app.integrations.crypto import CredentialCipher
from app.integrations.errors import (
    IntegrationError,
    IntegrationNotConfiguredError,
    OAuthCallbackError,
    OAuthStateError,
)
from app.integrations.google.credentials import GoogleCredentialStore
from app.integrations.google.oauth import (
    ACCESS_DENIED,
    ACCOUNT_NOT_ALLOWED,
    CONNECTED_AT_KEY,
    OAUTH_FAILED,
    UNEXPECTED_SCOPE,
    GoogleOAuthService,
)
from app.integrations.google.scopes import (
    ALL_CAPABILITIES,
    ALL_SERVICES,
    granted_capabilities,
    granted_services,
)
from app.models import IntegrationStatus
from app.schemas.google import (
    GoogleAuthorizeRead,
    GoogleAuthorizeRequest,
    GoogleCallbackRead,
    GoogleCapabilityName,
    GoogleConfiguredRead,
    GoogleDisconnectRead,
    GoogleDisconnectRequest,
    GoogleServiceName,
    GoogleStatusRead,
)
from app.utils.time import ensure_aware

logger = get_logger(__name__)

router = APIRouter(prefix="/integrations/google", tags=["integrations"])

AppSettings = Annotated[Settings, Depends(get_app_settings)]

NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
CALLBACK_HEADERS = {**NO_STORE, "Referrer-Policy": "no-referrer"}

# The only reasons a callback redirect may carry.
_REASONS = frozenset(
    {
        "invalid_oauth_state",
        ACCESS_DENIED,
        OAUTH_FAILED,
        UNEXPECTED_SCOPE,
        ACCOUNT_NOT_ALLOWED,
        "integration_not_configured",
    }
)
# The public callback never names settings (the authenticated /authorize and /status do).
NOT_CONFIGURED_MESSAGE = "Google integration is not available."
_ERROR_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}")


def _service(session: DbSession, settings: AppSettings) -> GoogleOAuthService:
    return GoogleOAuthService(session, settings)


OAuthService = Annotated[GoogleOAuthService, Depends(_service)]


def _with_query(url: str, values: dict[str, str]) -> str:
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in values]
    query += list(values.items())
    return urlunsplit(parts._replace(query=urlencode(query)))


def _reason(exc: IntegrationError) -> str:
    if isinstance(exc, OAuthStateError):
        return "invalid_oauth_state"
    if isinstance(exc, IntegrationNotConfiguredError):
        return "integration_not_configured"
    if isinstance(exc, OAuthCallbackError) and exc.code in _REASONS:
        return exc.code
    return OAUTH_FAILED


def _error_code(raw: str | None) -> str | None:
    """A stored last_error reduced to its code (``"code: description"`` -> ``"code"``)."""
    if not raw:
        return None
    match = _ERROR_CODE.match(raw.strip())
    return match.group(0) if match else "error"


@router.post(
    "/authorize",
    response_model=GoogleAuthorizeRead,
    status_code=status.HTTP_201_CREATED,
    summary="Start connecting Google: returns a single-use authorization URL",
)
async def authorize(
    user: CurrentUser,
    service: OAuthService,
    response: Response,
    body: Annotated[GoogleAuthorizeRequest | None, Body()] = None,
) -> GoogleAuthorizeRead:
    services = body.services if body is not None else None
    capabilities = body.capabilities if body is not None else None
    started = await service.start(
        user.id,
        list(dict.fromkeys(services)) if services is not None else None,
        capabilities=list(dict.fromkeys(capabilities)) if capabilities is not None else None,
    )
    response.headers.update(NO_STORE)
    return GoogleAuthorizeRead(
        authorization_url=started.authorization_url,
        expires_at=started.expires_at,
        scopes=started.scopes,
    )


@router.get(
    "/callback",
    response_model=GoogleCallbackRead,
    summary="OAuth redirect target for Google (browser request, no API auth)",
    responses={303: {"description": "Redirect to GOOGLE_OAUTH_RETURN_URL"}},
)
async def callback(
    request: Request,
    service: OAuthService,
    settings: AppSettings,
    state: Annotated[str | None, Query()] = None,
    code: Annotated[str | None, Query()] = None,
    error: Annotated[str | None, Query()] = None,
) -> Response:
    # An invalid return URL is never redirected to (complete() then reports the problem).
    return_url = settings.google_oauth_return_url if settings.google_oauth_return_url_ok else None
    try:
        integration = await service.complete(state=state, code=code, error=error)
    except IntegrationError as exc:
        reason = _reason(exc)
        logger.info("google_oauth_callback_failed", reason=reason)
        if return_url:
            return RedirectResponse(
                _with_query(return_url, {"google": "error", "reason": reason}),
                status_code=status.HTTP_303_SEE_OTHER,
                headers=CALLBACK_HEADERS,
            )
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": reason,
                    "message": NOT_CONFIGURED_MESSAGE
                    if isinstance(exc, IntegrationNotConfiguredError)
                    else exc.message,
                    "details": None,
                    "request_id": getattr(request.state, "request_id", None),
                }
            },
            headers=CALLBACK_HEADERS,
        )
    if return_url:
        return RedirectResponse(
            _with_query(return_url, {"google": "connected"}),
            status_code=status.HTTP_303_SEE_OTHER,
            headers=CALLBACK_HEADERS,
        )
    services = granted_services(list(integration.scopes or []))
    payload = GoogleCallbackRead(account=integration.account_label, services=services)
    return JSONResponse(content=payload.model_dump(mode="json"), headers=CALLBACK_HEADERS)


@router.get(
    "/status", response_model=GoogleStatusRead, summary="Google configuration and connection"
)
async def get_status(
    user: CurrentUser, session: DbSession, settings: AppSettings, response: Response
) -> GoogleStatusRead:
    integration = await GoogleCredentialStore(session, settings).get_integration(user.id)
    response.headers.update(NO_STORE)
    configured = GoogleConfiguredRead(
        oauth=settings.google_oauth_configured,
        encryption=CredentialCipher.is_configured(settings),
    )
    connected = (
        integration is not None
        and integration.encrypted_credentials is not None
        and integration.status in (IntegrationStatus.CONNECTED, IntegrationStatus.ERROR)
    )
    scopes = list(integration.scopes or []) if integration is not None and connected else []
    granted: list[GoogleServiceName] = granted_services(scopes)
    missing: list[GoogleServiceName] = [s for s in ALL_SERVICES if s not in granted]
    capabilities: list[GoogleCapabilityName] = granted_capabilities(scopes)
    connected_at: datetime | None = None
    if integration is not None and connected:
        raw = (integration.settings or {}).get(CONNECTED_AT_KEY)
        if isinstance(raw, str):
            try:
                connected_at = ensure_aware(datetime.fromisoformat(raw))
            except ValueError:
                connected_at = None
    expires = integration.token_expires_at if integration is not None and connected else None
    synced = integration.last_synced_at if integration is not None else None
    return GoogleStatusRead(
        configured=configured,
        connected=connected,
        status=integration.status.value
        if integration is not None
        else IntegrationStatus.NOT_CONNECTED.value,
        account_label=integration.account_label if integration is not None else None,
        granted_services=granted,
        missing_services=missing,
        capabilities={c: c in capabilities for c in ALL_CAPABILITIES},
        missing_capabilities=[c for c in ALL_CAPABILITIES if c not in capabilities],
        scopes=scopes,
        token_expires_at=ensure_aware(expires) if expires else None,
        last_synced_at=ensure_aware(synced) if synced else None,
        last_error=_error_code(integration.last_error) if integration is not None else None,
        connected_at=connected_at,
    )


@router.post(
    "/disconnect",
    response_model=GoogleDisconnectRead,
    summary="Remove the stored Google credentials (no revocation at Google)",
)
async def disconnect(
    user: CurrentUser,
    service: OAuthService,
    body: Annotated[GoogleDisconnectRequest | None, Body()] = None,
) -> GoogleDisconnectRead:
    purge = body.purge_data if body is not None else False
    result = await service.disconnect(user.id, revoke=False, purge_data=purge)
    return GoogleDisconnectRead(
        revoked=result.revoked, revoke_error=result.revoke_error, data_purged=result.data_purged
    )


@router.post(
    "/revoke",
    response_model=GoogleDisconnectRead,
    summary="Revoke NEXUS's access at Google, then remove the stored credentials",
)
async def revoke(
    user: CurrentUser,
    service: OAuthService,
    body: Annotated[GoogleDisconnectRequest | None, Body()] = None,
) -> GoogleDisconnectRead:
    purge = body.purge_data if body is not None else False
    result = await service.disconnect(user.id, revoke=True, purge_data=purge)
    return GoogleDisconnectRead(
        revoked=result.revoked, revoke_error=result.revoke_error, data_purged=result.data_purged
    )

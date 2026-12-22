"""Authenticated Google REST client with automatic token refresh. (Workstream A)

Contract:
- Loads credentials through ``GoogleCredentialStore`` for ``user_id`` (never another user).
- Refreshes the access token when it expires within ``REFRESH_MARGIN_SECONDS`` or after a
  401 (once per request). Refresh locks the integration row (SELECT ... FOR UPDATE), re-reads
  it (another request may have refreshed already), calls the token endpoint, stores the new
  tokens encrypted and commits.
- ``invalid_grant`` on refresh -> ``store.mark_reauthorization_required`` + commit, then
  ``ReauthorizationRequiredError``.
- Error mapping: 401 after refresh -> ReauthorizationRequiredError; 403 with reason
  insufficientPermissions / ACCESS_TOKEN_SCOPE_INSUFFICIENT -> InsufficientScopeError;
  429, or 403 with reason rateLimitExceeded / userRateLimitExceeded / quotaExceeded ->
  ExternalRateLimitError(retry_after from Retry-After); any other 403 (PERMISSION_DENIED /
  forbidden: e.g. a school admin disabled Classroom, or the API is not enabled in the Cloud
  project) -> GoogleAccessDeniedError; 404 -> ExternalNotFoundError;
  410 on a GET -> ExternalServiceError with code "sync_token_expired" (callers reset
  cursors); 5xx / invalid JSON / network -> ExternalServiceError; timeout ->
  ExternalTimeoutError.
- Writes (Phase 6: ``post_json``, ``patch_json``, ``delete``) send a JSON body and optional
  headers (``If-Match``). Extra mapping: 409 -> ExternalConflictError (code
  "duplicate_event" for reason ``duplicate``), 412 -> PreconditionFailedError
  ("event_changed"), 410 -> ExternalGoneError ("external_gone"). A write is never retried,
  except once after a 401 that a token refresh fixes (the request was not processed). An
  ambiguous failure (timeout, network error) is reported as such; the caller decides how to
  confirm the outcome (Calendar inserts use a deterministic id and one GET).
- Every HTTP call (API requests and token-endpoint calls) is bounded as a whole by
  ``asyncio.timeout(GOOGLE_API_TIMEOUT_SECONDS)``: the httpx timeout limits each phase
  (connect, each read, ...), not the total, so a slowly trickling response could otherwise
  run far past it.
- ``pages`` takes an optional monotonic ``deadline``: once it has passed, no further page is
  requested (the first page is always fetched, so a cut-short listing still ends on a page
  carrying ``nextPageToken`` and callers see it as incomplete).
- Never logs or includes in errors: tokens, Authorization headers, codes, client secret,
  request or response bodies (log only method, host+path without query, status, error
  reason).
- The access token is sent only in the Authorization header.
"""

import asyncio
import re
import time
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.logging import get_logger
from app.integrations.errors import (
    ExternalConflictError,
    ExternalGoneError,
    ExternalNotFoundError,
    ExternalRateLimitError,
    ExternalServiceError,
    ExternalTimeoutError,
    GoogleAccessDeniedError,
    InsufficientScopeError,
    IntegrationError,
    IntegrationNotConfiguredError,
    PreconditionFailedError,
    ReauthorizationRequiredError,
)
from app.integrations.google.credentials import GoogleCredentials, GoogleCredentialStore
from app.integrations.google.scopes import (
    GoogleCapability,
    GoogleService,
    has_capability,
    has_service,
    normalize_scopes,
)
from app.integrations.transport import google_http_client
from app.models import Integration

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105 (URL, not a secret)
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
REFRESH_MARGIN_SECONDS = 120

logger = get_logger(__name__)

# Google error reasons / OAuth error codes are short identifiers; anything else is dropped so
# no free text from a response can reach an error message or a log line.
_SAFE_CODE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
_SCOPE_REASONS = frozenset({"insufficientPermissions", "ACCESS_TOKEN_SCOPE_INSUFFICIENT"})
_RATE_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded"})


class TokenEndpointError(Exception):
    """The token endpoint rejected a request. ``error`` is Google's OAuth error code
    (e.g. "invalid_grant"); never contains secrets."""

    def __init__(self, error: str, status_code: int) -> None:
        super().__init__(error)
        self.error = error
        self.status_code = status_code


class SyncTokenExpiredError(ExternalServiceError):
    """HTTP 410 Gone: the sync token / history id is no longer valid. Callers reset their
    cursor and do a full sync."""

    code = "sync_token_expired"


def _safe_code(value: object) -> str | None:
    if isinstance(value, str) and _SAFE_CODE.match(value):
        return value
    return None


def _safe_path(url: httpx.URL) -> str:
    """Path without query; segments that may hold an email address (e.g. calendar ids) are
    replaced so no address reaches the logs."""
    segments = [
        "[redacted]" if "@" in seg or "%40" in seg.lower() else seg for seg in url.path.split("/")
    ]
    return "/".join(segments)


def _retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        value = float(raw.strip())
    except ValueError:
        return None
    if value != value or value < 0 or value == float("inf"):  # NaN / negative / inf
        return None
    return value


async def token_request(
    client: httpx.AsyncClient, settings: Settings, data: dict[str, str]
) -> dict[str, Any]:
    """POST form ``data`` plus client_id/client_secret to GOOGLE_TOKEN_URL and return the JSON.

    Raises TokenEndpointError (4xx with an OAuth ``error``), ExternalServiceError (5xx,
    malformed), ExternalTimeoutError, IntegrationNotConfiguredError (no client config)."""
    client_id = settings.google_client_id
    secret = settings.google_client_secret
    secret_value = secret.get_secret_value() if secret is not None else ""
    if not client_id or not secret_value:
        raise IntegrationNotConfiguredError(
            "Google is not configured: GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET are required."
        )
    form = {**data, "client_id": client_id, "client_secret": secret_value}
    grant_type = _safe_code(data.get("grant_type"))
    # Errors are raised outside the except blocks so no httpx exception is chained.
    error: IntegrationError | None = None
    try:
        async with asyncio.timeout(settings.google_api_timeout_seconds):
            response = await client.post(
                GOOGLE_TOKEN_URL, data=form, headers={"Accept": "application/json"}
            )
    except (httpx.TimeoutException, TimeoutError) as exc:
        logger.warning(
            "google_token_endpoint_error", grant_type=grant_type, error_type=type(exc).__name__
        )
        error = ExternalTimeoutError("Google's token endpoint did not respond in time.")
    except httpx.HTTPError as exc:
        logger.warning(
            "google_token_endpoint_error", grant_type=grant_type, error_type=type(exc).__name__
        )
        error = ExternalServiceError("Could not reach Google's token endpoint.")
    if error is not None:
        raise error

    status = response.status_code
    try:
        body: Any = response.json()
    except ValueError:
        body = None

    if 200 <= status < 300:
        if not isinstance(body, dict):
            logger.warning(
                "google_token_endpoint_error",
                grant_type=grant_type,
                status=status,
                error_type="malformed_response",
            )
            raise ExternalServiceError(
                "Google's token endpoint returned an invalid response.", details={"status": status}
            )
        return body

    oauth_error = _safe_code(body.get("error")) if isinstance(body, dict) else None
    logger.warning(
        "google_token_endpoint_error", grant_type=grant_type, status=status, error=oauth_error
    )
    if 400 <= status < 500 and oauth_error is not None:
        raise TokenEndpointError(oauth_error, status)
    raise ExternalServiceError(
        "Google's token endpoint returned an error.", details={"status": status}
    )


class GoogleApiClient:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        user_id: uuid.UUID,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.session = session
        self.settings = settings
        self.user_id = user_id
        self.now = now
        self.store = GoogleCredentialStore(session, settings, now)
        self._http: httpx.AsyncClient | None = None
        self._creds: GoogleCredentials | None = None

    async def __aenter__(self) -> "GoogleApiClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._http is not None:
            http, self._http = self._http, None
            await http.aclose()

    def _get_http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = google_http_client(self.settings)
        return self._http

    async def integration(self) -> Integration:
        """The user's connected Google integration (IntegrationNotConnectedError)."""
        integration, creds = await self.store.load(self.user_id)
        self._creds = creds
        return integration

    async def _credentials(self) -> GoogleCredentials:
        if self._creds is None:
            _, self._creds = await self.store.load(self.user_id)
        return self._creds

    async def granted_scopes(self) -> list[str]:
        return list((await self._credentials()).scopes)

    async def require_service(self, service: GoogleService) -> None:
        """InsufficientScopeError unless every scope of ``service`` was granted."""
        if not has_service(await self.granted_scopes(), service):
            raise InsufficientScopeError(
                f"Google {service} access was not granted. Reconnect Google and allow it.",
                details={"service": service},
            )

    async def require_capability(self, capability: GoogleCapability) -> None:
        """InsufficientScopeError unless every scope of ``capability`` was granted."""
        if not has_capability(await self.granted_scopes(), capability):
            raise InsufficientScopeError(
                f"Google {capability} access was not granted. Reconnect Google and allow it.",
                details={"capability": capability},
            )

    async def get_json(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Authenticated GET returning the decoded JSON object."""
        return await self._request("GET", url, params)

    async def post_json(
        self,
        url: str,
        body: dict[str, Any],
        params: dict[str, Any] | None = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Authenticated POST with a JSON body. Never retried (except after a 401 refresh)."""
        return await self._request("POST", url, params, json=body, headers=headers)

    async def patch_json(
        self,
        url: str,
        body: dict[str, Any],
        params: dict[str, Any] | None = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Authenticated PATCH with a JSON body (send ``If-Match`` in ``headers``)."""
        return await self._request("PATCH", url, params, json=body, headers=headers)

    async def delete(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Authenticated DELETE; ``{}`` for Google's empty 204 response."""
        return await self._request("DELETE", url, params, headers=headers)

    async def pages(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        *,
        max_pages: int = 20,
        page_token_param: str = "pageToken",  # noqa: S107
        next_token_key: str = "nextPageToken",  # noqa: S107
        deadline: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield each page's JSON, following ``nextPageToken`` up to ``max_pages``.

        With ``deadline`` (a ``clock()`` value, ``time.monotonic`` by default), no page after
        the first is requested once ``clock() >= deadline``; the last yielded page then still
        carries its ``nextPageToken``, which is how callers tell the listing is incomplete."""
        base = dict(params or {})
        page_token: str | None = None
        for index in range(max(max_pages, 0)):
            if page_token is not None and deadline is not None and clock() >= deadline:
                logger.info("google_pages_deadline_reached", host=httpx.URL(url).host, pages=index)
                return
            query = dict(base)
            if page_token is not None:
                query[page_token_param] = page_token
            page = await self.get_json(url, query)
            yield page
            next_token = page.get(next_token_key)
            if not isinstance(next_token, str) or not next_token:
                return
            page_token = next_token
            if index + 1 >= max_pages:
                logger.info("google_pages_truncated", host=httpx.URL(url).host, max_pages=max_pages)

    async def refresh(self, *, force: bool = False) -> None:
        """Refresh the access token if needed (or always with ``force``)."""
        await self._refresh(force=force)

    # --- internals --------------------------------------------------------------------------

    async def _refresh(
        self, *, force: bool, rejected_token: str | None = None
    ) -> GoogleCredentials:
        # Lock the row, then re-read: a concurrent request may already have refreshed.
        integration, creds = await self.store.load(self.user_id, for_update=True)
        now = self.now()
        fresh = not creds.expires_within(now, REFRESH_MARGIN_SECONDS)
        if fresh and (
            (not force and rejected_token is None)
            or (rejected_token is not None and creds.access_token != rejected_token)
        ):
            self._creds = creds
            return creds

        if not creds.refresh_token:
            logger.warning("google_reauthorization_required", reason="no_refresh_token")
            await self.store.mark_reauthorization_required(integration)
            await self.session.commit()
            raise ReauthorizationRequiredError(
                "Google needs to be reconnected (no refresh token is stored)."
            )

        endpoint_error: TokenEndpointError | None = None
        try:
            body = await token_request(
                self._get_http(),
                self.settings,
                {"grant_type": "refresh_token", "refresh_token": creds.refresh_token},
            )
        except TokenEndpointError as exc:
            endpoint_error = exc
        if endpoint_error is not None:
            if endpoint_error.error == "invalid_grant":
                logger.warning("google_reauthorization_required", reason="invalid_grant")
                await self.store.mark_reauthorization_required(integration)
                await self.session.commit()
                raise ReauthorizationRequiredError(
                    "Google access was revoked or expired. Reconnect Google."
                )
            raise ExternalServiceError(
                f"Google token refresh failed ({endpoint_error.error}).",
                details={"status": endpoint_error.status_code, "error": endpoint_error.error},
            )

        access_token = body.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            logger.warning("google_token_refresh_failed", error_type="malformed_response")
            raise ExternalServiceError("Google's token endpoint returned an invalid response.")
        expires_in = body.get("expires_in")
        expires_at = (
            now + timedelta(seconds=float(expires_in))
            if isinstance(expires_in, int | float) and not isinstance(expires_in, bool)
            else None
        )
        new_refresh = body.get("refresh_token")
        scope = body.get("scope")
        token_type = body.get("token_type")
        new_creds = GoogleCredentials(
            access_token=access_token,
            refresh_token=new_refresh
            if isinstance(new_refresh, str) and new_refresh
            else creds.refresh_token,
            expires_at=expires_at,
            scopes=(
                normalize_scopes(scope.split())
                if isinstance(scope, str) and scope.strip()
                else creds.scopes
            ),
            token_type=token_type
            if isinstance(token_type, str) and token_type
            else creds.token_type,
        )
        await self.store.update_tokens(integration, new_creds)
        await self.session.commit()
        logger.info("google_token_refreshed")
        self._creds = new_creds
        return new_creds

    async def _send(
        self,
        method: str,
        url: str,
        params: dict[str, Any] | None,
        creds: GoogleCredentials,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        error: IntegrationError | None = None
        try:
            # The token travels only in the Authorization header, never in the URL. The
            # asyncio timeout bounds the whole request (httpx's only bounds each phase).
            async with asyncio.timeout(self.settings.google_api_timeout_seconds):
                response = await self._get_http().request(
                    method,
                    url,
                    params=params,
                    json=json,
                    # Caller headers first: the Authorization header can never be replaced.
                    headers={**(headers or {}), "Authorization": f"Bearer {creds.access_token}"},
                )
        except (httpx.TimeoutException, TimeoutError) as exc:
            self._log_network(method, url, exc)
            error = ExternalTimeoutError("Google did not respond in time.")
        except httpx.HTTPError as exc:
            self._log_network(method, url, exc)
            error = ExternalServiceError("Could not reach Google.")
        if error is not None:
            raise error
        return response

    @staticmethod
    def _log_network(method: str, url: str, exc: Exception) -> None:
        # Only the class name: str(exc) carries the request URL (with its query).
        parsed = httpx.URL(url)
        logger.warning(
            "google_api_error",
            method=method,
            host=parsed.host,
            path=_safe_path(parsed),
            error_type=type(exc).__name__,
        )

    async def _request(
        self,
        method: str,
        url: str,
        params: dict[str, Any] | None,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        creds = await self._credentials()
        if creds.expires_within(self.now(), REFRESH_MARGIN_SECONDS):
            creds = await self._refresh(force=False)
        response = await self._send(method, url, params, creds, json=json, headers=headers)
        if response.status_code == 401:
            # Google did not process a request it rejected as unauthenticated, so resending
            # once with a fresh token is safe even for a write. No other retry, ever.
            creds = await self._refresh(force=True, rejected_token=creds.access_token)
            response = await self._send(method, url, params, creds, json=json, headers=headers)
        return self._decode(method, response)

    def _decode(self, method: str, response: httpx.Response) -> dict[str, Any]:
        status = response.status_code
        if 200 <= status < 300:
            if not response.content:
                return {}
            try:
                data: Any = response.json()
            except ValueError:
                data = None
            if not isinstance(data, dict):
                self._log_status(method, response, error_type="malformed_response")
                raise ExternalServiceError(
                    "Google returned an invalid response.", details={"status": status}
                )
            return data

        reasons = _error_reasons(response)
        reason = reasons[0] if reasons else None
        self._log_status(method, response, reason=reason)
        details = {"status": status, "reason": reason}
        if status == 401:
            raise ReauthorizationRequiredError(
                "Google rejected the access token. Reconnect Google.", details=details
            )
        if status == 403 and _SCOPE_REASONS.intersection(reasons):
            raise InsufficientScopeError(
                "The granted Google permissions do not allow this request. Reconnect Google.",
                details=details,
            )
        if status == 429 or (status == 403 and _RATE_REASONS.intersection(reasons)):
            raise ExternalRateLimitError(
                "Google rate limit or quota reached; try again later.",
                retry_after=_retry_after(response),
                details=details,
            )
        if status == 403:
            # Checked after scope and rate-limit reasons: a rate-limit 403 may also carry
            # status PERMISSION_DENIED.
            raise GoogleAccessDeniedError(
                "Google denied access to this resource (an administrator may have disabled "
                "the API for this account).",
                details=details,
            )
        if status == 404:
            raise ExternalNotFoundError(
                "Google could not find the requested item.", details=details
            )
        if status == 409:
            conflict = ExternalConflictError(
                "Google reports a conflicting item (it already exists).", details=details
            )
            if "duplicate" in reasons:
                conflict.code = "duplicate_event"
            raise conflict
        if status == 412:
            raise PreconditionFailedError(
                "The item changed at Google since it was last read.", details=details
            )
        if status == 410 and method != "GET":
            raise ExternalGoneError("The item was already deleted at Google.", details=details)
        if status == 410:
            raise SyncTokenExpiredError(
                "Google sync token expired; a full sync is needed.", details=details
            )
        if status >= 500:
            raise ExternalServiceError("Google returned a server error.", details=details)
        suffix = f" ({reason})" if reason else ""
        raise ExternalServiceError(f"Google rejected the request{suffix}.", details=details)

    @staticmethod
    def _log_status(
        method: str,
        response: httpx.Response,
        *,
        reason: str | None = None,
        error_type: str | None = None,
    ) -> None:
        url = response.request.url
        logger.warning(
            "google_api_error",
            method=method,
            host=url.host,
            path=_safe_path(url),
            status=response.status_code,
            reason=reason,
            error_type=error_type,
        )


def _error_reasons(response: httpx.Response) -> list[str]:
    """Safe reason codes from a Google JSON error body (``error.errors[].reason``,
    ``error.details[].reason``, then ``error.status``). Messages are never read."""
    try:
        body: Any = response.json()
    except ValueError:
        return []
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return []
    reasons: list[str] = []
    for key in ("errors", "details"):
        items = error.get(key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    code = _safe_code(item.get("reason"))
                    if code is not None and code not in reasons:
                        reasons.append(code)
    status = _safe_code(error.get("status"))
    if status is not None and status not in reasons:
        reasons.append(status)
    return reasons

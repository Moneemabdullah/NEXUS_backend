"""Errors raised by integrations. All are ``AppError`` subclasses, so an API route can let
them propagate into the standard error envelope. Messages and details never contain tokens,
authorization codes, client secrets or email content."""

from typing import Any

from fastapi import status

from app.core.errors import AppError


class IntegrationError(AppError):
    """Base class. ``code`` is stable and safe to show; agent tools turn these into
    ``ToolError`` messages."""

    status_code = status.HTTP_502_BAD_GATEWAY
    code = "integration_error"


class IntegrationNotConfiguredError(IntegrationError):
    """Server configuration is missing (e.g. GOOGLE_CLIENT_ID or the encryption key)."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    code = "integration_not_configured"


class IntegrationNotConnectedError(IntegrationError):
    """The user has not connected the provider (or disconnected it)."""

    status_code = status.HTTP_409_CONFLICT
    code = "integration_not_connected"


class ReauthorizationRequiredError(IntegrationError):
    """The refresh token was revoked/expired (invalid_grant). The user must reconnect."""

    status_code = status.HTTP_409_CONFLICT
    code = "reauthorization_required"


class InsufficientScopeError(IntegrationError):
    """The granted scopes do not cover the requested operation."""

    status_code = status.HTTP_403_FORBIDDEN
    code = "insufficient_scope"


class GoogleAccessDeniedError(IntegrationError):
    """Google refused access although the token and scopes are valid: e.g. a Workspace / school
    admin disabled the API for the account, or the API is not enabled in the Cloud project.
    Reconnecting does not help; an administrator must allow it."""

    status_code = status.HTTP_403_FORBIDDEN
    code = "google_access_denied"


class OAuthStateError(IntegrationError):
    """Unknown, expired, already used or mismatched OAuth state (possible CSRF)."""

    status_code = status.HTTP_400_BAD_REQUEST
    code = "invalid_oauth_state"


class OAuthCallbackError(IntegrationError):
    """Google returned an error to the callback, or the code exchange failed."""

    status_code = status.HTTP_400_BAD_REQUEST
    code = "oauth_failed"


class ExternalRateLimitError(IntegrationError):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    code = "external_rate_limited"

    def __init__(self, message: str, *, retry_after: float | None = None, details: Any = None):
        super().__init__(message, details=details)
        self.retry_after = retry_after


class ExternalServiceError(IntegrationError):
    """Upstream 5xx, malformed response or network failure."""

    status_code = status.HTTP_502_BAD_GATEWAY
    code = "external_service_error"


class ExternalTimeoutError(IntegrationError):
    status_code = status.HTTP_504_GATEWAY_TIMEOUT
    code = "external_timeout"


class ExternalNotFoundError(IntegrationError):
    status_code = status.HTTP_404_NOT_FOUND
    code = "external_not_found"


class InvalidLocationError(IntegrationError):
    """Weather location missing or not resolvable."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    code = "invalid_location"


class ExternalConflictError(IntegrationError):
    """HTTP 409 on a write. Google Calendar answers an insert whose client-chosen event id
    already exists (or existed: deleted ids stay reserved) with reason ``duplicate``; that
    case carries code ``duplicate_event``."""

    status_code = status.HTTP_409_CONFLICT
    code = "external_conflict"


class PreconditionFailedError(IntegrationError):
    """HTTP 412 for an ``If-Match`` write: the item changed since its etag was read (e.g.
    after the user approved the change)."""

    status_code = status.HTTP_412_PRECONDITION_FAILED
    code = "event_changed"


class ExternalGoneError(IntegrationError):
    """HTTP 410 on a write: the item was already deleted."""

    status_code = status.HTTP_410_GONE
    code = "external_gone"

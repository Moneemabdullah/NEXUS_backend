"""Authentication of ``/api/v1/automation/tick`` calls.

Only the ``Authorization: Bearer <token>`` header is read. The token is compared in constant
time (``hmac.compare_digest`` on bytes) with CRON_SECRET (sent by Vercel Schedules and Vercel
Cron) and AUTOMATION_PINGER_SECRET (an external pinger such as cron-job.org). Both
comparisons run on every request, configured or not, so the timing does not reveal which
secret exists. API_AUTH_SECRET is never accepted here.

A secret passed in the query string is refused (400) before authentication and never read
as a credential: URLs end up in logs and proxies. Nothing here logs headers or tokens.
"""

from __future__ import annotations

import hmac
import re
import secrets
from typing import TYPE_CHECKING

from fastapi import status

from app.core.errors import AppError, UnauthorizedError
from app.models.enums import AutomationTrigger

if TYPE_CHECKING:
    from pydantic import SecretStr
    from starlette.requests import Request

    from app.core.config import Settings

# Query parameter names that look like credentials (compared case-insensitively), plus any
# name containing one of SECRET_QUERY_SUBSTRINGS (e.g. "client_secret", "id_token").
SECRET_QUERY_PARAMS = frozenset(
    {
        "secret",
        "token",
        "key",
        "cron_secret",
        "auth",
        "api_key",
        "apikey",
        "access_token",
        "password",
        "bearer",
        "authorization",
    }
)
SECRET_QUERY_SUBSTRINGS = ("secret", "token")
EXECUTION_ID_HEADER = "ce-id"
VERCEL_CRON_USER_AGENT = "vercel-cron"
MAX_EXECUTION_ID_LENGTH = 128
_EXECUTION_ID = re.compile(r"[\x21-\x7e]{1,128}")
# Compared against when a secret is not configured, so both comparisons always run.
_PLACEHOLDER = secrets.token_bytes(48)


class AutomationNotConfiguredError(AppError):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    code = "automation_not_configured"


class SecretInQueryError(AppError):
    status_code = status.HTTP_400_BAD_REQUEST
    code = "secret_in_query_not_allowed"


class TickRateLimitedError(AppError):
    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    code = "rate_limited"


def is_secret_query_name(name: str) -> bool:
    """True when a query parameter name looks like a credential (case-insensitive)."""
    lowered = name.strip().lower()
    return lowered in SECRET_QUERY_PARAMS or any(s in lowered for s in SECRET_QUERY_SUBSTRINGS)


def reject_secret_in_query(request: Request) -> None:
    """400 when any query parameter is named like a credential. Values are never read."""
    for name in request.query_params:
        if is_secret_query_name(name):
            raise SecretInQueryError(
                "Secrets are accepted only in the Authorization header, never in the URL."
            )


def _bearer(request: Request) -> bytes | None:
    header = request.headers.get("authorization")
    if not header:
        return None
    scheme, _, token = header.partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        return None
    # Header values arrive latin-1 decoded; encode back losslessly.
    return token.encode("latin-1", errors="replace")


def _secret_bytes(secret: SecretStr | None, ok: bool) -> bytes:
    if ok and secret is not None:
        return secret.get_secret_value().encode("ascii")
    return _PLACEHOLDER


def verify_tick_request(settings: Settings, request: Request) -> AutomationTrigger:
    """Authenticate one tick request and classify its trigger.

    Raises 400 ``secret_in_query_not_allowed``, 503 ``automation_not_configured`` (neither
    secret configured) or 401 ``unauthorized`` (missing, malformed or wrong token).
    """
    reject_secret_in_query(request)
    cron_ok, pinger_ok = settings.cron_secret_ok, settings.pinger_secret_ok
    if not (cron_ok or pinger_ok):
        raise AutomationNotConfiguredError(
            "Automation is not configured: set CRON_SECRET and/or AUTOMATION_PINGER_SECRET "
            "(32-256 characters of A-Z a-z 0-9 _ -)."
        )
    token = _bearer(request)
    presented = token if token is not None else b""
    # Both comparisons always run (no short-circuit).
    cron_match = hmac.compare_digest(presented, _secret_bytes(settings.cron_secret, cron_ok))
    pinger_match = hmac.compare_digest(
        presented, _secret_bytes(settings.automation_pinger_secret, pinger_ok)
    )
    if token is None or not ((cron_match and cron_ok) or (pinger_match and pinger_ok)):
        raise UnauthorizedError("Missing or invalid automation credentials.")
    return classify_trigger(request)


def classify_trigger(request: Request) -> AutomationTrigger:
    """``vercel_schedule`` when a ``ce-id`` is present, ``vercel_cron`` for the
    ``vercel-cron`` user agent without one, else ``pinger``."""
    if execution_id(request) is not None:
        return AutomationTrigger.VERCEL_SCHEDULE
    user_agent = request.headers.get("user-agent", "")
    if user_agent.lower().startswith(VERCEL_CRON_USER_AGENT):
        return AutomationTrigger.VERCEL_CRON
    return AutomationTrigger.PINGER


def execution_id(request: Request) -> str | None:
    """Vercel's ``ce-id`` (identical on duplicate deliveries), or None when absent or not a
    short printable token (an unusable value is ignored, never truncated)."""
    value = request.headers.get(EXECUTION_ID_HEADER)
    if value is None:
        return None
    value = value.strip()
    if not _EXECUTION_ID.fullmatch(value):
        return None
    return value

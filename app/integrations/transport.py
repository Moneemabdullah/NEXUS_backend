"""HTTP clients for external APIs. Production always talks to the real endpoints; tests set
``GOOGLE_TRANSPORT`` / ``WEATHER_TRANSPORT`` (contextvars) to an ``httpx.MockTransport``.

httpx/httpcore request logging is held at WARNING by ``configure_logging`` and Google tokens
travel only in the Authorization header (never in URLs), so nothing secret reaches logs.
"""

from contextvars import ContextVar

import httpx

from app.core.config import Settings

GOOGLE_TRANSPORT: ContextVar[httpx.AsyncBaseTransport | None] = ContextVar(
    "GOOGLE_TRANSPORT", default=None
)
WEATHER_TRANSPORT: ContextVar[httpx.AsyncBaseTransport | None] = ContextVar(
    "WEATHER_TRANSPORT", default=None
)

USER_AGENT = "NEXUS/0.1 (personal assistant backend)"


def _timeout(total: float) -> httpx.Timeout:
    return httpx.Timeout(total, connect=min(total, 5.0))


def google_http_client(settings: Settings) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=_timeout(settings.google_api_timeout_seconds),
        transport=GOOGLE_TRANSPORT.get(),
        headers={"User-Agent": USER_AGENT},
        follow_redirects=False,
    )


def weather_http_client(settings: Settings) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=_timeout(settings.weather_api_timeout_seconds),
        transport=WEATHER_TRANSPORT.get(),
        headers={"User-Agent": USER_AGENT},
        follow_redirects=False,
    )

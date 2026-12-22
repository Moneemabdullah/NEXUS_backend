"""The exact Google OAuth scopes NEXUS requests. All read-only; nothing else is ever added.

- identity: ``openid`` and ``userinfo.email``, only to label which Google account is linked.
- Calendar: ``calendar.readonly``. The calendar list needs it (``calendar.events.readonly``
  cannot list calendars).
- Classroom: ``classroom.courses.readonly`` (enrolled courses),
  ``classroom.coursework.me.readonly`` (own coursework, due dates and own submission state)
  and ``classroom.announcements.readonly``.
- Gmail: ``gmail.readonly``. ``gmail.metadata`` forbids search queries and message bodies.

Never requested: any write/send/modify/delete scope, rosters, guardians or Drive.
"""

from typing import Literal

GoogleService = Literal["calendar", "classroom", "gmail"]
ALL_SERVICES: tuple[GoogleService, ...] = ("calendar", "classroom", "gmail")

_BASE = "https://www.googleapis.com/auth/"

IDENTITY_SCOPES: tuple[str, ...] = ("openid", _BASE + "userinfo.email")

SERVICE_SCOPES: dict[GoogleService, tuple[str, ...]] = {
    "calendar": (_BASE + "calendar.readonly",),
    "classroom": (
        _BASE + "classroom.courses.readonly",
        _BASE + "classroom.coursework.me.readonly",
        _BASE + "classroom.announcements.readonly",
    ),
    "gmail": (_BASE + "gmail.readonly",),
}

ALLOWED_SCOPES: frozenset[str] = frozenset(
    IDENTITY_SCOPES + tuple(s for scopes in SERVICE_SCOPES.values() for s in scopes)
)

# Google reports some requested scopes under a short alias in the token response
# (``email`` for ``userinfo.email``; the legacy ``classroom.student-submissions.me.readonly``
# name for ``classroom.coursework.me.readonly``). Both were seen in live token responses.
# Aliases map only onto scopes NEXUS requests, and only read-only ones.
SCOPE_ALIASES: dict[str, str] = {
    "email": _BASE + "userinfo.email",
    _BASE + "classroom.student-submissions.me.readonly": _BASE + "classroom.coursework.me.readonly",
}


def normalize_scopes(scopes: list[str]) -> list[str]:
    """Map Google's short scope aliases to their full form, de-duplicated, order kept."""
    result: list[str] = []
    for scope in scopes:
        full = SCOPE_ALIASES.get(scope, scope)
        if full not in result:
            result.append(full)
    return result


def scopes_for(services: tuple[GoogleService, ...] | list[GoogleService]) -> list[str]:
    """Identity scopes + the scopes of the given services, de-duplicated, stable order."""
    result: list[str] = list(IDENTITY_SCOPES)
    for service in ALL_SERVICES:
        if service in services:
            result += [s for s in SERVICE_SCOPES[service] if s not in result]
    return result


def granted_services(scopes: list[str]) -> list[GoogleService]:
    """Services whose every required scope was granted."""
    granted = set(scopes)
    return [s for s in ALL_SERVICES if set(SERVICE_SCOPES[s]) <= granted]


def has_service(scopes: list[str], service: GoogleService) -> bool:
    return set(SERVICE_SCOPES[service]) <= set(scopes)

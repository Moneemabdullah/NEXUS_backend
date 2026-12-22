"""Authentication: who is calling.

Two mechanisms, checked in this order:

1. ``Authorization: Bearer <API_AUTH_SECRET>`` — server-to-server calls from the portfolio
   admin panel's backend. The secret identifies the single NEXUS owner (``OWNER_EMAIL``).
   This is the only mechanism available in preview/production.
2. ``X-Dev-User-Email: <email>`` — DEVELOPMENT ONLY. Active only when ``DEV_AUTH_ENABLED=true``
   and ``ENVIRONMENT`` is development or test. Lets local testing act as any user.

A client-supplied user id is never accepted. Everything downstream receives the resolved
``User`` and scopes every query by its id.
"""

import hmac
import re
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_app_settings
from app.core.errors import AppError, UnauthorizedError
from app.core.logging import get_logger
from app.database.session import get_db_session
from app.models import User

logger = get_logger(__name__)

DEV_USER_HEADER = "X-Dev-User-Email"
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s]{2,63}$")


class AuthNotConfiguredError(AppError):
    status_code = 503
    code = "auth_not_configured"


def _unauthorized(message: str) -> UnauthorizedError:
    return UnauthorizedError(message)


def _bearer_token(request: Request) -> str | None:
    header = request.headers.get("authorization")
    if not header:
        return None
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise _unauthorized("Malformed Authorization header; expected 'Bearer <token>'.")
    return token.strip()


async def get_or_create_user(session: AsyncSession, email: str) -> User:
    normalized = email.strip().lower()
    query = select(User).where(func.lower(User.email) == normalized)
    user = await session.scalar(query)
    if user is not None:
        return user
    user = User(email=normalized)
    session.add(user)
    try:
        await session.commit()
    except IntegrityError:  # created concurrently by another request
        await session.rollback()
        user = await session.scalar(query)
        if user is None:
            raise
    logger.info("user_created", user_id=str(user.id))
    return user


async def get_current_user(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> User:
    token = _bearer_token(request)
    if token is not None:
        secret = settings.api_auth_secret
        if secret is None:
            raise _unauthorized("Bearer authentication is not configured on this server.")
        if not hmac.compare_digest(token.encode(), secret.get_secret_value().encode()):
            raise _unauthorized("Invalid credentials.")
        if not settings.owner_email:
            raise AuthNotConfiguredError("OWNER_EMAIL must be set to use bearer authentication.")
        user = await get_or_create_user(session, settings.owner_email)
    elif settings.dev_auth_active and (dev_email := request.headers.get(DEV_USER_HEADER)):
        if not _EMAIL.match(dev_email.strip()):
            raise _unauthorized(f"{DEV_USER_HEADER} must be an email address.")
        user = await get_or_create_user(session, dev_email)
    else:
        raise _unauthorized("Authentication required.")

    if not user.is_active:
        raise _unauthorized("This account is disabled.")
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]

"""Secure account linking: single-use, expiring, hashed link codes.

Only the SHA-256 hex of a code is stored. The plain code is returned once, to the authenticated
owner who issued it, and never logged or put in an exception message. Identity is the numeric
Telegram user id of whoever redeems the code; usernames are display data only.
"""

import hashlib
import re
import secrets
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError
from app.core.logging import get_logger
from app.models import (
    Integration,
    IntegrationProvider,
    IntegrationStatus,
    TelegramAccount,
    TelegramLinkCode,
)
from app.telegram.schemas import TgUser
from app.utils.time import ensure_aware

logger = get_logger(__name__)

#: Accepted shape of a code (``secrets.token_urlsafe(24)`` gives 32 such characters). Checked
#: before any database access so junk input never reaches a query.
_CODE_SHAPE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")
_CODE_BYTES = 24
_INVALID_CODE_MESSAGE = "This link code is invalid or has expired."
_CONFLICT_MESSAGE = "This Telegram account is already linked to another NEXUS account."

#: Issue rate limit, counted from stored rows (no in-memory state on serverless).
ISSUE_LIMIT = 5
ISSUE_WINDOW = timedelta(minutes=10)


class LinkCodeError(Exception):
    """The code is unknown, expired, used or revoked. One generic reason, on purpose."""


class TelegramAccountConflictError(AppError):
    """This Telegram account is already linked to a different NEXUS user."""

    status_code = 409
    code = "telegram_account_conflict"


class LinkCodeRateLimitError(AppError):
    status_code = 429
    code = "rate_limited"


@dataclass(frozen=True)
class IssuedLinkCode:
    code: str  # plain code, shown once to the authenticated owner; never stored or logged
    expires_at: datetime


def hash_code(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def _account_label(telegram_user: TgUser) -> str | None:
    if telegram_user.username:
        return f"@{telegram_user.username}"
    return telegram_user.first_name or None


class TelegramLinkService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.session = session
        self.settings = settings
        self.now = now

    async def issue_code(self, user_id: uuid.UUID) -> IssuedLinkCode:
        """Revoke the user's unused codes, store the new code's hash, commit."""
        now = self.now()
        recent = await self.session.scalar(
            select(func.count())
            .select_from(TelegramLinkCode)
            .where(
                TelegramLinkCode.user_id == user_id,
                TelegramLinkCode.created_at > now - ISSUE_WINDOW,
            )
        )
        if (recent or 0) >= ISSUE_LIMIT:
            raise LinkCodeRateLimitError(
                "Too many link codes were requested. Try again in a few minutes."
            )

        code = secrets.token_urlsafe(_CODE_BYTES)
        expires_at = now + timedelta(minutes=self.settings.telegram_link_code_ttl_minutes)
        await self._revoke_unused_codes(user_id, now)
        self.session.add(
            TelegramLinkCode(
                user_id=user_id,
                code_hash=hash_code(code),
                expires_at=expires_at,
                created_at=now,
            )
        )
        await self.session.commit()
        logger.info("telegram_link_code_issued", user_id=str(user_id))
        return IssuedLinkCode(code=code, expires_at=expires_at)

    async def redeem(self, code: str, *, telegram_user: TgUser, chat_id: int) -> TelegramAccount:
        """Atomically consume a valid code and link (or relink) the account; commit.

        Raises LinkCodeError or TelegramAccountConflictError. Both are raised before anything is
        modified, so the session is left clean and NOT rolled back (objects the caller loaded
        stay usable; the row locks taken are released when the caller's transaction ends).
        A database error (including losing a unique-constraint race, reported as
        TelegramAccountConflictError) rolls the session back, which expires loaded objects.
        """
        candidate = code.strip()
        if not _CODE_SHAPE.fullmatch(candidate):
            raise LinkCodeError(_INVALID_CODE_MESSAGE)

        try:
            account = await self._redeem_locked(
                hash_code(candidate), telegram_user=telegram_user, chat_id=chat_id
            )
            await self.session.commit()
        except (LinkCodeError, TelegramAccountConflictError):
            raise  # raised before anything was modified; nothing to undo
        except IntegrityError:
            # A concurrent redeem linked this Telegram account to someone else first.
            await self.session.rollback()
            raise TelegramAccountConflictError(_CONFLICT_MESSAGE) from None
        except BaseException:
            await self.session.rollback()
            raise
        logger.info("telegram_account_linked", user_id=str(account.user_id))
        return account

    async def _redeem_locked(
        self, code_hash: str, *, telegram_user: TgUser, chat_id: int
    ) -> TelegramAccount:
        now = self.now()
        row = await self.session.scalar(
            select(TelegramLinkCode)
            .where(TelegramLinkCode.code_hash == code_hash)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            row is None
            or row.used_at is not None
            or row.revoked_at is not None
            or ensure_aware(row.expires_at) <= now
        ):
            raise LinkCodeError(_INVALID_CODE_MESSAGE)

        owner_id = row.user_id
        holder = await self.session.scalar(
            select(TelegramAccount)
            .where(TelegramAccount.telegram_user_id == telegram_user.id)
            .with_for_update()
        )
        if holder is not None and holder.user_id != owner_id and holder.is_active:
            raise TelegramAccountConflictError(_CONFLICT_MESSAGE)

        account = await self.session.scalar(
            select(TelegramAccount).where(TelegramAccount.user_id == owner_id).with_for_update()
        )
        if (
            account is not None
            and account.is_active
            and account.telegram_user_id != telegram_user.id
        ):
            # Moving an active link needs an explicit unlink first (admin API or /unlink from
            # the linked chat), so a leaked code can't silently take over the channel.
            raise TelegramAccountConflictError(
                "NEXUS is already linked to another Telegram account. Unlink it first."
            )

        # Every check passed; only now is anything modified.
        row.used_at = now
        row.used_by_telegram_user_id = telegram_user.id
        if holder is not None and holder.user_id != owner_id:
            await self.session.delete(holder)
            # Flush now: the unit of work would otherwise run the delete after the update below
            # and trip the unique constraint on telegram_user_id.
            await self.session.flush()

        if account is None:
            account = TelegramAccount(user_id=owner_id, telegram_user_id=telegram_user.id)
            self.session.add(account)
        elif account.telegram_user_id != telegram_user.id:
            account.telegram_user_id = telegram_user.id
            account.conversation_id = None
        account.telegram_chat_id = chat_id
        account.username = telegram_user.username[:64] if telegram_user.username else None
        account.first_name = telegram_user.first_name[:128] or None
        account.is_active = True
        account.linked_at = now
        account.unlinked_at = None

        await self._revoke_unused_codes(owner_id, now)
        integration = await self._integration(owner_id)
        if integration is None:
            integration = Integration(user_id=owner_id, provider=IntegrationProvider.TELEGRAM)
            self.session.add(integration)
        integration.status = IntegrationStatus.CONNECTED
        integration.account_label = _account_label(telegram_user)
        integration.external_account_id = str(telegram_user.id)
        integration.last_error = None
        await self.session.flush()
        return account

    async def active_account_for_telegram_user(
        self, telegram_user_id: int
    ) -> TelegramAccount | None:
        return await self.session.scalar(
            select(TelegramAccount).where(
                TelegramAccount.telegram_user_id == telegram_user_id,
                TelegramAccount.is_active.is_(True),
            )
        )

    async def account_for_user(self, user_id: uuid.UUID) -> TelegramAccount | None:
        """The user's account row, active or not."""
        return await self.session.scalar(
            select(TelegramAccount).where(TelegramAccount.user_id == user_id)
        )

    async def unlink(self, user_id: uuid.UUID) -> bool:
        """Deactivate the link and revoke unused codes; commit. False if nothing was linked."""
        account = await self.session.scalar(
            select(TelegramAccount).where(TelegramAccount.user_id == user_id).with_for_update()
        )
        if account is None or not account.is_active:
            return False
        now = self.now()
        account.is_active = False
        account.unlinked_at = now
        await self._revoke_unused_codes(user_id, now)
        integration = await self._integration(user_id)
        if integration is not None:
            integration.status = IntegrationStatus.REVOKED
        await self.session.commit()
        logger.info("telegram_account_unlinked", user_id=str(user_id))
        return True

    # --- helpers -------------------------------------------------------------------------

    async def _revoke_unused_codes(self, user_id: uuid.UUID, now: datetime) -> None:
        await self.session.execute(
            update(TelegramLinkCode)
            .where(
                TelegramLinkCode.user_id == user_id,
                TelegramLinkCode.used_at.is_(None),
                TelegramLinkCode.revoked_at.is_(None),
            )
            .values(revoked_at=now)
            .execution_options(synchronize_session=False)
        )

    async def _integration(self, user_id: uuid.UUID) -> Integration | None:
        return await self.session.scalar(
            select(Integration).where(
                Integration.user_id == user_id,
                Integration.provider == IntegrationProvider.TELEGRAM,
            )
        )

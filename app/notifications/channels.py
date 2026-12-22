"""Delivery channels for notifications.

A channel adapter turns one stored ``Notification`` into one outbound message and reports the
result in channel-independent terms: either a ``SendResult`` or a ``ChannelSendError`` whose
``kind`` tells ``NotificationService`` what to do next (fail, retry, wait, or give up because
the outcome is unknown). The service never sees channel-specific exceptions, so adding a
channel (e.g. email) means adding an adapter, not changing the retry logic.
"""

import uuid
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Notification, NotificationChannel, TelegramAccount
from app.telegram.api import BotApi
from app.telegram.errors import (
    TelegramAuthError,
    TelegramBadRequestError,
    TelegramError,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotConfiguredError,
    TelegramNotFoundError,
    TelegramRateLimitError,
    TelegramServerError,
    TelegramTimeoutError,
)
from app.telegram.formatting import escape


class FailureKind(StrEnum):
    PERMANENT = "permanent"  # retrying will not help
    TRANSIENT = "transient"  # not delivered; retrying may succeed
    RATE_LIMITED = "rate_limited"  # not delivered; retry after ``retry_after`` seconds
    UNKNOWN = "unknown"  # may or may not have been delivered; never retried automatically


@dataclass(frozen=True)
class SendResult:
    provider_message_id: str | None


class ChannelSendError(Exception):
    """A failed send, classified. ``code`` is a short stable code; ``description`` is the
    provider's sanitized error text (never the message text)."""

    def __init__(
        self,
        kind: FailureKind,
        code: str,
        *,
        description: str | None = None,
        retry_after: float | None = None,
        error_class: str | None = None,
    ) -> None:
        super().__init__(code)
        self.kind = kind
        self.code = code
        self.description = description
        self.retry_after = retry_after
        self.error_class = error_class or type(self).__name__


class NotificationChannelAdapter(Protocol):
    channel: NotificationChannel

    async def is_linked(self, user_id: uuid.UUID) -> bool:
        """Whether the user currently has a usable destination on this channel."""
        ...

    async def send(self, notification: Notification) -> SendResult:
        """Send once. Raises ``ChannelSendError`` on any failure."""
        ...


def render_telegram_text(notification: Notification) -> str:
    """Bold, escaped title then the body. The body is Telegram HTML escaped by the caller."""
    return f"<b>{escape(notification.title)}</b>\n\n{notification.message}"


def _classify_telegram(exc: TelegramError) -> ChannelSendError:
    name = type(exc).__name__
    kind: FailureKind
    code: str
    note: str | None = None
    match exc:
        case TelegramForbiddenError():
            kind, code = FailureKind.PERMANENT, "chat_unreachable"
            note = "bot blocked or removed; Telegram link left active"
        case TelegramBadRequestError():
            kind, code = FailureKind.PERMANENT, "bad_request"
        case TelegramNotConfiguredError():
            kind, code = FailureKind.PERMANENT, "telegram_not_configured"
        case TelegramAuthError() | TelegramNotFoundError():
            kind, code = FailureKind.PERMANENT, "telegram_auth_failed"
        case TelegramRateLimitError():
            kind, code = FailureKind.RATE_LIMITED, "rate_limited"
        case TelegramTimeoutError():
            kind, code = FailureKind.UNKNOWN, "timeout_delivery_unknown"
        case TelegramServerError() | TelegramNetworkError():
            kind, code = FailureKind.TRANSIENT, "telegram_unavailable"
        case _:
            kind, code = FailureKind.PERMANENT, "telegram_error"
    description = exc.description if note is None else f"{exc.description} ({note})"
    return ChannelSendError(
        kind, code, description=description, retry_after=exc.retry_after, error_class=name
    )


class TelegramChannelAdapter:
    """Sends to the user's ACTIVE linked Telegram account.

    SENT means the Bot API accepted the message. Telegram gives bots no delivery or read
    receipts, so ``delivered_at`` is never set for this channel.
    """

    channel = NotificationChannel.TELEGRAM

    def __init__(self, session: AsyncSession, bot: BotApi) -> None:
        self.session = session
        self.bot = bot

    async def _account(self, user_id: uuid.UUID) -> TelegramAccount | None:
        return await self.session.scalar(
            select(TelegramAccount).where(
                TelegramAccount.user_id == user_id, TelegramAccount.is_active.is_(True)
            )
        )

    async def is_linked(self, user_id: uuid.UUID) -> bool:
        return await self._account(user_id) is not None

    async def send(self, notification: Notification) -> SendResult:
        account = await self._account(notification.user_id)
        if account is None:
            raise ChannelSendError(
                FailureKind.PERMANENT,
                "telegram_not_linked",
                description="no active Telegram account linked",
                error_class="ChannelNotLinked",
            )
        reply_markup = notification.payload.get("reply_markup") if notification.payload else None
        try:
            sent = await self.bot.send_message(
                account.telegram_chat_id,
                render_telegram_text(notification),
                reply_markup=reply_markup,
            )
        except TelegramError as exc:
            raise _classify_telegram(exc) from exc
        return SendResult(provider_message_id=str(sent.message_id))

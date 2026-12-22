"""NotificationService: create, deliver, retry and record notifications.

Serverless-friendly: there are no background workers, threads or in-memory queues. Delivery
happens inside the calling request and is bounded (at most ``_MAX_INLINE_RETRIES`` short
inline retries). Anything not delivered stays QUEUED with ``next_attempt_at``; the
``reminder_dispatch`` automation job (each tick, and opportunistically after an owner's
Telegram reply) calls ``deliver_due`` to retry it.

Guarantees:

* A notification is sent at most once by this service. ``deliver`` first claims the row with
  a conditional UPDATE (QUEUED -> SENDING) and commits the claim before calling the channel,
  so concurrent requests cannot both send it. SENT, SENDING, FAILED and UNKNOWN rows are never
  claimed.
* SENT means the channel accepted the message (Telegram returned a message id), not that the
  person read it. Telegram has no delivery receipts for bots, so ``delivered_at`` stays NULL.
* A timeout leaves the row UNKNOWN: the message may have arrived, so it is never retried
  automatically (that could duplicate it).
* Every attempt increments ``attempts`` and every state change is committed.
* ``error_summary`` holds a short code plus the provider's redacted error text, never the
  message text. Logs carry only id, type, status and error class.
"""

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError
from app.core.logging import get_logger
from app.models import Notification, NotificationChannel, NotificationStatus, NotificationType
from app.notifications.channels import (
    ChannelSendError,
    FailureKind,
    NotificationChannelAdapter,
    TelegramChannelAdapter,
)
from app.telegram.api import BotApi
from app.telegram.formatting import truncate
from app.utils.redaction import redact_text
from app.utils.time import ensure_aware

logger = get_logger(__name__)

# Short waits done inside the request for transient failures (seconds, per inline retry).
_INLINE_BACKOFF = (0.5, 1.0)
_MAX_INLINE_RETRIES = len(_INLINE_BACKOFF)
# Wait before a scheduler retries a transient failure that ran out of inline retries.
_DEFERRED_BACKOFF_BASE_SECONDS = 30.0
_DEFERRED_BACKOFF_MAX_SECONDS = 900.0
_DEFAULT_RETRY_AFTER_SECONDS = 1.0
_ERROR_DESCRIPTION_LIMIT = 300
_TITLE_LIMIT = 200

Sleep = Callable[[float], Awaitable[None]]


# A SENDING claim older than this belongs to a request that died mid-delivery.
STUCK_SENDING_SECONDS = 600


class ChannelNotLinkedError(AppError):
    status_code = 409
    code = "telegram_not_linked"


@dataclass(frozen=True)
class NotificationDraft:
    user_id: uuid.UUID
    notification_type: NotificationType
    title: str
    message: str  # Telegram HTML, already escaped by the caller
    # Non-secret extras. "reply_markup" (inline keyboard) is sent with the message.
    payload: dict[str, Any] = field(default_factory=dict)
    dedupe_key: str | None = None
    channel: NotificationChannel = NotificationChannel.TELEGRAM


def _summary(code: str, description: str | None) -> str:
    if not description:
        return code
    return f"{code}: {redact_text(description, max_length=_ERROR_DESCRIPTION_LIMIT)}"


def _deferred_backoff(attempts: int) -> timedelta:
    seconds = _DEFERRED_BACKOFF_BASE_SECONDS * 2 ** max(attempts - 1, 0)
    return timedelta(seconds=min(seconds, _DEFERRED_BACKOFF_MAX_SECONDS))


class NotificationService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        bot: BotApi,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        *,
        sleep: Sleep = asyncio.sleep,
        adapters: Mapping[NotificationChannel, NotificationChannelAdapter] | None = None,
    ) -> None:
        self.session = session
        self.settings = settings
        self.bot = bot
        self.now = now
        self.sleep = sleep
        self.adapters: dict[NotificationChannel, NotificationChannelAdapter] = (
            dict(adapters)
            if adapters is not None
            else {NotificationChannel.TELEGRAM: TelegramChannelAdapter(session, bot)}
        )

    # --- creation ------------------------------------------------------------------------

    async def _find_by_dedupe(self, user_id: uuid.UUID, dedupe_key: str) -> Notification | None:
        return await self.session.scalar(
            select(Notification)
            .where(Notification.user_id == user_id, Notification.dedupe_key == dedupe_key)
            .execution_options(populate_existing=True)
        )

    async def create(self, draft: NotificationDraft, *, commit: bool = True) -> Notification:
        """Store as QUEUED; idempotent on (user_id, dedupe_key): a dedupe hit returns the
        existing row. Commits, unless ``commit=False``: then the row is only flushed and the
        caller commits it together with its own changes (e.g. a reminder transition).

        The INSERT runs in a savepoint, so a concurrent insert with the same dedupe key rolls
        back only that savepoint, never the caller's transaction or its loaded objects."""
        if draft.dedupe_key is not None:
            existing = await self._find_by_dedupe(draft.user_id, draft.dedupe_key)
            if existing is not None:
                return existing
        now = self.now()
        row = Notification(
            user_id=draft.user_id,
            channel=draft.channel,
            notification_type=draft.notification_type,
            title=truncate(draft.title, _TITLE_LIMIT),
            message=draft.message,
            payload=dict(draft.payload),
            status=NotificationStatus.QUEUED,
            dedupe_key=draft.dedupe_key,
            attempts=0,
            scheduled_at=now,
            next_attempt_at=now,
        )
        try:
            async with self.session.begin_nested():
                self.session.add(row)
                await self.session.flush()
        except IntegrityError:
            # Created concurrently with the same dedupe key: only the savepoint was rolled
            # back (the pending row is discarded); return the winner's row.
            if draft.dedupe_key is None:
                raise
            existing = await self._find_by_dedupe(draft.user_id, draft.dedupe_key)
            if existing is None:
                raise
            if commit:
                await self.session.commit()
            return existing
        if commit:
            await self.session.commit()
        await self.session.refresh(row)
        self._log(row)
        return row

    # --- delivery ------------------------------------------------------------------------

    async def _reload(self, notification_id: uuid.UUID) -> Notification:
        row = await self.session.get(Notification, notification_id, populate_existing=True)
        if row is None:  # pragma: no cover - deleted underneath us
            raise LookupError("notification disappeared")
        return row

    async def _claim(self, notification_id: uuid.UUID) -> bool:
        """QUEUED -> SENDING with attempts+1, atomically. True only for the one winner."""
        result = cast(
            CursorResult[Any],
            await self.session.execute(
                update(Notification)
                .where(
                    Notification.id == notification_id,
                    Notification.status == NotificationStatus.QUEUED,
                )
                .values(
                    status=NotificationStatus.SENDING,
                    attempts=Notification.attempts + 1,
                    updated_at=self.now(),
                )
                .execution_options(synchronize_session=False)
            ),
        )
        await self.session.commit()
        return result.rowcount == 1

    async def _commit(self, row: Notification, error_class: str | None = None) -> Notification:
        row.updated_at = self.now()
        await self.session.commit()
        await self.session.refresh(row)
        self._log(row, error_class)
        return row

    async def _next_attempt(self, row: Notification) -> None:
        row.attempts += 1
        await self._commit(row)

    async def _fail(
        self, row: Notification, code: str, description: str | None, error_class: str | None
    ) -> Notification:
        row.status = NotificationStatus.FAILED
        row.failed_at = self.now()
        row.next_attempt_at = None
        row.error_summary = _summary(code, description)
        return await self._commit(row, error_class)

    async def _requeue(
        self, row: Notification, delay: timedelta, err: ChannelSendError
    ) -> Notification:
        row.status = NotificationStatus.QUEUED
        row.next_attempt_at = self.now() + delay
        row.error_summary = _summary(err.code, err.description)
        return await self._commit(row, err.error_class)

    async def deliver(self, notification: Notification) -> Notification:
        """Attempt delivery now (bounded retries). Never re-sends a SENT notification.

        Only a QUEUED row is attempted; any other status is returned unchanged.
        """
        notification_id = notification.id
        if not await self._claim(notification_id):
            return await self._reload(notification_id)
        row = await self._reload(notification_id)

        adapter = self.adapters.get(row.channel)
        if adapter is None:
            return await self._fail(row, "channel_unsupported", None, None)

        max_attempts = self.settings.notification_max_attempts
        inline_retries = 0
        while True:
            try:
                result = await adapter.send(row)
            except ChannelSendError as err:
                if err.kind is FailureKind.PERMANENT:
                    return await self._fail(row, err.code, err.description, err.error_class)
                if err.kind is FailureKind.UNKNOWN:
                    row.status = NotificationStatus.UNKNOWN
                    row.next_attempt_at = None
                    row.error_summary = _summary(err.code, err.description)
                    return await self._commit(row, err.error_class)

                exhausted = row.attempts >= max_attempts
                if exhausted:
                    detail = _summary(err.code, err.description)
                    return await self._fail(row, "retries_exhausted", detail, err.error_class)

                if err.kind is FailureKind.RATE_LIMITED:
                    wait = (
                        err.retry_after
                        if err.retry_after is not None
                        else _DEFAULT_RETRY_AFTER_SECONDS
                    )
                    inline_ok = (
                        wait <= self.settings.notification_max_inline_retry_seconds
                        and inline_retries < _MAX_INLINE_RETRIES
                    )
                    if not inline_ok:
                        return await self._requeue(row, timedelta(seconds=wait), err)
                else:  # TRANSIENT: not delivered, safe to retry
                    if inline_retries >= _MAX_INLINE_RETRIES:
                        return await self._requeue(row, _deferred_backoff(row.attempts), err)
                    wait = _INLINE_BACKOFF[inline_retries]

                self._log(row, err.error_class)
                await self.sleep(wait)
                inline_retries += 1
                await self._next_attempt(row)
                continue
            except Exception as exc:
                # Unexpected failure mid-send: we cannot tell whether it went out.
                row.status = NotificationStatus.UNKNOWN
                row.next_attempt_at = None
                row.error_summary = "internal_error"
                await self._commit(row, type(exc).__name__)
                raise

            now = self.now()
            row.status = NotificationStatus.SENT
            row.sent_at = now
            row.next_attempt_at = None
            row.provider_message_id = result.provider_message_id
            return await self._commit(row)

    async def notify(self, draft: NotificationDraft) -> Notification:
        """create + deliver.

        A deduplicated existing row is returned as is, and delivered only if it is still
        QUEUED and due (a rate-limited row waits for its ``next_attempt_at``).
        """
        row = await self.create(draft)
        if row.status is not NotificationStatus.QUEUED:
            return row
        if row.next_attempt_at is not None and ensure_aware(row.next_attempt_at) > self.now():
            return row
        return await self.deliver(row)

    async def deliver_due(self, *, limit: int = 20) -> int:
        """Deliver QUEUED notifications whose next_attempt_at has passed (called by the
        ``reminder_dispatch`` job); returns how many were attempted.

        Rows stuck in SENDING (the request died between claim and result) are first moved to
        UNKNOWN: the message may or may not have gone out, so it is never resent automatically.
        """
        stuck_before = self.now() - timedelta(seconds=STUCK_SENDING_SECONDS)
        await self.session.execute(
            update(Notification)
            .where(
                Notification.status == NotificationStatus.SENDING,
                Notification.updated_at < stuck_before,
            )
            .values(status=NotificationStatus.UNKNOWN, error_summary="stuck_sending")
            .execution_options(synchronize_session="fetch")
        )
        await self.session.commit()
        ids = (
            await self.session.scalars(
                select(Notification.id)
                .where(
                    Notification.status == NotificationStatus.QUEUED,
                    Notification.next_attempt_at <= self.now(),
                )
                .order_by(Notification.next_attempt_at, Notification.id)
                .limit(limit)
            )
        ).all()
        for notification_id in ids:
            await self.deliver(await self._reload(notification_id))
        return len(ids)

    # --- queries -------------------------------------------------------------------------

    async def is_linked(
        self, user_id: uuid.UUID, channel: NotificationChannel = NotificationChannel.TELEGRAM
    ) -> bool:
        adapter = self.adapters.get(channel)
        return adapter is not None and await adapter.is_linked(user_id)

    def _log(self, row: Notification, error_class: str | None = None) -> None:
        logger.info(
            "notification_status",
            notification_id=str(row.id),
            notification_type=row.notification_type.value,
            status=row.status.value,
            error_class=error_class,
        )


async def list_notifications(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    status: NotificationStatus | None = None,
    notification_type: NotificationType | None = None,
    channel: NotificationChannel | None = None,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[Notification], int]:
    """The user's notifications, newest first (created_at desc, then id desc)."""
    conditions = [Notification.user_id == user_id]
    if status is not None:
        conditions.append(Notification.status == status)
    if notification_type is not None:
        conditions.append(Notification.notification_type == notification_type)
    if channel is not None:
        conditions.append(Notification.channel == channel)
    total = await session.scalar(select(func.count()).select_from(Notification).where(*conditions))
    items = (
        await session.scalars(
            select(Notification)
            .where(*conditions)
            .order_by(Notification.created_at.desc(), Notification.id.desc())
            .limit(limit)
            .offset(offset)
        )
    ).all()
    return list(items), int(total or 0)


async def get_notification(
    session: AsyncSession, user_id: uuid.UUID, notification_id: uuid.UUID
) -> Notification | None:
    return await session.scalar(
        select(Notification).where(
            Notification.id == notification_id, Notification.user_id == user_id
        )
    )

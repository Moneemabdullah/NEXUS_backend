"""Telegram webhook ingestion: authentication, body limits, the update ledger (deduplication)
and ledger-based rate limiting, then one call into the update handler.

Serverless constraints (Vercel Python Functions): everything happens inside the request.
There are no background workers, threads or in-memory queues, and no state survives between
requests except the ``telegram_updates`` table, which is both the idempotency ledger and the
rate-limit counter.

Privacy: ledger rows never store message text, and log events carry only ``update_id``,
``update_type``, ``outcome`` and ``status``. Never the body, text, usernames or the secret.
"""

from __future__ import annotations

import hmac
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import structlog
from pydantic import ValidationError
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from starlette.requests import ClientDisconnect

from app.core.errors import AppError, UnauthorizedError
from app.models.enums import TelegramUpdateStatus
from app.models.telegram import TelegramAccount, TelegramUpdate
from app.telegram import handler as handler_module
from app.telegram.schemas import TgUpdate

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.ext.asyncio import AsyncSession
    from starlette.requests import Request

    from app.agent.policy import PermissionPolicy
    from app.agent.tools.registry import ToolRegistry
    from app.ai.provider import LLMProvider
    from app.core.config import Settings
    from app.telegram.api import BotApi

SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"  # noqa: S105  (header name)
MAX_BODY_BYTES = 256 * 1024
# A PROCESSING row untouched for this long is assumed abandoned (the function that claimed it
# died or timed out) and may be reclaimed by a redelivery of the same update.
# Must exceed the function's maximum duration (vercel.json maxDuration = 300), so a row is
# never reclaimed while the request that owns it may still be running.
STALE_PROCESSING_SECONDS = 330
RATE_WINDOW = timedelta(seconds=60)
UNLINKED_RATE_WINDOW = timedelta(hours=1)
OUTCOME_MAX_LENGTH = 64

OUTCOME_UNSUPPORTED = "ignored:unsupported"
OUTCOME_RATE_LIMITED = "ignored:rate_limited"
OUTCOME_RATE_LIMITED_UNLINKED = "ignored:rate_limited_unlinked"
OUTCOME_FAILED = "failed"
OUTCOME_ABANDONED = "failed:abandoned"

APOLOGY_TEXT = "Sorry, something went wrong while handling that. Please try again later."
ABANDONED_TEXT = (
    "Sorry, I was interrupted before I could finish your last message, so I didn't act on it. "
    "Please send it again."
)

# Update types acknowledged without calling the handler.
_UNSUPPORTED_TYPES = frozenset({"unsupported", "edited_message"})
_BIGINT_MIN, _BIGINT_MAX = -(2**63), 2**63 - 1


# --- errors (all rendered through the standard error envelope) --------------------------------


class WebhookNotConfiguredError(AppError):
    status_code = 503
    code = "webhook_not_configured"


class PayloadTooLargeError(AppError):
    status_code = 413
    code = "payload_too_large"


class InvalidUpdateError(AppError):
    status_code = 400
    code = "bad_request"


class UpdateInFlightError(AppError):
    """Another request is processing this update right now.

    Answered with a non-2xx on purpose: Telegram keeps redelivering until the owner finishes
    (then the redelivery gets 200 duplicate) or dies (then the row goes stale and is
    reclaimed). Acknowledging with 200 here could lose the update if the owner is killed.
    """

    status_code = 503
    code = "update_in_progress"


class LedgerUnavailableError(AppError):
    """The update could not be recorded. Telegram retries on any non-2xx response."""

    status_code = 503
    code = "service_unavailable"


def _log() -> structlog.stdlib.BoundLogger:
    # Resolved per call so the current structlog configuration always applies.
    return structlog.get_logger(__name__)  # type: ignore[no-any-return]


def _log_event(event: str, *, update_id: int, update_type: str, status: str, outcome: str) -> None:
    _log().info(event, update_id=update_id, update_type=update_type, status=status, outcome=outcome)


# --- request checks -----------------------------------------------------------------------------


def verify_secret(settings: Settings, provided: str | None) -> None:
    """Constant-time check of the webhook secret header. Runs before the body is read.

    Raises 503 ``webhook_not_configured`` while TELEGRAM_WEBHOOK_SECRET is unset (every request
    is rejected), and 401 with a generic message when the header is missing or wrong.
    """
    secret = settings.telegram_webhook_secret
    if secret is None or not settings.telegram_webhook_secret_ok:
        # Unset or too weak (see Settings.telegram_webhook_secret_ok): reject everything.
        raise WebhookNotConfiguredError("Telegram webhook is not configured")
    expected = secret.get_secret_value().encode("utf-8")
    given = (provided or "").encode("utf-8", errors="replace")
    # compare_digest is evaluated even for an empty header so timing does not reveal which.
    if not hmac.compare_digest(given, expected) or not provided:
        raise UnauthorizedError("Unauthorized")


async def read_body(request: Request, *, limit: int = MAX_BODY_BYTES) -> bytes:
    """Read the request body, refusing anything over ``limit`` bytes without buffering it."""
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > limit:
                raise PayloadTooLargeError("Request body too large")
        except ValueError:
            raise InvalidUpdateError("Invalid update payload") from None
    chunks: list[bytes] = []
    size = 0
    try:
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise PayloadTooLargeError("Request body too large")
            chunks.append(chunk)
    except ClientDisconnect:
        raise InvalidUpdateError("Invalid update payload") from None
    return b"".join(chunks)


def parse_update(body: bytes) -> TgUpdate:
    """Validate the JSON body as a ``TgUpdate``. Errors are generic and never echo input."""
    try:
        update_obj = TgUpdate.model_validate_json(body)
    except (ValidationError, ValueError):
        raise InvalidUpdateError("Invalid update payload") from None
    sender = update_obj.sender
    ids = [update_obj.update_id, sender.id if sender is not None else 0]
    if any(not _BIGINT_MIN <= value <= _BIGINT_MAX for value in ids):
        raise InvalidUpdateError("Invalid update payload")
    return update_obj


# --- ingestion ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class WebhookResult:
    """What happened to one delivery. ``duplicate`` deliveries were not processed again."""

    status: TelegramUpdateStatus
    outcome: str | None
    duplicate: bool = False


def _aware(value: datetime) -> datetime:
    # SQLite returns naive datetimes for timestamptz columns; they are stored as UTC.
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _sender_chat_id(update_obj: TgUpdate) -> int | None:
    if update_obj.message is not None:
        return update_obj.message.chat.id
    if update_obj.callback_query is not None and update_obj.callback_query.message is not None:
        return update_obj.callback_query.message.chat.id
    return None


async def _safe_rollback(session: AsyncSession) -> None:
    try:
        await session.rollback()
    except Exception:  # the connection may already be gone
        _log().warning("telegram_webhook_rollback_failed")


async def _claim(
    session: AsyncSession, update_obj: TgUpdate, now: datetime
) -> tuple[TelegramUpdate | None, WebhookResult | None]:
    """Record the update as PROCESSING, or decide it is a duplicate.

    Returns ``(row, None)`` when this request owns processing, ``(None, result)`` for a
    duplicate. Raises ``LedgerUnavailableError`` when the ledger cannot be written.
    """
    sender = update_obj.sender
    row = TelegramUpdate(
        telegram_update_id=update_obj.update_id,
        update_type=update_obj.update_type,
        telegram_user_id=sender.id if sender is not None else None,
        processing_status=TelegramUpdateStatus.PROCESSING,
        attempts=1,
    )
    try:
        session.add(row)
        await session.commit()
        return row, None
    except IntegrityError:
        await _safe_rollback(session)
    except (SQLAlchemyError, OSError) as exc:
        await _safe_rollback(session)
        _log().error(
            "telegram_ledger_unavailable",
            update_id=update_obj.update_id,
            update_type=update_obj.update_type,
            error_type=type(exc).__name__,
        )
        raise LedgerUnavailableError("Temporarily unavailable") from None

    try:
        return await _claim_existing(session, update_obj, now)
    except LedgerUnavailableError:
        raise
    except (SQLAlchemyError, OSError) as exc:
        await _safe_rollback(session)
        _log().error(
            "telegram_ledger_unavailable",
            update_id=update_obj.update_id,
            update_type=update_obj.update_type,
            error_type=type(exc).__name__,
        )
        raise LedgerUnavailableError("Temporarily unavailable") from None


async def _claim_existing(
    session: AsyncSession, update_obj: TgUpdate, now: datetime
) -> tuple[TelegramUpdate | None, WebhookResult | None]:
    existing = await session.scalar(
        select(TelegramUpdate).where(TelegramUpdate.telegram_update_id == update_obj.update_id)
    )
    if existing is None:
        # The conflicting row vanished between the insert and the read; let Telegram retry.
        raise LedgerUnavailableError("Temporarily unavailable")
    status = existing.processing_status
    if status != TelegramUpdateStatus.PROCESSING:
        return None, WebhookResult(status, existing.outcome, duplicate=True)

    stale_before = now - timedelta(seconds=STALE_PROCESSING_SECONDS)
    if _aware(existing.updated_at) > stale_before:
        raise UpdateInFlightError("This update is still being processed.")

    # Stale PROCESSING: reclaim it. The WHERE clause is an optimistic lock on ``attempts``
    # (and staleness), so when several redeliveries race only one UPDATE matches.
    old_attempts = existing.attempts
    result = await session.execute(
        update(TelegramUpdate)
        .where(
            TelegramUpdate.id == existing.id,
            TelegramUpdate.processing_status == TelegramUpdateStatus.PROCESSING,
            TelegramUpdate.attempts == old_attempts,
            TelegramUpdate.updated_at <= stale_before,
        )
        .values(attempts=old_attempts + 1, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    if getattr(result, "rowcount", 0) != 1:  # another redelivery reclaimed it first
        raise UpdateInFlightError("This update is still being processed.")
    await session.refresh(existing)
    return existing, None


async def _rate_limit_outcome(
    session: AsyncSession, settings: Settings, telegram_user_id: int, now: datetime
) -> str | None:
    """Return an ``ignored:*`` outcome when the sender is over a limit, else None.

    Counts come from the ledger (the current update included), never from memory.
    """
    recent = await session.scalar(
        select(func.count())
        .select_from(TelegramUpdate)
        .where(
            TelegramUpdate.telegram_user_id == telegram_user_id,
            TelegramUpdate.created_at >= now - RATE_WINDOW,
        )
    )
    if (recent or 0) > settings.telegram_max_updates_per_minute:
        return OUTCOME_RATE_LIMITED

    linked = await session.scalar(
        select(TelegramAccount.id).where(
            TelegramAccount.telegram_user_id == telegram_user_id,
            TelegramAccount.is_active.is_(True),
        )
    )
    if linked is None:
        hourly = await session.scalar(
            select(func.count())
            .select_from(TelegramUpdate)
            .where(
                TelegramUpdate.telegram_user_id == telegram_user_id,
                TelegramUpdate.created_at >= now - UNLINKED_RATE_WINDOW,
            )
        )
        if (hourly or 0) > settings.telegram_max_unlinked_updates_per_hour:
            return OUTCOME_RATE_LIMITED_UNLINKED
    return None


async def _finish(
    session: AsyncSession,
    row_id: object,
    status: TelegramUpdateStatus,
    outcome: str,
    now: datetime,
    *,
    error_summary: str | None = None,
) -> bool:
    """Write the final status. Returns False (after logging) when the write fails."""
    try:
        await session.execute(
            update(TelegramUpdate)
            .where(TelegramUpdate.id == row_id)
            .values(
                processing_status=status,
                outcome=outcome[:OUTCOME_MAX_LENGTH],
                processed_at=now,
                error_summary=error_summary,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        await session.commit()
    except (SQLAlchemyError, OSError) as exc:
        await _safe_rollback(session)
        _log().error("telegram_update_finalize_failed", error_type=type(exc).__name__)
        return False
    return True


def _is_plain_message(update_obj: TgUpdate) -> bool:
    """A non-command message, i.e. one that runs an agent turn. Documents and photos count
    too (they have no ``text``; a caption is never a command): their intake downloads,
    extracts and stores an import, then runs a turn, so a reclaimed one is abandoned."""
    message = update_obj.message
    return message is not None and not (message.text or "").lstrip().startswith("/")


async def _release_claim(session: AsyncSession, row_id: uuid.UUID) -> None:
    try:
        await session.execute(delete(TelegramUpdate).where(TelegramUpdate.id == row_id))
        await session.commit()
    except (SQLAlchemyError, OSError):
        await _safe_rollback(session)


async def _send_apology(bot: BotApi, chat_id: int | None, *, text: str = APOLOGY_TEXT) -> None:
    if chat_id is None:
        return
    try:
        await bot.send_message(chat_id, text, parse_mode=None)
    except Exception as exc:  # best effort; the failure is already recorded
        _log().warning("telegram_apology_failed", error_type=type(exc).__name__)


async def process_webhook_update(
    update_obj: TgUpdate,
    *,
    session: AsyncSession,
    settings: Settings,
    bot: BotApi,
    provider: LLMProvider,
    registry: ToolRegistry,
    policy: PermissionPolicy,
    now: Callable[[], datetime] | None = None,
) -> WebhookResult:
    """Record, deduplicate, rate-limit and handle one authenticated, validated update.

    Order: the ledger row is committed as PROCESSING *before* any processing, so an update is
    never acknowledged without being recorded (a ledger failure raises
    ``LedgerUnavailableError`` -> 503 and Telegram retries).

    Failure policy: when the handler raises unexpectedly the row is marked FAILED (error
    summary = exception class name only), a short generic apology is attempted, and the
    delivery is still acknowledged with 200. The failure is recorded, and making Telegram
    redeliver a poison update forever would block the chat's update queue and repeat side
    effects; FAILED rows are visible for diagnosis instead.

    LLM turns run synchronously inside this request, bounded by AGENT_TURN_TIMEOUT_SECONDS,
    because a serverless function cannot keep working after it responds.
    """
    clock = now or (lambda: datetime.now(UTC))
    update_id, update_type = update_obj.update_id, update_obj.update_type

    row, duplicate = await _claim(session, update_obj, clock())
    if duplicate is not None:
        _log_event(
            "telegram_update_duplicate",
            update_id=update_id,
            update_type=update_type,
            status=duplicate.status.value,
            outcome=duplicate.outcome or "",
        )
        return duplicate
    assert row is not None
    row_id = row.id

    ignored: str | None = None
    if update_type in _UNSUPPORTED_TYPES:
        ignored = OUTCOME_UNSUPPORTED
    elif row.telegram_user_id is not None:
        try:
            ignored = await _rate_limit_outcome(session, settings, row.telegram_user_id, clock())
        except (SQLAlchemyError, OSError) as exc:
            # Release the claim so Telegram's retry is processed normally instead of waiting
            # out the stale window. If the DB is down this fails too; the retry then gets
            # 503 (in flight) until the row goes stale and is reclaimed.
            await _safe_rollback(session)
            await _release_claim(session, row_id)
            _log().error(
                "telegram_ledger_unavailable",
                update_id=update_id,
                update_type=update_type,
                error_type=type(exc).__name__,
            )
            raise LedgerUnavailableError("Temporarily unavailable") from None
    if ignored is not None:
        # Never reply to ignored updates: replying to floods would amplify them.
        await _finish(session, row_id, TelegramUpdateStatus.IGNORED, ignored, clock())
        _log_event(
            "telegram_update_ignored",
            update_id=update_id,
            update_type=update_type,
            status=TelegramUpdateStatus.IGNORED.value,
            outcome=ignored,
        )
        return WebhookResult(TelegramUpdateStatus.IGNORED, ignored)

    if row.attempts > 1 and _is_plain_message(update_obj):
        # Reclaimed after the previous attempt died mid-processing. Its agent turn may have
        # committed side effects (tasks created...) before the crash, and the transcript can't
        # tell, so don't run the turn again: say so and let the person resend.
        await _finish(session, row_id, TelegramUpdateStatus.FAILED, OUTCOME_ABANDONED, clock())
        await _send_apology(bot, _sender_chat_id(update_obj), text=ABANDONED_TEXT)
        _log_event(
            "telegram_update_abandoned",
            update_id=update_id,
            update_type=update_type,
            status=TelegramUpdateStatus.FAILED.value,
            outcome=OUTCOME_ABANDONED,
        )
        return WebhookResult(TelegramUpdateStatus.FAILED, OUTCOME_ABANDONED)

    deps = handler_module.TelegramDeps(
        session=session,
        settings=settings,
        bot=bot,
        provider=provider,
        registry=registry,
        policy=policy,
    )
    try:
        label = await handler_module.handle_update(update_obj, deps)
    except Exception as exc:  # recorded as FAILED; see the docstring
        await _safe_rollback(session)
        await _finish(
            session,
            row_id,
            TelegramUpdateStatus.FAILED,
            OUTCOME_FAILED,
            clock(),
            error_summary=type(exc).__name__,
        )
        _log_event(
            "telegram_update_failed",
            update_id=update_id,
            update_type=update_type,
            status=TelegramUpdateStatus.FAILED.value,
            outcome=OUTCOME_FAILED,
        )
        await _send_apology(bot, _sender_chat_id(update_obj))
        return WebhookResult(TelegramUpdateStatus.FAILED, OUTCOME_FAILED)

    outcome = str(label)[:OUTCOME_MAX_LENGTH]
    await _finish(session, row_id, TelegramUpdateStatus.PROCESSED, outcome, clock())
    _log_event(
        "telegram_update_processed",
        update_id=update_id,
        update_type=update_type,
        status=TelegramUpdateStatus.PROCESSED.value,
        outcome=outcome,
    )
    return WebhookResult(TelegramUpdateStatus.PROCESSED, outcome)

"""Telegram integration admin endpoints: status, account linking and webhook management.

Every route requires the authenticated owner. Responses never contain the bot token or the
webhook secret; a link code appears only in the response that issued it.
"""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Annotated
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Body, Depends, Query, Response, status

from app.core.auth import CurrentUser
from app.core.config import Settings, get_app_settings
from app.core.errors import AppError
from app.core.logging import get_logger
from app.database.session import DbSession
from app.schemas.telegram import (
    TelegramAccountRead,
    TelegramBotRead,
    TelegramLinkCodeRead,
    TelegramStatusRead,
    TelegramUnlinkRead,
    TelegramWebhookDeleteRead,
    TelegramWebhookRegisterRead,
    TelegramWebhookRegisterRequest,
    TelegramWebhookStatusRead,
)
from app.telegram.api import BotApi
from app.telegram.dependencies import TelegramBot
from app.telegram.errors import (
    TelegramApiAppError,
    TelegramError,
    TelegramNotConfiguredAppError,
    TelegramNotConfiguredError,
)
from app.telegram.linking import TelegramLinkService
from app.telegram.menu import BOT_COMMANDS
from app.utils.redaction import REDACTED, redact_text

logger = get_logger(__name__)

router = APIRouter(prefix="/integrations/telegram", tags=["integrations"])

AppSettings = Annotated[Settings, Depends(get_app_settings)]

ALLOWED_UPDATES = ["message", "callback_query"]
_BOT_TOKEN_SHAPE = re.compile(r"\b\d{5,}:[A-Za-z0-9_-]{30,}\b")
_BOT_UNAVAILABLE = "The Telegram bot could not be reached."


class InvalidWebhookUrlError(AppError):
    status_code = 400
    code = "invalid_webhook_url"


def _service(session: DbSession, settings: AppSettings) -> TelegramLinkService:
    return TelegramLinkService(session, settings)


LinkService = Annotated[TelegramLinkService, Depends(_service)]


@contextmanager
def _bot_errors() -> Iterator[None]:
    """Map Bot API failures to safe client-facing errors (Telegram's text is not echoed)."""
    try:
        yield
    except TelegramNotConfiguredError:
        raise TelegramNotConfiguredAppError(
            "Telegram is not configured: TELEGRAM_BOT_TOKEN is missing.",
            details={"missing": ["TELEGRAM_BOT_TOKEN"]},
        ) from None
    except TelegramError as exc:
        logger.warning(
            "telegram_api_error",
            error_type=type(exc).__name__,
            error_code=exc.error_code,
        )
        raise TelegramApiAppError(
            "The Telegram Bot API request failed.",
            details={"error_code": exc.error_code, "retryable": exc.transient},
        ) from None


async def _bot_username(bot: BotApi, settings: Settings) -> tuple[str | None, str | None]:
    """(bot username, safe error). Does not call Telegram while no token is configured."""
    if settings.telegram_bot_token is None:
        return None, None
    try:
        info = await bot.get_me()
    except TelegramError as exc:
        logger.warning("telegram_get_me_failed", error_type=type(exc).__name__)
        return None, _BOT_UNAVAILABLE
    return info.username, None


def _redact(text: str | None, settings: Settings) -> str | None:
    if text is None:
        return None
    for secret in (settings.telegram_bot_token, settings.telegram_webhook_secret):
        if secret is not None and secret.get_secret_value():
            text = text.replace(secret.get_secret_value(), REDACTED)
    return redact_text(_BOT_TOKEN_SHAPE.sub(REDACTED, text), max_length=300)


def _webhook_url_problem(url: str) -> str | None:
    if not url or any(ch.isspace() for ch in url):
        return "it is not a valid URL"
    try:
        parts = urlsplit(url)
        _ = parts.port  # raises ValueError for a malformed port
    except ValueError:
        return "it is not a valid URL"
    if parts.scheme != "https":
        return "it must use https"
    if not parts.hostname:
        return "it must be absolute"
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return "it must not contain credentials"
    if parts.query or "?" in url:
        return "it must not contain a query string"
    if parts.fragment or "#" in url:
        return "it must not contain a fragment"
    return None


def _validated_webhook_url(raw: str) -> str:
    url = raw.strip()
    problem = _webhook_url_problem(url)
    if problem is not None:
        raise InvalidWebhookUrlError(f"TELEGRAM_WEBHOOK_URL is invalid: {problem}.")
    return url


@router.get(
    "/status",
    response_model=TelegramStatusRead,
    summary="Telegram configuration, link and bot status",
)
async def get_status(
    user: CurrentUser, service: LinkService, settings: AppSettings, bot: TelegramBot
) -> TelegramStatusRead:
    account = await service.account_for_user(user.id)
    active = account is not None and account.is_active
    bot_read: TelegramBotRead | None = None
    bot_error: str | None = None
    if settings.telegram_bot_token is not None:
        username, bot_error = await _bot_username(bot, settings)
        if bot_error is None:
            bot_read = TelegramBotRead(username=username)
    return TelegramStatusRead(
        bot_configured=settings.telegram_bot_token is not None,
        webhook_secret_configured=settings.telegram_webhook_secret is not None,
        webhook_url_configured=settings.telegram_webhook_url is not None,
        linked=active,
        account=TelegramAccountRead.model_validate(account) if active else None,
        bot=bot_read,
        bot_error=bot_error,
    )


@router.post(
    "/link-code",
    response_model=TelegramLinkCodeRead,
    status_code=status.HTTP_201_CREATED,
    summary="Issue a single-use code that links a Telegram account (shown once)",
)
async def create_link_code(
    user: CurrentUser,
    service: LinkService,
    settings: AppSettings,
    bot: TelegramBot,
    response: Response,
) -> TelegramLinkCodeRead:
    issued = await service.issue_code(user.id)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    username, _ = await _bot_username(bot, settings)
    deep_link = f"https://t.me/{quote(username)}?start={issued.code}" if username else None
    return TelegramLinkCodeRead(
        code=issued.code,
        expires_at=issued.expires_at,
        command=f"/start {issued.code}",
        deep_link=deep_link,
    )


@router.post("/unlink", response_model=TelegramUnlinkRead, summary="Unlink the Telegram account")
async def unlink(user: CurrentUser, service: LinkService) -> TelegramUnlinkRead:
    return TelegramUnlinkRead(unlinked=await service.unlink(user.id))


@router.post(
    "/webhook/register",
    response_model=TelegramWebhookRegisterRead,
    summary="Register the configured webhook URL and secret with Telegram",
)
async def register_webhook(
    user: CurrentUser,
    settings: AppSettings,
    bot: TelegramBot,
    body: Annotated[TelegramWebhookRegisterRequest | None, Body()] = None,
) -> TelegramWebhookRegisterRead:
    missing = [
        name
        for name, value in (
            ("TELEGRAM_BOT_TOKEN", settings.telegram_bot_token),
            ("TELEGRAM_WEBHOOK_SECRET", settings.telegram_webhook_secret),
            ("TELEGRAM_WEBHOOK_URL", settings.telegram_webhook_url),
        )
        if value is None
    ]
    if missing or settings.telegram_webhook_secret is None or settings.telegram_webhook_url is None:
        raise TelegramNotConfiguredAppError(
            f"Telegram is not configured: missing {', '.join(missing)}.",
            details={"missing": missing},
        )
    if not settings.telegram_webhook_secret_ok:
        raise TelegramNotConfiguredAppError(
            "TELEGRAM_WEBHOOK_SECRET must be 32-256 characters of A-Z, a-z, 0-9, _ or -.",
            details={"invalid": ["TELEGRAM_WEBHOOK_SECRET"]},
        )
    # Always the configured URL, never one derived from this request's Host header.
    url = _validated_webhook_url(settings.telegram_webhook_url)
    drop = body.drop_pending_updates if body is not None else False
    with _bot_errors():
        await bot.set_webhook(
            url,
            secret_token=settings.telegram_webhook_secret.get_secret_value(),
            allowed_updates=list(ALLOWED_UPDATES),
            drop_pending_updates=drop,
        )
    logger.info("telegram_webhook_registered", user_id=str(user.id))
    # Best-effort: the webhook is already registered; a missing command menu must not fail it.
    commands_registered = False
    try:
        await bot.set_my_commands(list(BOT_COMMANDS))
        commands_registered = True
    except TelegramError as exc:
        logger.warning("telegram_set_commands_failed", error_type=type(exc).__name__)
    return TelegramWebhookRegisterRead(
        registered=True, url=url, commands_registered=commands_registered
    )


@router.delete(
    "/webhook", response_model=TelegramWebhookDeleteRead, summary="Remove the Telegram webhook"
)
async def delete_webhook(
    user: CurrentUser,
    bot: TelegramBot,
    drop_pending_updates: Annotated[bool, Query()] = False,
) -> TelegramWebhookDeleteRead:
    with _bot_errors():
        await bot.delete_webhook(drop_pending_updates=drop_pending_updates)
    logger.info("telegram_webhook_deleted", user_id=str(user.id))
    return TelegramWebhookDeleteRead(deleted=True)


@router.get(
    "/webhook/status",
    response_model=TelegramWebhookStatusRead,
    summary="Compare the configured webhook with what Telegram has registered",
)
async def webhook_status(
    user: CurrentUser, settings: AppSettings, bot: TelegramBot
) -> TelegramWebhookStatusRead:
    with _bot_errors():
        info = await bot.get_webhook_info()
    configured = settings.telegram_webhook_url.strip() if settings.telegram_webhook_url else None
    registered = info.url or None
    last_error_at = (
        datetime.fromtimestamp(info.last_error_date, UTC) if info.last_error_date else None
    )
    return TelegramWebhookStatusRead(
        configured_url=configured,
        registered_url=registered,
        matches=configured is not None and configured == registered,
        pending_update_count=info.pending_update_count,
        last_error_at=last_error_at,
        last_error_message=_redact(info.last_error_message, settings),
    )

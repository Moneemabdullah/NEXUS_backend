"""Telegram Bot API errors. Messages never contain the bot token or request bodies."""

from app.core.errors import AppError


class TelegramError(Exception):
    """A failed Bot API call. ``description`` is Telegram's short error text, sanitized."""

    #: Whether retrying the same call later may succeed.
    transient: bool = False

    def __init__(
        self,
        description: str,
        *,
        error_code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(description)
        self.description = description
        self.error_code = error_code
        self.retry_after = retry_after


class TelegramNotConfiguredError(TelegramError):
    """TELEGRAM_BOT_TOKEN is not set."""


class TelegramAuthError(TelegramError):
    """401: the bot token was rejected."""


class TelegramForbiddenError(TelegramError):
    """403: the bot was blocked by the user, kicked, or cannot message this chat."""


class TelegramBadRequestError(TelegramError):
    """400: invalid request (bad chat id, message too long, invalid markup, not modified...)."""


class TelegramNotFoundError(TelegramError):
    """404: usually an invalid token path; treated like an auth problem."""


class TelegramRateLimitError(TelegramError):
    """429: too many requests; ``retry_after`` seconds from Telegram's parameters."""

    transient = True


class TelegramServerError(TelegramError):
    """5xx from Telegram."""

    transient = True


class TelegramNetworkError(TelegramError):
    """Connection failure before a response; the request was not delivered."""

    transient = True


class TelegramTimeoutError(TelegramError):
    """No response in time. The request MAY have been processed (delivery unknown)."""

    transient = True


class TelegramNotConfiguredAppError(AppError):
    status_code = 503
    code = "telegram_not_configured"


class TelegramApiAppError(AppError):
    status_code = 502
    code = "telegram_api_error"

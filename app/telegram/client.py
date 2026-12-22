"""HTTPX implementation of ``BotApi`` over the official HTTPS Bot API.

Constructing a client never fails and does no I/O; the ``httpx.AsyncClient`` is created on
the first call. Calls raise ``TelegramNotConfiguredError`` while no token is set, without
touching the network.

Security: the bot token is part of every request URL, so this module never logs URLs,
requests, response bodies or ``str()`` of HTTPX exceptions. Logs carry only the Bot API
method name, HTTP status, Telegram ``error_code`` and the exception class. Error messages
contain at most Telegram's short ``description``, redacted and stripped of the token. Message
text sent to users is never logged.

The client never retries: callers (the notification service) decide whether and when to
retry, using ``TelegramError.transient`` and ``retry_after``.
"""

import logging
import re
from typing import Any

import httpx

from app.core.config import Settings
from app.core.logging import get_logger
from app.telegram.api import (
    BotInfo,
    InlineKeyboard,
    ReplyMarkup,
    SentMessage,
    TelegramFile,
    TelegramFileTooLargeError,
    WebhookInfo,
)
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
from app.utils.redaction import REDACTED, redact_text

logger = get_logger(__name__)

_BOT_TOKEN_PATTERN = re.compile(r"\b\d{5,}:[A-Za-z0-9_-]{20,}")
_URL_TOKEN_PATTERN = re.compile(r"/bot[^/\s\"']+")
# getFile paths look like "documents/file_12.pdf" or "photos/file_3.jpg".
_FILE_PATH_PATTERN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,255}")
# File downloads (up to 20 MB) get at least this long, whatever the API call timeout is.
DOWNLOAD_TIMEOUT_SECONDS = 30.0


class _RedactBotTokenFilter(logging.Filter):
    """Scrubs ``/bot<token>`` from HTTPX's own stdlib log records.

    HTTPX logs every request URL at INFO ("HTTP Request: POST https://.../bot<token>/...");
    if stdlib logging is ever configured at INFO the token would otherwise be written out.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - malformed record; drop it rather than leak
            return False
        if "/bot" in message:
            record.msg = _URL_TOKEN_PATTERN.sub(f"/bot{REDACTED}", message)
            record.args = None
        return True


def _install_log_filter() -> None:
    for name in ("httpx", "httpcore"):
        target = logging.getLogger(name)
        if not any(isinstance(f, _RedactBotTokenFilter) for f in target.filters):
            target.addFilter(_RedactBotTokenFilter())


_install_log_filter()
_NOT_MODIFIED = "message is not modified"
_MAX_DESCRIPTION = 200


class TelegramClient:
    """``BotApi`` over HTTPS.

    Text longer than Telegram's 4096-character limit is not split or truncated here: callers
    must keep messages within the limit (Telegram answers 400, raised as
    ``TelegramBadRequestError``).

    If ``http`` is injected it is used as-is and is NOT closed by ``aclose()``; otherwise the
    client owns a lazily created ``httpx.AsyncClient`` and closes it in ``aclose()``.
    """

    def __init__(self, settings: Settings, *, http: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._http = http
        self._owns_http = http is None

    # --- public API -------------------------------------------------------------------------

    async def get_me(self) -> BotInfo:
        result = await self._call("getMe", {})
        if not isinstance(result, dict):
            raise _unexpected("getMe")
        bot_id = _as_int(result.get("id"))
        first_name = result.get("first_name")
        username = result.get("username")
        if bot_id is None or not isinstance(first_name, str):
            raise _unexpected("getMe")
        return BotInfo(
            id=bot_id,
            username=username if isinstance(username, str) else None,
            first_name=first_name,
        )

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode: str | None = "HTML",
        reply_markup: ReplyMarkup | None = None,
    ) -> SentMessage:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "link_preview_options": {"is_disabled": True},
        }
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        result = await self._call("sendMessage", payload)
        if not isinstance(result, dict):
            raise _unexpected("sendMessage")
        message_id = _as_int(result.get("message_id"))
        chat = result.get("chat")
        result_chat_id = _as_int(chat.get("id")) if isinstance(chat, dict) else None
        if message_id is None or result_chat_id is None:
            raise _unexpected("sendMessage")
        return SentMessage(chat_id=result_chat_id, message_id=message_id)

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        parse_mode: str | None = "HTML",
        reply_markup: InlineKeyboard | None = None,
    ) -> None:
        """Edit a message. Telegram's "message is not modified" (400) counts as success."""
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "link_preview_options": {"is_disabled": True},
        }
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        await self._call("editMessageText", payload, tolerate_not_modified=True)

    async def send_chat_action(self, chat_id: int, action: str = "typing") -> None:
        await self._call("sendChatAction", {"chat_id": chat_id, "action": action})

    async def answer_callback_query(
        self, callback_query_id: str, *, text: str | None = None, show_alert: bool = False
    ) -> None:
        payload: dict[str, Any] = {
            "callback_query_id": callback_query_id,
            "show_alert": show_alert,
        }
        if text is not None:
            payload["text"] = text
        await self._call("answerCallbackQuery", payload)

    async def set_webhook(
        self,
        url: str,
        *,
        secret_token: str,
        allowed_updates: list[str],
        drop_pending_updates: bool = False,
    ) -> None:
        await self._call(
            "setWebhook",
            {
                "url": url,
                "secret_token": secret_token,
                "allowed_updates": allowed_updates,
                "drop_pending_updates": drop_pending_updates,
            },
            extra_secrets=(secret_token,),
        )

    async def delete_webhook(self, *, drop_pending_updates: bool = False) -> None:
        await self._call("deleteWebhook", {"drop_pending_updates": drop_pending_updates})

    async def get_webhook_info(self) -> WebhookInfo:
        result = await self._call("getWebhookInfo", {})
        if not isinstance(result, dict):
            raise _unexpected("getWebhookInfo")
        url = result.get("url")
        pending = _as_int(result.get("pending_update_count"))
        if not isinstance(url, str) or pending is None:
            raise _unexpected("getWebhookInfo")
        last_error_date = _as_int(result.get("last_error_date"))
        last_error_message = result.get("last_error_message")
        max_connections = _as_int(result.get("max_connections"))
        allowed = result.get("allowed_updates")
        return WebhookInfo(
            url=url,
            pending_update_count=pending,
            last_error_date=last_error_date,
            last_error_message=(
                self._sanitize(last_error_message) if isinstance(last_error_message, str) else None
            ),
            max_connections=max_connections,
            allowed_updates=(
                [item for item in allowed if isinstance(item, str)]
                if isinstance(allowed, list)
                else None
            ),
        )

    async def set_my_commands(self, commands: list[tuple[str, str]]) -> None:
        await self._call(
            "setMyCommands",
            {
                "commands": [
                    {"command": command, "description": description}
                    for command, description in commands
                ]
            },
        )

    async def get_file(self, file_id: str) -> TelegramFile:
        result = await self._call("getFile", {"file_id": file_id})
        if not isinstance(result, dict) or not isinstance(result.get("file_id"), str):
            raise _unexpected("getFile")
        unique = result.get("file_unique_id")
        path = result.get("file_path")
        return TelegramFile(
            file_id=result["file_id"],
            file_unique_id=unique if isinstance(unique, str) else None,
            file_size=_as_int(result.get("file_size")),
            file_path=path if isinstance(path, str) and path else None,
        )

    async def download_file(self, file_path: str, *, max_bytes: int) -> bytes:
        """Stream ``<base>/file/bot<token>/<file_path>``, at most ``max_bytes`` bytes.

        The URL embeds the bot token: it is never logged, returned or put in an exception.
        Only paths in getFile's form are accepted (no scheme, no "..", no query)."""
        if not _FILE_PATH_PATTERN.fullmatch(file_path) or ".." in file_path:
            raise TelegramBadRequestError("Invalid file path.")
        token = self._token()
        url = f"{self._settings.telegram_api_url}/file/bot{token}/{file_path}"
        http = self._get_http()
        total = max(self._settings.telegram_api_timeout_seconds, DOWNLOAD_TIMEOUT_SECONDS)
        timeout = httpx.Timeout(total, connect=min(total, 5.0))
        error: TelegramError | None = None
        chunks: list[bytes] = []
        status = 0
        try:
            async with http.stream("GET", url, timeout=timeout) as response:
                status = response.status_code
                if status == 200:
                    declared = _as_int_header(response.headers.get("content-length"))
                    if declared is not None and declared > max_bytes:
                        error = TelegramFileTooLargeError("The file is too large.")
                    else:
                        size = 0
                        async for chunk in response.aiter_bytes():
                            size += len(chunk)
                            if size > max_bytes:
                                error = TelegramFileTooLargeError("The file is too large.")
                                break
                            chunks.append(chunk)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            _log_exception("downloadFile", exc)
            error = TelegramNetworkError("Could not connect to Telegram.")
        except httpx.TimeoutException as exc:
            _log_exception("downloadFile", exc)
            error = TelegramTimeoutError("Telegram did not send the file in time.")
        except httpx.HTTPError as exc:
            _log_exception("downloadFile", exc)
            error = TelegramNetworkError("Could not download the file from Telegram.")
        # Raised outside the except blocks so the httpx exception (with the URL) is not chained.
        if error is not None:
            if isinstance(error, TelegramFileTooLargeError):
                logger.warning("telegram_api_error", method="downloadFile", error_type="too_large")
            raise error
        if status != 200:
            logger.warning("telegram_api_error", method="downloadFile", status=status)
            raise _map_error(status, "", None)
        return b"".join(chunks)

    async def aclose(self) -> None:
        if self._owns_http and self._http is not None:
            http, self._http = self._http, None
            await http.aclose()

    # --- internals --------------------------------------------------------------------------

    def _token(self) -> str:
        token = self._settings.telegram_bot_token
        value = token.get_secret_value() if token is not None else ""
        if not value:
            raise TelegramNotConfiguredError(
                "Telegram is not configured: TELEGRAM_BOT_TOKEN is not set."
            )
        return value

    def _get_http(self) -> httpx.AsyncClient:
        if self._http is None:
            total = self._settings.telegram_api_timeout_seconds
            self._http = httpx.AsyncClient(timeout=httpx.Timeout(total, connect=min(total, 5.0)))
            self._owns_http = True
        return self._http

    def _sanitize(self, text: str, extra_secrets: tuple[str, ...] = ()) -> str:
        token = self._settings.telegram_bot_token
        for secret in (token.get_secret_value() if token else "", *extra_secrets):
            if secret:
                text = text.replace(secret, REDACTED)
        text = _BOT_TOKEN_PATTERN.sub(REDACTED, text)
        return redact_text(text, max_length=_MAX_DESCRIPTION)

    async def _call(
        self,
        method: str,
        payload: dict[str, Any],
        *,
        tolerate_not_modified: bool = False,
        extra_secrets: tuple[str, ...] = (),
    ) -> Any:
        token = self._token()
        base = self._settings.telegram_api_url
        http = self._get_http()
        # Errors are raised *outside* the except blocks: the httpx exception (whose request
        # URL contains the token) must not survive as __context__ for error trackers to find.
        error: TelegramError | None = None
        try:
            response = await http.post(f"{base}/bot{token}/{method}", json=payload)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            _log_exception(method, exc)
            error = TelegramNetworkError("Could not connect to Telegram.")
        except httpx.TimeoutException as exc:
            _log_exception(method, exc)
            error = TelegramTimeoutError(
                "Telegram did not respond in time; the request may have been processed."
            )
        except httpx.HTTPError as exc:
            _log_exception(method, exc)
            error = TelegramNetworkError("Could not reach Telegram.")
        if error is not None:
            raise error

        status = response.status_code
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            logger.warning(
                "telegram_api_error", method=method, status=status, error_type="malformed_response"
            )
            if status >= 500:
                raise TelegramServerError(
                    "Telegram returned an invalid response.", error_code=status
                )
            raise TelegramError("Telegram returned an invalid response.", error_code=status)

        if data.get("ok") is True and status < 400:
            return data.get("result")

        raw_code = _as_int(data.get("error_code"))
        error_code = raw_code if raw_code is not None else status
        raw_description = data.get("description")
        description = (
            self._sanitize(raw_description, extra_secrets)
            if isinstance(raw_description, str) and raw_description
            else ""
        )

        if tolerate_not_modified and error_code == 400 and _NOT_MODIFIED in description.lower():
            return None

        logger.warning("telegram_api_error", method=method, status=status, error_code=error_code)
        raise _map_error(error_code, description, data.get("parameters"))


def _as_int(value: object) -> int | None:
    """``value`` if it is a real int (JSON numbers only, not bools), else None."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _as_int_header(value: str | None) -> int | None:
    if value is None or not value.isdigit():
        return None
    return int(value)


def _unexpected(method: str) -> TelegramError:
    logger.warning("telegram_api_error", method=method, error_type="unexpected_result")
    return TelegramError("Telegram returned an unexpected result.")


def _log_exception(method: str, exc: Exception) -> None:
    # Only the class name: str(exc) and exc.request would expose the token-bearing URL.
    logger.warning("telegram_api_error", method=method, error_type=type(exc).__name__)


def _retry_after(parameters: object) -> float | None:
    if not isinstance(parameters, dict):
        return None
    value = parameters.get("retry_after")
    if isinstance(value, int | float) and not isinstance(value, bool) and value >= 0:
        return float(value)
    return None


def _map_error(error_code: int, description: str, parameters: object) -> TelegramError:
    retry_after = _retry_after(parameters)
    if error_code == 401:
        cls: type[TelegramError] = TelegramAuthError
        fallback = "Telegram rejected the bot token."
    elif error_code == 403:
        cls, fallback = TelegramForbiddenError, "Telegram refused access to this chat."
    elif error_code == 404:
        cls, fallback = TelegramNotFoundError, "Telegram method or bot not found."
    elif error_code == 400:
        cls, fallback = TelegramBadRequestError, "Telegram rejected the request."
    elif error_code == 429:
        cls, fallback = TelegramRateLimitError, "Telegram rate limit reached."
    elif 500 <= error_code <= 599:
        cls, fallback = TelegramServerError, "Telegram server error."
    else:
        cls, fallback = TelegramError, "Telegram returned an error."
    return cls(description or fallback, error_code=error_code, retry_after=retry_after)

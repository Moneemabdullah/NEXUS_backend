"""The Bot API surface NEXUS depends on. ``TelegramClient`` implements it over HTTPX; tests
use a fake. Every method raises a ``TelegramError`` subclass on failure."""

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class SentMessage:
    chat_id: int
    message_id: int


@dataclass(frozen=True)
class BotInfo:
    id: int
    username: str | None
    first_name: str


@dataclass(frozen=True)
class WebhookInfo:
    """Safe subset of getWebhookInfo. ``url`` is the registered URL (not secret)."""

    url: str
    pending_update_count: int
    last_error_date: int | None
    last_error_message: str | None
    max_connections: int | None
    allowed_updates: list[str] | None


InlineKeyboard = dict[str, Any]  # {"inline_keyboard": [[{"text": ..., "callback_data": ...}]]}
# Any reply_markup sendMessage accepts: an inline keyboard, a reply keyboard
# ({"keyboard": [[{"text": ...}]], ...}), {"remove_keyboard": true} or {"force_reply": true}.
ReplyMarkup = dict[str, Any]


class BotApi(Protocol):
    async def get_me(self) -> BotInfo: ...

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode: str | None = "HTML",
        reply_markup: ReplyMarkup | None = None,
    ) -> SentMessage: ...

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        parse_mode: str | None = "HTML",
        reply_markup: InlineKeyboard | None = None,
    ) -> None: ...

    async def send_chat_action(self, chat_id: int, action: str = "typing") -> None: ...

    async def answer_callback_query(
        self, callback_query_id: str, *, text: str | None = None, show_alert: bool = False
    ) -> None: ...

    async def set_webhook(
        self,
        url: str,
        *,
        secret_token: str,
        allowed_updates: list[str],
        drop_pending_updates: bool = False,
    ) -> None: ...

    async def delete_webhook(self, *, drop_pending_updates: bool = False) -> None: ...

    async def get_webhook_info(self) -> WebhookInfo: ...

    async def set_my_commands(self, commands: list[tuple[str, str]]) -> None:
        """Set the bot's command menu. Each item is (command without "/", description)."""
        ...

    async def aclose(self) -> None: ...

"""Shared Telegram test doubles. Nothing here talks to Telegram.

``FakeBot`` implements ``app.telegram.api.BotApi``: it records every call and can be told to
raise errors (one-shot or persistent) per method.
"""

from dataclasses import dataclass, field
from typing import Any

from app.telegram.api import (
    BotInfo,
    InlineKeyboard,
    ReplyMarkup,
    SentMessage,
    TelegramFile,
    TelegramFileTooLargeError,
    WebhookInfo,
)
from app.telegram.errors import TelegramError
from app.telegram.schemas import TgUpdate

OWNER_TG_ID = 111_111_111
STRANGER_TG_ID = 999_999_999


@dataclass
class BotCall:
    method: str
    kwargs: dict[str, Any]


@dataclass
class FakeBot:
    calls: list[BotCall] = field(default_factory=list)
    # method name -> list of exceptions raised in order (one per call), then succeed
    errors: dict[str, list[TelegramError]] = field(default_factory=dict)
    webhook_url: str = ""
    next_message_id: int = 1000
    closed: bool = False
    # file_id -> (file_path, bytes, size reported by getFile) for get_file/download_file.
    files: dict[str, tuple[str, bytes, int | None]] = field(default_factory=dict)

    def add_file(
        self, file_id: str, data: bytes, *, path: str | None = None, size: int | None = -1
    ) -> None:
        """Serve ``data`` for ``file_id``. ``size`` -1 reports the real size; None hides it."""
        reported = len(data) if size == -1 else size
        self.files[file_id] = (path or f"documents/{file_id}.bin", data, reported)

    def _record(self, method: str, **kwargs: Any) -> None:
        self.calls.append(BotCall(method, kwargs))
        queue = self.errors.get(method)
        if queue:
            raise queue.pop(0)

    def fail(self, method: str, *errors: TelegramError) -> None:
        self.errors.setdefault(method, []).extend(errors)

    def sent(self, method: str = "send_message") -> list[dict[str, Any]]:
        return [c.kwargs for c in self.calls if c.method == method]

    @property
    def texts(self) -> list[str]:
        return [str(c["text"]) for c in self.sent()]

    async def get_me(self) -> BotInfo:
        self._record("get_me")
        return BotInfo(id=42, username="nexus_test_bot", first_name="NEXUS")

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode: str | None = "HTML",
        reply_markup: ReplyMarkup | None = None,
    ) -> SentMessage:
        self._record(
            "send_message",
            chat_id=chat_id,
            text=text,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
        )
        self.next_message_id += 1
        return SentMessage(chat_id=chat_id, message_id=self.next_message_id)

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        parse_mode: str | None = "HTML",
        reply_markup: InlineKeyboard | None = None,
    ) -> None:
        self._record(
            "edit_message_text",
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
        )

    async def send_chat_action(self, chat_id: int, action: str = "typing") -> None:
        self._record("send_chat_action", chat_id=chat_id, action=action)

    async def answer_callback_query(
        self, callback_query_id: str, *, text: str | None = None, show_alert: bool = False
    ) -> None:
        self._record(
            "answer_callback_query",
            callback_query_id=callback_query_id,
            text=text,
            show_alert=show_alert,
        )

    async def set_webhook(
        self,
        url: str,
        *,
        secret_token: str,
        allowed_updates: list[str],
        drop_pending_updates: bool = False,
    ) -> None:
        self._record(
            "set_webhook",
            url=url,
            secret_token=secret_token,
            allowed_updates=allowed_updates,
            drop_pending_updates=drop_pending_updates,
        )
        self.webhook_url = url

    async def delete_webhook(self, *, drop_pending_updates: bool = False) -> None:
        self._record("delete_webhook", drop_pending_updates=drop_pending_updates)
        self.webhook_url = ""

    async def get_webhook_info(self) -> WebhookInfo:
        self._record("get_webhook_info")
        return WebhookInfo(
            url=self.webhook_url,
            pending_update_count=0,
            last_error_date=None,
            last_error_message=None,
            max_connections=40,
            allowed_updates=["message", "callback_query"],
        )

    async def set_my_commands(self, commands: list[tuple[str, str]]) -> None:
        self._record("set_my_commands", commands=list(commands))

    async def get_file(self, file_id: str) -> TelegramFile:
        self._record("get_file", file_id=file_id)
        path, _, size = self.files.get(file_id, ("", b"", None))
        return TelegramFile(
            file_id=file_id, file_unique_id=f"u-{file_id}", file_size=size, file_path=path or None
        )

    async def download_file(self, file_path: str, *, max_bytes: int) -> bytes:
        self._record("download_file", file_path=file_path, max_bytes=max_bytes)
        for path, data, _ in self.files.values():
            if path == file_path:
                if len(data) > max_bytes:
                    raise TelegramFileTooLargeError("The file is too large.")
                return data
        raise TelegramError("not found", error_code=404)

    async def aclose(self) -> None:
        self.closed = True


def message_update(
    update_id: int,
    text: str,
    *,
    user_id: int = OWNER_TG_ID,
    chat_id: int | None = None,
    chat_type: str = "private",
    username: str | None = "owner",
) -> dict[str, Any]:
    """Raw webhook JSON for a text message."""
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id + 10,
            "date": 1_766_400_000,
            "chat": {"id": chat_id if chat_id is not None else user_id, "type": chat_type},
            "from": {
                "id": user_id,
                "is_bot": False,
                "first_name": "Owner",
                "username": username,
            },
            "text": text,
        },
    }


def media_update(
    update_id: int,
    *,
    document: dict[str, Any] | None = None,
    photo: list[dict[str, Any]] | None = None,
    caption: str | None = None,
    user_id: int = OWNER_TG_ID,
    chat_type: str = "private",
) -> dict[str, Any]:
    """Raw webhook JSON for a document or photo message (no text)."""
    raw = message_update(update_id, "", user_id=user_id, chat_type=chat_type)
    message = raw["message"]
    del message["text"]
    if document is not None:
        message["document"] = document
    if photo is not None:
        message["photo"] = photo
    if caption is not None:
        message["caption"] = caption
    return raw


def reply_update(
    update_id: int, text: str, *, reply_to_message_id: int, user_id: int = OWNER_TG_ID
) -> dict[str, Any]:
    """Raw webhook JSON for a text message replying to a bot message."""
    raw = message_update(update_id, text, user_id=user_id)
    raw["message"]["reply_to_message"] = {
        "message_id": reply_to_message_id,
        "date": 1_766_399_000,
        "chat": {"id": user_id, "type": "private"},
        "from": {"id": 42, "is_bot": True, "first_name": "NEXUS"},
        "text": "earlier NEXUS message",
    }
    return raw


def callback_update(
    update_id: int,
    data: str,
    *,
    user_id: int = OWNER_TG_ID,
    chat_id: int | None = None,
    message_id: int = 500,
    text: str | None = None,
    reply_markup: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Raw webhook JSON for an inline-button press."""
    chat = chat_id if chat_id is not None else user_id
    raw: dict[str, Any] = {
        "update_id": update_id,
        "callback_query": {
            "id": f"cbq-{update_id}",
            "from": {"id": user_id, "is_bot": False, "first_name": "Owner"},
            "message": {
                "message_id": message_id,
                "date": 1_766_400_000,
                "chat": {"id": chat, "type": "private"},
            },
            "data": data,
        },
    }
    message: dict[str, Any] = raw["callback_query"]["message"]
    if text is not None:
        message["text"] = text
    if reply_markup is not None:
        message["reply_markup"] = reply_markup
    return raw


def parse(raw: dict[str, Any]) -> TgUpdate:
    return TgUpdate.model_validate(raw)

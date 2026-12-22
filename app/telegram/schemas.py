"""Incoming Telegram Bot API update payloads (the subset NEXUS uses).

Unknown fields are ignored so new Telegram fields never break validation. Only
``update_id`` is required at the top level; an update with none of the handled kinds is
"unsupported" and acknowledged without processing.
"""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _TgModel(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True, frozen=True)


class TgUser(_TgModel):
    id: int
    is_bot: bool = False
    first_name: str = ""
    last_name: str | None = None
    username: str | None = None
    language_code: str | None = None


class TgChat(_TgModel):
    id: int
    type: Literal["private", "group", "supergroup", "channel"] | str
    username: str | None = None
    first_name: str | None = None


class TgPhotoSize(_TgModel):
    file_id: str = Field(max_length=256)
    file_unique_id: str | None = Field(default=None, max_length=128)
    width: int = 0
    height: int = 0
    file_size: int | None = None


class TgDocument(_TgModel):
    """A file sent as a document. ``file_name``, ``mime_type`` and ``file_size`` are declared
    by the sender's client: untrusted (the content is sniffed after download)."""

    file_id: str = Field(max_length=256)
    file_unique_id: str | None = Field(default=None, max_length=128)
    file_name: str | None = Field(default=None, max_length=1024)
    mime_type: str | None = Field(default=None, max_length=256)
    file_size: int | None = None


class TgMessage(_TgModel):
    message_id: int
    date: int
    chat: TgChat
    from_user: TgUser | None = Field(default=None, alias="from")
    text: str | None = Field(default=None, max_length=8192)
    # Media. The caption is the user's instruction for the file (Telegram allows 1024).
    caption: str | None = Field(default=None, max_length=4096)
    photo: list[TgPhotoSize] | None = Field(default=None, max_length=20)
    document: TgDocument | None = None
    media_group_id: str | None = Field(default=None, max_length=128)
    # The message this one replies to (Telegram nests only one level).
    reply_to_message: "TgMessage | None" = None
    # Inline keyboard of the message (present on a callback query's message).
    reply_markup: dict[str, Any] | None = None

    @property
    def has_file(self) -> bool:
        return self.document is not None or bool(self.photo)


TgMessage.model_rebuild()


class TgCallbackQuery(_TgModel):
    id: str
    from_user: TgUser = Field(alias="from")
    message: TgMessage | None = None
    # Telegram limits callback data to 64 bytes.
    data: str | None = Field(default=None, max_length=64)


class TgUpdate(_TgModel):
    update_id: int
    message: TgMessage | None = None
    edited_message: TgMessage | None = None
    callback_query: TgCallbackQuery | None = None

    @property
    def update_type(self) -> str:
        if self.message is not None:
            return "message"
        if self.callback_query is not None:
            return "callback_query"
        if self.edited_message is not None:
            return "edited_message"
        return "unsupported"

    @property
    def sender(self) -> TgUser | None:
        if self.message is not None:
            return self.message.from_user
        if self.callback_query is not None:
            return self.callback_query.from_user
        if self.edited_message is not None:
            return self.edited_message.from_user
        return None

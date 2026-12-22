"""Incoming Telegram Bot API update payloads (the subset NEXUS uses).

Unknown fields are ignored so new Telegram fields never break validation. Only
``update_id`` is required at the top level; an update with none of the handled kinds is
"unsupported" and acknowledged without processing.
"""

from typing import Literal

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


class TgMessage(_TgModel):
    message_id: int
    date: int
    chat: TgChat
    from_user: TgUser | None = Field(default=None, alias="from")
    text: str | None = Field(default=None, max_length=8192)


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

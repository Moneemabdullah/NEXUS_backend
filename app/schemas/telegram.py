"""Request/response schemas for the Telegram integration admin endpoints.

None of these ever carry the bot token or the webhook secret.
"""

from datetime import datetime

from pydantic import BaseModel, ConfigDict


class TelegramAccountRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    telegram_user_id: int
    username: str | None
    first_name: str | None
    linked_at: datetime
    last_interaction_at: datetime | None


class TelegramBotRead(BaseModel):
    username: str | None


class TelegramStatusRead(BaseModel):
    bot_configured: bool
    webhook_secret_configured: bool
    webhook_url_configured: bool
    linked: bool
    account: TelegramAccountRead | None
    bot: TelegramBotRead | None
    bot_error: str | None = None


class TelegramLinkCodeRead(BaseModel):
    """Returned once, to the owner who requested it. The code is never shown again."""

    code: str
    expires_at: datetime
    command: str
    deep_link: str | None


class TelegramUnlinkRead(BaseModel):
    unlinked: bool


class TelegramWebhookRegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    drop_pending_updates: bool = False


class TelegramWebhookRegisterRead(BaseModel):
    registered: bool
    url: str
    # Whether the bot's "/" command menu was set (setMyCommands). Best-effort: false does not
    # mean the webhook registration failed.
    commands_registered: bool = False


class TelegramWebhookDeleteRead(BaseModel):
    deleted: bool


class TelegramWebhookStatusRead(BaseModel):
    configured_url: str | None
    registered_url: str | None
    matches: bool
    pending_update_count: int
    last_error_at: datetime | None
    last_error_message: str | None

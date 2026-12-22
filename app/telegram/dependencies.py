"""FastAPI dependency: one Bot API client per request, closed afterwards. Tests override
``get_telegram_bot`` with a fake."""

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends

from app.core.config import Settings, get_app_settings
from app.telegram.api import BotApi
from app.telegram.client import TelegramClient


async def get_telegram_bot(
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> AsyncIterator[BotApi]:
    client = TelegramClient(settings)
    try:
        yield client
    finally:
        await client.aclose()


TelegramBot = Annotated[BotApi, Depends(get_telegram_bot)]

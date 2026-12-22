"""POST /webhooks/telegram: the Telegram Bot API webhook.

Authentication is the X-Telegram-Bot-Api-Secret-Token header (TELEGRAM_WEBHOOK_SECRET),
checked in constant time by a route dependency that runs before any other dependency and
before the body is read. There is deliberately no GET endpoint.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel

from app.agent.dependencies import get_permission_policy, get_tool_registry
from app.agent.policy import PermissionPolicy
from app.agent.tools.registry import ToolRegistry
from app.ai.dependencies import get_llm_provider
from app.ai.provider import LLMProvider
from app.core.config import Settings, get_app_settings
from app.database.session import DbSession
from app.telegram.dependencies import TelegramBot
from app.telegram.webhook import (
    SECRET_HEADER,
    parse_update,
    process_webhook_update,
    read_body,
    verify_secret,
)

router = APIRouter(tags=["webhooks"])

AppSettings = Annotated[Settings, Depends(get_app_settings)]


class TelegramWebhookAck(BaseModel):
    ok: bool = True
    # Present (true) when this update id was already recorded and was not processed again.
    duplicate: bool | None = None


async def _authenticate(
    settings: AppSettings,
    secret: Annotated[str | None, Header(alias=SECRET_HEADER, include_in_schema=False)] = None,
) -> None:
    verify_secret(settings, secret)


@router.post(
    "/webhooks/telegram",
    response_model=TelegramWebhookAck,
    response_model_exclude_none=True,
    dependencies=[Depends(_authenticate)],
    summary="Receive a Telegram update (called by Telegram only)",
)
async def telegram_webhook(
    request: Request,
    session: DbSession,
    settings: AppSettings,
    bot: TelegramBot,
    provider: Annotated[LLMProvider, Depends(get_llm_provider)],
    registry: Annotated[ToolRegistry, Depends(get_tool_registry)],
    policy: Annotated[PermissionPolicy, Depends(get_permission_policy)],
) -> TelegramWebhookAck:
    """Record, deduplicate and handle one update, then acknowledge it with 200.

    Non-LLM updates (commands, callbacks, ignored updates) return quickly. Ordinary messages
    run an agent turn synchronously inside this request, bounded by
    AGENT_TURN_TIMEOUT_SECONDS, because a serverless function cannot work after responding.
    401/503 for authentication and configuration, 413 for bodies over 256 KB, 400 for invalid
    payloads, 503 when the update could not be recorded (Telegram then retries).
    """
    body = await read_body(request)
    update = parse_update(body)
    result = await process_webhook_update(
        update,
        session=session,
        settings=settings,
        bot=bot,
        provider=provider,
        registry=registry,
        policy=policy,
    )
    return TelegramWebhookAck(duplicate=True if result.duplicate else None)

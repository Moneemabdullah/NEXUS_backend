"""FastAPI dependency providing one LLM provider per request, closed afterwards."""

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends

from app.ai.groq_provider import GroqProvider
from app.ai.provider import LLMProvider
from app.core.config import Settings, get_app_settings


async def get_llm_provider(
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> AsyncIterator[LLMProvider]:
    provider = GroqProvider(settings)
    try:
        yield provider
    finally:
        await provider.aclose()

"""Groq implementation of ``LLMProvider`` using the official ``groq`` SDK (AsyncGroq).

The SDK client is created on first use, never at import, and is closed by ``aclose()``.
A provider instance is meant to live for one request (see ``app.ai.dependencies``), which
keeps the HTTP client on the event loop that created it, the safe choice on serverless.
"""

from collections.abc import Sequence
from typing import Any

import groq
from groq import AsyncGroq

from app.ai.errors import (
    LLMAuthenticationError,
    LLMError,
    LLMInvalidRequestError,
    LLMNotConfiguredError,
    LLMProviderError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from app.ai.types import LLMMessage, LLMResponse, TokenUsage, ToolCall, ToolDefinition
from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)


class GroqProvider:
    def __init__(self, settings: Settings, *, client: AsyncGroq | None = None) -> None:
        self._settings = settings
        self._client = client

    @property
    def name(self) -> str:
        return "groq"

    @property
    def model(self) -> str:
        return self._settings.groq_model

    def _get_client(self) -> AsyncGroq:
        if self._client is None:
            key = self._settings.groq_api_key
            if key is None:
                raise LLMNotConfiguredError(
                    "The assistant is not configured: GROQ_API_KEY is not set."
                )
            self._client = AsyncGroq(
                api_key=key.get_secret_value(),
                timeout=self._settings.groq_timeout_seconds,
                max_retries=self._settings.groq_max_retries,
            )
        return self._client

    async def complete(
        self,
        messages: Sequence[LLMMessage],
        *,
        tools: Sequence[ToolDefinition] | None = None,
    ) -> LLMResponse:
        client = self._get_client()
        kwargs: dict[str, Any] = {
            "model": self._settings.groq_model,
            "messages": [_to_groq_message(m) for m in messages],
            "temperature": self._settings.groq_temperature,
            "max_completion_tokens": self._settings.groq_max_tokens,
        }
        if tools:
            kwargs["tools"] = [_to_groq_tool(t) for t in tools]
            kwargs["tool_choice"] = "auto"
        try:
            completion = await client.chat.completions.create(**kwargs)
        except groq.APIError as exc:
            raise _map_error(exc) from None
        return _normalize(completion)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.close()
            self._client = None


def _to_groq_message(message: LLMMessage) -> dict[str, Any]:
    if message.role == "tool":
        return {
            "role": "tool",
            "tool_call_id": message.tool_call_id,
            "content": message.content or "",
        }
    out: dict[str, Any] = {"role": message.role, "content": message.content or ""}
    if message.role == "assistant" and message.tool_calls:
        out["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": call.arguments},
            }
            for call in message.tool_calls
        ]
    return out


def _to_groq_tool(tool: ToolDefinition) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description,
            "parameters": tool.parameters,
        },
    }


def _normalize(completion: Any) -> LLMResponse:
    if not completion.choices:
        raise LLMProviderError("The model returned no choices.")
    choice = completion.choices[0]
    msg = choice.message
    calls = tuple(
        ToolCall(
            id=call.id,
            name=call.function.name,
            arguments=call.function.arguments or "{}",
        )
        for call in (msg.tool_calls or [])
    )
    usage = completion.usage
    return LLMResponse(
        content=msg.content,
        tool_calls=calls,
        finish_reason=choice.finish_reason,
        model=completion.model,
        usage=TokenUsage(
            prompt_tokens=usage.prompt_tokens or 0,
            completion_tokens=usage.completion_tokens or 0,
            total_tokens=usage.total_tokens or 0,
        )
        if usage is not None
        else TokenUsage(),
    )


def _retry_after(exc: groq.APIStatusError) -> float | None:
    value = exc.response.headers.get("retry-after")
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


def _map_error(exc: groq.APIError) -> LLMError:
    """Translate SDK errors. Logs the class and status only, never the request or body."""
    status = getattr(exc, "status_code", None)
    logger.warning(
        "llm_provider_error", provider="groq", error_type=type(exc).__name__, status=status
    )
    if isinstance(exc, groq.APITimeoutError):
        return LLMTimeoutError("The AI provider did not respond in time.")
    if isinstance(exc, groq.APIConnectionError):
        return LLMProviderError("Could not reach the AI provider.")
    if isinstance(exc, groq.AuthenticationError | groq.PermissionDeniedError):
        return LLMAuthenticationError("The AI provider rejected the configured credentials.")
    if isinstance(exc, groq.RateLimitError):
        return LLMRateLimitError(
            "The AI provider rate limit was reached. Try again shortly.",
            retry_after_seconds=_retry_after(exc),
        )
    if isinstance(exc, groq.BadRequestError | groq.UnprocessableEntityError | groq.NotFoundError):
        code = _provider_code(exc)
        return LLMInvalidRequestError(_safe_bad_request_message(code), provider_code=code)
    return LLMProviderError("The AI provider returned an error.")


def _provider_code(exc: groq.APIStatusError) -> str | None:
    """Groq's short error code (e.g. 'model_not_found', 'tool_use_failed'), never its text."""
    body = exc.body if isinstance(exc.body, dict) else None
    error = body.get("error") if body else None
    code = error.get("code") if isinstance(error, dict) else None
    if isinstance(code, str) and code.replace("_", "").isalnum() and len(code) <= 64:
        return code
    return None


def _safe_bad_request_message(code: str | None) -> str:
    if code:
        return f"The AI provider rejected the request ({code})."
    return "The AI provider rejected the request."

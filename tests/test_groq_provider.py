"""GroqProvider with a fake SDK client. No test here ever reaches the network."""

from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any, cast

import groq
import httpx
import pytest
from groq import AsyncGroq

import app.ai.dependencies as ai_dependencies
import app.ai.groq_provider as groq_provider_module
from app.ai import (
    LLMAuthenticationError,
    LLMError,
    LLMInvalidRequestError,
    LLMMessage,
    LLMNotConfiguredError,
    LLMProvider,
    LLMProviderError,
    LLMRateLimitError,
    LLMTimeoutError,
    TokenUsage,
    ToolCall,
    ToolDefinition,
)
from app.ai.dependencies import get_llm_provider
from app.ai.groq_provider import GroqProvider
from app.core.config import Settings
from tests.conftest import make_settings

API_KEY = "gsk_TESTKEYdoNotLeak0123456789"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"


# --- fakes ---------------------------------------------------------------------------------


def _completion(
    *,
    content: str | None = "Hello",
    tool_calls: list[Any] | None = None,
    finish_reason: str = "stop",
    usage: Any = None,
    choices: bool = True,
    model: str = "openai/gpt-oss-120b",
) -> Any:
    message = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason=finish_reason)] if choices else [],
        usage=usage,
        model=model,
    )


def _tool_call(call_id: str, name: str, arguments: str | None) -> Any:
    return SimpleNamespace(
        id=call_id, type="function", function=SimpleNamespace(name=name, arguments=arguments)
    )


class FakeCompletions:
    def __init__(self, result: Any = None, error: BaseException | None = None) -> None:
        self.result = result if result is not None else _completion()
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.result


class FakeClient:
    def __init__(self, result: Any = None, error: BaseException | None = None) -> None:
        self.completions = FakeCompletions(result, error)
        self.chat = SimpleNamespace(completions=self.completions)
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1


def _provider(
    client: FakeClient | None = None, **overrides: Any
) -> tuple[GroqProvider, FakeClient]:
    fake = client or FakeClient()
    values: dict[str, Any] = {"groq_api_key": API_KEY}
    values.update(overrides)
    provider = GroqProvider(make_settings(**values), client=cast(AsyncGroq, fake))
    return provider, fake


def _request() -> httpx.Request:
    return httpx.Request("POST", GROQ_URL)


def _status_error(
    cls: type[groq.APIStatusError],
    status: int,
    *,
    body: Any = None,
    headers: dict[str, str] | None = None,
    message: str | None = None,
) -> groq.APIStatusError:
    response = httpx.Response(status, request=_request(), headers=headers or {}, json=body)
    text = message or f"Error code: {status} - {body} (key {API_KEY})"
    return cls(text, response=response, body=body)


def _assert_no_key(error: LLMError) -> None:
    for text in (str(error), error.message, repr(error.details), repr(error)):
        assert API_KEY not in text


# --- configuration -------------------------------------------------------------------------


def test_provider_satisfies_protocol_and_constructs_without_key() -> None:
    provider = GroqProvider(make_settings())
    assert isinstance(provider, LLMProvider)
    assert provider.name == "groq"
    assert provider.model == "openai/gpt-oss-120b"


async def test_complete_without_key_raises_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_: Any, **__: Any) -> None:
        raise AssertionError("AsyncGroq must not be constructed without a key")

    monkeypatch.setattr(groq_provider_module, "AsyncGroq", _boom)
    provider = GroqProvider(make_settings())
    with pytest.raises(LLMNotConfiguredError) as info:
        await provider.complete([LLMMessage(role="user", content="hi")])
    assert info.value.status_code == 503
    assert info.value.code == "llm_not_configured"
    await provider.aclose()  # nothing to close; must not fail


async def test_client_created_lazily_with_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[dict[str, Any]] = []
    fake = FakeClient()

    def _factory(**kwargs: Any) -> FakeClient:
        created.append(kwargs)
        return fake

    monkeypatch.setattr(groq_provider_module, "AsyncGroq", _factory)
    provider = GroqProvider(
        make_settings(groq_api_key=API_KEY, groq_timeout_seconds=12.5, groq_max_retries=4)
    )
    assert created == []
    await provider.complete([LLMMessage(role="user", content="hi")])
    await provider.complete([LLMMessage(role="user", content="again")])
    assert created == [{"api_key": API_KEY, "timeout": 12.5, "max_retries": 4}]
    await provider.aclose()
    assert fake.close_calls == 1


# --- request mapping -----------------------------------------------------------------------


async def test_request_mapping_with_tools() -> None:
    provider, fake = _provider(groq_model="test-model", groq_temperature=0.7, groq_max_tokens=512)
    messages = [
        LLMMessage(role="system", content="You are NEXUS."),
        LLMMessage(role="user", content="List my tasks"),
        LLMMessage(
            role="assistant",
            content=None,
            tool_calls=(ToolCall(id="call_1", name="list_tasks", arguments='{"limit": 5}'),),
        ),
        LLMMessage(role="tool", content='{"count": 0}', tool_call_id="call_1", name="list_tasks"),
    ]
    tools = [
        ToolDefinition(
            name="list_tasks",
            description="List tasks.",
            parameters={"type": "object", "properties": {"limit": {"type": "integer"}}},
        )
    ]
    await provider.complete(messages, tools=tools)

    (kwargs,) = fake.completions.calls
    assert kwargs["model"] == "test-model"
    assert kwargs["temperature"] == 0.7
    assert kwargs["max_completion_tokens"] == 512
    assert kwargs["tool_choice"] == "auto"
    assert kwargs["tools"] == [
        {
            "type": "function",
            "function": {
                "name": "list_tasks",
                "description": "List tasks.",
                "parameters": {"type": "object", "properties": {"limit": {"type": "integer"}}},
            },
        }
    ]
    assert kwargs["messages"] == [
        {"role": "system", "content": "You are NEXUS."},
        {"role": "user", "content": "List my tasks"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "list_tasks", "arguments": '{"limit": 5}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": '{"count": 0}'},
    ]


@pytest.mark.parametrize("tools", [None, []])
async def test_no_tools_means_no_tool_choice(tools: list[ToolDefinition] | None) -> None:
    provider, fake = _provider()
    await provider.complete([LLMMessage(role="user", content="hi")], tools=tools)
    (kwargs,) = fake.completions.calls
    assert "tools" not in kwargs
    assert "tool_choice" not in kwargs
    assert kwargs["model"] == "openai/gpt-oss-120b"
    assert kwargs["temperature"] == 0.3
    assert kwargs["max_completion_tokens"] == 1024


async def test_tool_message_without_content_sends_empty_string() -> None:
    provider, fake = _provider()
    await provider.complete([LLMMessage(role="tool", tool_call_id="c", content=None)])
    assert fake.completions.calls[0]["messages"] == [
        {"role": "tool", "tool_call_id": "c", "content": ""}
    ]


# --- response normalization ----------------------------------------------------------------


async def test_response_normalization_text() -> None:
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    provider, _ = _provider(FakeClient(_completion(content="Hi there", usage=usage)))
    response = await provider.complete([LLMMessage(role="user", content="hi")])
    assert response.content == "Hi there"
    assert response.tool_calls == ()
    assert response.finish_reason == "stop"
    assert response.model == "openai/gpt-oss-120b"
    assert response.usage == TokenUsage(10, 5, 15)


async def test_response_normalization_tool_calls() -> None:
    calls = [
        _tool_call("call_a", "create_task", '{"title": "x"}'),
        _tool_call("call_b", "get_current_datetime", None),
    ]
    result = _completion(content=None, tool_calls=calls, finish_reason="tool_calls")
    provider, _ = _provider(FakeClient(result))
    response = await provider.complete([LLMMessage(role="user", content="hi")])
    assert response.content is None
    assert response.finish_reason == "tool_calls"
    assert response.tool_calls == (
        ToolCall(id="call_a", name="create_task", arguments='{"title": "x"}'),
        ToolCall(id="call_b", name="get_current_datetime", arguments="{}"),
    )


async def test_missing_usage_gives_zero_usage() -> None:
    provider, _ = _provider(FakeClient(_completion(usage=None)))
    response = await provider.complete([LLMMessage(role="user", content="hi")])
    assert response.usage == TokenUsage()


async def test_partial_usage_fields_default_to_zero() -> None:
    usage = SimpleNamespace(prompt_tokens=3, completion_tokens=None, total_tokens=None)
    provider, _ = _provider(FakeClient(_completion(usage=usage)))
    response = await provider.complete([LLMMessage(role="user", content="hi")])
    assert response.usage == TokenUsage(3, 0, 0)


async def test_no_choices_is_provider_error() -> None:
    provider, _ = _provider(FakeClient(_completion(choices=False)))
    with pytest.raises(LLMProviderError) as info:
        await provider.complete([LLMMessage(role="user", content="hi")])
    assert info.value.status_code == 502


def test_token_usage_addition() -> None:
    assert TokenUsage(1, 2, 3) + TokenUsage(10, 20, 30) == TokenUsage(11, 22, 33)


# --- error mapping -------------------------------------------------------------------------


async def _raise(error: BaseException) -> LLMError:
    provider, _ = _provider(FakeClient(error=error))
    with pytest.raises(LLMError) as info:
        await provider.complete([LLMMessage(role="user", content="hi")])
    assert info.value.__cause__ is None  # raised "from None": SDK error not chained
    _assert_no_key(info.value)
    return info.value


@pytest.mark.parametrize(
    ("cls", "status"),
    [(groq.AuthenticationError, 401), (groq.PermissionDeniedError, 403)],
)
async def test_auth_errors(cls: type[groq.APIStatusError], status: int) -> None:
    body = {"error": {"message": f"Invalid API Key {API_KEY}", "code": "invalid_api_key"}}
    error = await _raise(_status_error(cls, status, body=body))
    assert isinstance(error, LLMAuthenticationError)
    assert error.status_code == 503
    assert error.code == "llm_unavailable"


async def test_rate_limit_with_retry_after() -> None:
    error = await _raise(
        _status_error(
            groq.RateLimitError,
            429,
            body={"error": {"message": "slow down", "code": "rate_limit_exceeded"}},
            headers={"retry-after": "7"},
        )
    )
    assert isinstance(error, LLMRateLimitError)
    assert error.status_code == 429
    assert error.retry_after_seconds == 7.0
    assert error.details == {"retry_after_seconds": 7.0}


@pytest.mark.parametrize("headers", [{}, {"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}])
async def test_rate_limit_without_numeric_retry_after(headers: dict[str, str]) -> None:
    error = await _raise(_status_error(groq.RateLimitError, 429, body={}, headers=headers))
    assert isinstance(error, LLMRateLimitError)
    assert error.retry_after_seconds is None


async def test_bad_request_exposes_only_error_code() -> None:
    secret_text = f"Prompt contained private data and key {API_KEY}"
    body = {"error": {"message": secret_text, "code": "tool_use_failed"}}
    error = await _raise(_status_error(groq.BadRequestError, 400, body=body))
    assert isinstance(error, LLMInvalidRequestError)
    assert error.status_code == 502
    assert error.message == "The AI provider rejected the request (tool_use_failed)."
    assert error.provider_code == "tool_use_failed"
    assert "private data" not in str(error)


@pytest.mark.parametrize(
    "body",
    [
        None,
        {"error": "plain string"},
        {"error": {"message": "no code"}},
        {"error": {"code": "has spaces; DROP TABLE"}},
        {"error": {"code": "x" * 65}},
        {"error": {"code": 42}},
    ],
)
async def test_bad_request_without_safe_code(body: Any) -> None:
    error = await _raise(_status_error(groq.BadRequestError, 400, body=body))
    assert isinstance(error, LLMInvalidRequestError)
    assert error.message == "The AI provider rejected the request."
    assert error.provider_code is None


@pytest.mark.parametrize(
    ("cls", "status"),
    [(groq.NotFoundError, 404), (groq.UnprocessableEntityError, 422)],
)
async def test_other_client_errors_are_invalid_request(
    cls: type[groq.APIStatusError], status: int
) -> None:
    body = {"error": {"code": "model_not_found", "message": "secret details"}}
    error = await _raise(_status_error(cls, status, body=body))
    assert isinstance(error, LLMInvalidRequestError)
    assert "model_not_found" in error.message
    assert "secret details" not in error.message


async def test_timeout() -> None:
    error = await _raise(groq.APITimeoutError(request=_request()))
    assert isinstance(error, LLMTimeoutError)
    assert error.status_code == 504
    assert error.code == "llm_timeout"


async def test_connection_error() -> None:
    error = await _raise(
        groq.APIConnectionError(message=f"cannot connect with {API_KEY}", request=_request())
    )
    assert type(error) is LLMProviderError
    assert error.status_code == 502
    assert error.message == "Could not reach the AI provider."


async def test_internal_server_error() -> None:
    error = await _raise(
        _status_error(groq.InternalServerError, 500, body={"error": {"message": "oops"}})
    )
    assert type(error) is LLMProviderError
    assert error.status_code == 502
    assert error.message == "The AI provider returned an error."


async def test_non_sdk_exceptions_propagate() -> None:
    provider, _ = _provider(FakeClient(error=RuntimeError("bug")))
    with pytest.raises(RuntimeError):
        await provider.complete([LLMMessage(role="user", content="hi")])


async def test_error_log_never_contains_key(capsys: pytest.CaptureFixture[str]) -> None:
    body = {"error": {"message": f"bad key {API_KEY}", "code": "invalid_api_key"}}
    await _raise(_status_error(groq.AuthenticationError, 401, body=body))
    captured = capsys.readouterr()
    assert API_KEY not in captured.out
    assert API_KEY not in captured.err


# --- lifecycle -----------------------------------------------------------------------------


async def test_aclose_closes_client_and_is_idempotent() -> None:
    provider, fake = _provider()
    await provider.complete([LLMMessage(role="user", content="hi")])
    await provider.aclose()
    await provider.aclose()
    assert fake.close_calls == 1


async def test_get_llm_provider_closes_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeClient()
    created: list[GroqProvider] = []

    def _factory(settings: Settings) -> GroqProvider:
        provider = GroqProvider(settings, client=cast(AsyncGroq, fake))
        created.append(provider)
        return provider

    monkeypatch.setattr(ai_dependencies, "GroqProvider", _factory)
    settings = make_settings(groq_api_key=API_KEY)
    gen = cast(AsyncGenerator[Any, None], get_llm_provider(settings))
    provider = await gen.__anext__()
    assert provider is created[0]
    await provider.complete([LLMMessage(role="user", content="hi")])
    with pytest.raises(StopAsyncIteration):
        await gen.__anext__()
    assert fake.close_calls == 1


async def test_get_llm_provider_closes_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeClient()
    monkeypatch.setattr(
        ai_dependencies,
        "GroqProvider",
        lambda settings: GroqProvider(settings, client=cast(AsyncGroq, fake)),
    )
    gen = cast(AsyncGenerator[Any, None], get_llm_provider(make_settings()))
    await gen.__anext__()
    with pytest.raises(ValueError, match="handler failed"):
        await gen.athrow(ValueError("handler failed"))
    assert fake.close_calls == 1


async def test_get_llm_provider_without_key_yields_unconfigured_provider() -> None:
    gen = cast(AsyncGenerator[Any, None], get_llm_provider(make_settings()))
    provider = await gen.__anext__()
    assert isinstance(provider, GroqProvider)
    with pytest.raises(LLMNotConfiguredError):
        await provider.complete([LLMMessage(role="user", content="hi")])
    await gen.aclose()

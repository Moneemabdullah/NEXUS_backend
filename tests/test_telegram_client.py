"""TelegramClient over httpx.MockTransport. No test here ever reaches the network."""

import json
import logging
from collections.abc import Callable
from typing import Any

import httpx
import pytest
import structlog
from pydantic import SecretStr
from structlog.testing import capture_logs

from app.core.config import Settings
from app.telegram import client as telegram_client
from app.telegram.api import BotApi, BotInfo, SentMessage, WebhookInfo
from app.telegram.client import TelegramClient
from app.telegram.errors import (
    TelegramAuthError,
    TelegramBadRequestError,
    TelegramError,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotConfiguredError,
    TelegramNotFoundError,
    TelegramRateLimitError,
    TelegramServerError,
    TelegramTimeoutError,
)

TOKEN = "123456789:AAH-testTokenDoNotLeak_abcdefghijklmn"  # noqa: S105
BASE = "https://api.telegram.org"

Handler = Callable[[httpx.Request], httpx.Response]


def _settings(token: str | None = TOKEN, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "environment": "test",
        "telegram_bot_token": SecretStr(token) if token is not None else None,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


class Recorder:
    def __init__(self, handler: Handler) -> None:
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)

    @property
    def last_body(self) -> dict[str, Any]:
        body: dict[str, Any] = json.loads(self.requests[-1].content)
        return body


def _ok(result: Any) -> Handler:
    return lambda _request: httpx.Response(200, json={"ok": True, "result": result})


def _fail(status: int, description: str, **extra: Any) -> Handler:
    body = {"ok": False, "error_code": status, "description": description, **extra}
    return lambda _request: httpx.Response(status, json=body)


def _client(handler: Handler, **settings: Any) -> tuple[TelegramClient, Recorder]:
    recorder = Recorder(handler)
    http = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
    return TelegramClient(_settings(**settings), http=http), recorder


def _assert_no_token(*texts: object) -> None:
    for text in texts:
        assert TOKEN not in str(text)
        assert TOKEN.split(":", 1)[1] not in str(text)


MESSAGE = {"message_id": 42, "chat": {"id": 777, "type": "private"}, "date": 1, "text": "x"}


# --- protocol ------------------------------------------------------------------------------


def test_satisfies_bot_api_protocol() -> None:
    bot: BotApi = TelegramClient(_settings())
    assert isinstance(bot, TelegramClient)


def test_construction_never_fails_or_creates_http() -> None:
    client = TelegramClient(_settings(token=None))
    assert client._http is None


# --- request shapes and parsing ------------------------------------------------------------


async def test_get_me() -> None:
    client, rec = _client(_ok({"id": 1, "is_bot": True, "first_name": "Nexus", "username": "nx"}))
    info = await client.get_me()
    assert info == BotInfo(id=1, username="nx", first_name="Nexus")
    req = rec.requests[0]
    assert req.method == "POST"
    assert str(req.url) == f"{BASE}/bot{TOKEN}/getMe"
    assert rec.last_body == {}


async def test_get_me_without_username() -> None:
    client, _ = _client(_ok({"id": 1, "first_name": "Nexus"}))
    assert (await client.get_me()).username is None


async def test_send_message_full() -> None:
    client, rec = _client(_ok(MESSAGE))
    markup = {"inline_keyboard": [[{"text": "Yes", "callback_data": "a:1"}]]}
    sent = await client.send_message(777, "hello", reply_markup=markup)
    assert sent == SentMessage(chat_id=777, message_id=42)
    assert rec.requests[0].url.path == f"/bot{TOKEN}/sendMessage"
    assert rec.last_body == {
        "chat_id": 777,
        "text": "hello",
        "parse_mode": "HTML",
        "reply_markup": markup,
        "link_preview_options": {"is_disabled": True},
    }


async def test_send_message_omits_none_fields() -> None:
    client, rec = _client(_ok(MESSAGE))
    await client.send_message(777, "hello", parse_mode=None)
    assert rec.last_body == {
        "chat_id": 777,
        "text": "hello",
        "link_preview_options": {"is_disabled": True},
    }


async def test_edit_message_text() -> None:
    client, rec = _client(_ok(MESSAGE))
    await client.edit_message_text(777, 42, "new", parse_mode="MarkdownV2")
    assert rec.requests[0].url.path.endswith("/editMessageText")
    assert rec.last_body == {
        "chat_id": 777,
        "message_id": 42,
        "text": "new",
        "parse_mode": "MarkdownV2",
        "link_preview_options": {"is_disabled": True},
    }


async def test_edit_message_text_with_markup_and_no_parse_mode() -> None:
    client, rec = _client(_ok(True))
    markup: dict[str, Any] = {"inline_keyboard": []}
    await client.edit_message_text(1, 2, "t", parse_mode=None, reply_markup=markup)
    assert "parse_mode" not in rec.last_body
    assert rec.last_body["reply_markup"] == markup


async def test_send_chat_action() -> None:
    client, rec = _client(_ok(True))
    await client.send_chat_action(777)
    assert rec.requests[0].url.path.endswith("/sendChatAction")
    assert rec.last_body == {"chat_id": 777, "action": "typing"}


async def test_answer_callback_query() -> None:
    client, rec = _client(_ok(True))
    await client.answer_callback_query("cbq1")
    assert rec.requests[0].url.path.endswith("/answerCallbackQuery")
    assert rec.last_body == {"callback_query_id": "cbq1", "show_alert": False}
    await client.answer_callback_query("cbq2", text="Done", show_alert=True)
    assert rec.last_body == {"callback_query_id": "cbq2", "text": "Done", "show_alert": True}


async def test_set_webhook() -> None:
    client, rec = _client(_ok(True))
    await client.set_webhook(
        "https://example.com/api/v1/webhooks/telegram",
        secret_token="s3cret-value",  # noqa: S106
        allowed_updates=["message", "callback_query"],
        drop_pending_updates=True,
    )
    assert rec.requests[0].url.path.endswith("/setWebhook")
    assert rec.last_body == {
        "url": "https://example.com/api/v1/webhooks/telegram",
        "secret_token": "s3cret-value",
        "allowed_updates": ["message", "callback_query"],
        "drop_pending_updates": True,
    }


async def test_set_webhook_error_does_not_echo_secret() -> None:
    client, _ = _client(_fail(400, "Bad Request: bad secret s3cret-value"))
    with pytest.raises(TelegramBadRequestError) as info:
        await client.set_webhook(
            "https://e.com",
            secret_token="s3cret-value",  # noqa: S106
            allowed_updates=[],
        )
    assert "s3cret-value" not in str(info.value)


async def test_delete_webhook() -> None:
    client, rec = _client(_ok(True))
    await client.delete_webhook()
    assert rec.requests[0].url.path.endswith("/deleteWebhook")
    assert rec.last_body == {"drop_pending_updates": False}


async def test_set_my_commands() -> None:
    client, rec = _client(_ok(True))
    await client.set_my_commands([("tasks", "Pending tasks"), ("help", "What I can do")])
    assert rec.requests[0].url.path.endswith("/setMyCommands")
    assert rec.last_body == {
        "commands": [
            {"command": "tasks", "description": "Pending tasks"},
            {"command": "help", "description": "What I can do"},
        ]
    }


async def test_set_my_commands_error_is_mapped() -> None:
    client, _ = _client(_fail(400, "Bad Request: BOT_COMMAND_INVALID"))
    with pytest.raises(TelegramBadRequestError):
        await client.set_my_commands([("Bad Command", "x")])


async def test_get_webhook_info_full() -> None:
    client, rec = _client(
        _ok(
            {
                "url": "https://example.com/hook",
                "has_custom_certificate": False,
                "pending_update_count": 3,
                "last_error_date": 1700000000,
                "last_error_message": "Wrong response from the webhook: 500",
                "max_connections": 40,
                "allowed_updates": ["message"],
                "ip_address": "1.2.3.4",
            }
        )
    )
    info = await client.get_webhook_info()
    assert rec.requests[0].url.path.endswith("/getWebhookInfo")
    assert info == WebhookInfo(
        url="https://example.com/hook",
        pending_update_count=3,
        last_error_date=1700000000,
        last_error_message="Wrong response from the webhook: 500",
        max_connections=40,
        allowed_updates=["message"],
    )


async def test_get_webhook_info_minimal() -> None:
    client, _ = _client(_ok({"url": "", "pending_update_count": 0}))
    info = await client.get_webhook_info()
    assert info == WebhookInfo("", 0, None, None, None, None)


async def test_base_url_trailing_slash() -> None:
    client, rec = _client(_ok(True), telegram_api_base_url="http://local.test/")
    await client.send_chat_action(1)
    assert str(rec.requests[0].url) == f"http://local.test/bot{TOKEN}/sendChatAction"


@pytest.mark.parametrize(
    ("method", "result"),
    [
        ("get_me", {"first_name": "x"}),
        ("get_me", "nope"),
        ("send_message", {"message_id": 1}),
        ("get_webhook_info", {"url": 5}),
    ],
)
async def test_unexpected_result_raises(method: str, result: Any) -> None:
    client, _ = _client(_ok(result))
    with pytest.raises(TelegramError) as info:
        if method == "send_message":
            await client.send_message(1, "x")
        else:
            await getattr(client, method)()
    assert type(info.value) is TelegramError


# --- error mapping -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "error_cls", "transient"),
    [
        (400, TelegramBadRequestError, False),
        (401, TelegramAuthError, False),
        (403, TelegramForbiddenError, False),
        (404, TelegramNotFoundError, False),
        (500, TelegramServerError, True),
        (502, TelegramServerError, True),
        (409, TelegramError, False),
    ],
)
async def test_error_mapping(status: int, error_cls: type[TelegramError], transient: bool) -> None:
    client, _ = _client(_fail(status, "Some: description"))
    with pytest.raises(TelegramError) as info:
        await client.send_message(1, "x")
    assert type(info.value) is error_cls
    assert info.value.error_code == status
    assert info.value.description == "Some: description"
    assert info.value.transient is transient


async def test_forbidden_description() -> None:
    client, _ = _client(_fail(403, "Forbidden: bot was blocked by the user"))
    with pytest.raises(TelegramForbiddenError, match="bot was blocked"):
        await client.send_message(1, "x")


async def test_rate_limit_retry_after() -> None:
    client, _ = _client(
        _fail(429, "Too Many Requests: retry after 7", parameters={"retry_after": 7})
    )
    with pytest.raises(TelegramRateLimitError) as info:
        await client.send_message(1, "x")
    assert info.value.retry_after == 7.0
    assert info.value.transient is True
    assert info.value.error_code == 429


async def test_rate_limit_without_parameters() -> None:
    client, _ = _client(_fail(429, "Too Many Requests"))
    with pytest.raises(TelegramRateLimitError) as info:
        await client.send_message(1, "x")
    assert info.value.retry_after is None


async def test_error_code_body_wins_over_http_status() -> None:
    client, _ = _client(
        lambda _r: httpx.Response(200, json={"ok": False, "error_code": 403, "description": "x"})
    )
    with pytest.raises(TelegramForbiddenError):
        await client.send_chat_action(1)


async def test_error_without_description_uses_fallback() -> None:
    client, _ = _client(lambda _r: httpx.Response(400, json={"ok": False}))
    with pytest.raises(TelegramBadRequestError) as info:
        await client.send_chat_action(1)
    assert info.value.error_code == 400
    assert info.value.description


async def test_timeout_maps_to_timeout_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"timed out {request.url}", request=request)

    client, _ = _client(handler)
    with pytest.raises(TelegramTimeoutError) as info:
        await client.send_message(1, "x")
    assert info.value.transient is True
    assert info.value.__cause__ is None
    _assert_no_token(info.value, info.value.description)


@pytest.mark.parametrize("exc_cls", [httpx.ConnectError, httpx.ConnectTimeout])
async def test_connect_failure_maps_to_network_error(exc_cls: type[httpx.TransportError]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc_cls(f"failed {request.url}", request=request)

    client, _ = _client(handler)
    with pytest.raises(TelegramNetworkError) as info:
        await client.send_message(1, "x")
    assert not isinstance(info.value, TelegramTimeoutError)
    _assert_no_token(info.value)


async def test_other_http_error_maps_to_network_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.RemoteProtocolError(f"broken {request.url}", request=request)

    client, _ = _client(handler)
    with pytest.raises(TelegramNetworkError) as info:
        await client.get_me()
    _assert_no_token(info.value)


@pytest.mark.parametrize(
    ("status", "error_cls"),
    [(502, TelegramServerError), (200, TelegramError), (400, TelegramError)],
)
async def test_malformed_json(status: int, error_cls: type[TelegramError]) -> None:
    client, _ = _client(lambda _r: httpx.Response(status, text=f"<html>{TOKEN}</html>"))
    with pytest.raises(TelegramError) as info:
        await client.get_me()
    assert type(info.value) is error_cls
    _assert_no_token(info.value)


async def test_non_object_json() -> None:
    client, _ = _client(lambda _r: httpx.Response(200, json=[1, 2]))
    with pytest.raises(TelegramError):
        await client.get_me()


async def test_edit_not_modified_is_success() -> None:
    client, _ = _client(
        _fail(
            400,
            "Bad Request: message is not modified: specified new message content and reply "
            "markup are exactly the same as a current content and reply markup of the message",
        )
    )
    await client.edit_message_text(1, 2, "same")  # does not raise


async def test_not_modified_only_tolerated_for_edit() -> None:
    client, _ = _client(_fail(400, "Bad Request: message is not modified"))
    with pytest.raises(TelegramBadRequestError):
        await client.send_message(1, "x")


async def test_edit_other_bad_request_still_raises() -> None:
    client, _ = _client(_fail(400, "Bad Request: message to edit not found"))
    with pytest.raises(TelegramBadRequestError):
        await client.edit_message_text(1, 2, "x")


# --- not configured ------------------------------------------------------------------------


@pytest.mark.parametrize("token", [None, ""])
async def test_not_configured_makes_no_request(token: str | None) -> None:
    client, rec = _client(_ok(True), token=token)
    with pytest.raises(TelegramNotConfiguredError):
        await client.send_message(1, "x")
    with pytest.raises(TelegramNotConfiguredError):
        await client.get_me()
    assert rec.requests == []


async def test_not_configured_creates_no_http_client() -> None:
    client = TelegramClient(_settings(token=None))
    with pytest.raises(TelegramNotConfiguredError):
        await client.get_webhook_info()
    assert client._http is None
    await client.aclose()


# --- lifecycle -----------------------------------------------------------------------------


async def test_lazy_owned_client_and_aclose(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[httpx.AsyncClient] = []
    real = httpx.AsyncClient
    recorder = Recorder(_ok(True))

    def factory(**kwargs: Any) -> httpx.AsyncClient:
        timeout = kwargs["timeout"]
        assert isinstance(timeout, httpx.Timeout)
        assert timeout.read == 3.5 and timeout.connect == 3.5  # connect = min(total, 5)
        client = real(transport=httpx.MockTransport(recorder), **kwargs)
        created.append(client)
        return client

    monkeypatch.setattr("app.telegram.client.httpx.AsyncClient", factory)
    client = TelegramClient(_settings(telegram_api_timeout_seconds=3.5))
    assert created == []
    await client.send_chat_action(1)
    await client.send_chat_action(2)
    assert len(created) == 1
    assert len(recorder.requests) == 2
    await client.aclose()
    assert created[0].is_closed
    await client.aclose()  # idempotent


async def test_aclose_without_client_is_safe() -> None:
    client = TelegramClient(_settings())
    await client.aclose()
    await client.aclose()


async def test_injected_client_not_closed() -> None:
    client, rec = _client(_ok(True))
    http = client._http
    assert http is not None
    await client.aclose()
    assert not http.is_closed
    await client.send_chat_action(1)  # still usable
    assert len(rec.requests) == 1
    await http.aclose()


# --- secrecy -------------------------------------------------------------------------------


async def test_token_in_description_is_redacted() -> None:
    client, _ = _client(_fail(401, f"Unauthorized: token {TOKEN} invalid"))
    with pytest.raises(TelegramAuthError) as info:
        await client.get_me()
    _assert_no_token(info.value, info.value.description, repr(info.value))
    assert "[REDACTED]" in info.value.description


async def test_long_description_is_truncated() -> None:
    client, _ = _client(_fail(400, "Bad Request: " + "x" * 5000))
    with pytest.raises(TelegramBadRequestError) as info:
        await client.get_me()
    assert len(info.value.description) <= 200


def _failing_handlers() -> list[Handler]:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(str(request.url), request=request)

    def connect(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(str(request.url), request=request)

    return [
        timeout,
        connect,
        _fail(401, f"Unauthorized {TOKEN}"),
        _fail(429, "Too Many Requests", parameters={"retry_after": 1}),
        _fail(500, f"Internal {TOKEN}"),
        lambda _r: httpx.Response(502, text=f"bad gateway {TOKEN}"),
    ]


async def test_token_never_logged_or_in_errors(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_text = "private user message"  # noqa: S105
    with capture_logs() as logs, caplog.at_level(logging.DEBUG):
        # The module logger may already be cached by an earlier test
        # (cache_logger_on_first_use); a fresh proxy binds to capture_logs' config.
        monkeypatch.setattr(telegram_client, "logger", structlog.get_logger("app.telegram.client"))
        for handler in _failing_handlers():
            client, _ = _client(handler)
            with pytest.raises(TelegramError) as info:
                await client.send_message(1, secret_text)
            _assert_no_token(info.value, repr(info.value), info.value.description)
            assert info.value.__cause__ is None
            await client.aclose()
    assert logs, "expected error logs"
    for entry in logs:
        _assert_no_token(entry)
        assert secret_text not in str(entry)
        assert set(entry) <= {"event", "log_level", "method", "status", "error_code", "error_type"}
    _assert_no_token(caplog.text)
    # configure_logging() raises httpx to WARNING, so its request line is normally absent;
    # if it is emitted (logger level changed elsewhere), the module filter scrubs the token.
    assert "/bot" not in caplog.text or "/bot[REDACTED]/sendMessage" in caplog.text
    assert secret_text not in caplog.text

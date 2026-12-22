"""HTTP API: /api/v1/integrations/telegram/* on in-memory SQLite with a FakeBot."""

import hashlib
import re
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest
import structlog
import structlog.testing
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.api.v1.telegram_integration as router_module
import app.database.session as session_module
import app.telegram.linking as linking_module
from app.api.v1.telegram_integration import router as telegram_router
from app.core.config import Settings
from app.models import TelegramLinkCode, User
from app.telegram.dependencies import get_telegram_bot
from app.telegram.errors import (
    TelegramAuthError,
    TelegramBadRequestError,
    TelegramNotConfiguredError,
)
from app.telegram.linking import TelegramLinkService
from app.telegram.menu import BOT_COMMANDS
from app.telegram.schemas import TgUser
from tests.fakes import ALICE, BOB, api_client, build_api, sqlite_engine
from tests.telegram_fakes import OWNER_TG_ID, FakeBot

Factory = async_sessionmaker[AsyncSession]
BASE = "/api/v1/integrations/telegram"
TOKEN = "123456789:AAH-test-token-value-0123456789abcdef"  # noqa: S105 (fake)
SECRET = "webhook_secret_value_xyz_0123456789abcdef"  # noqa: S105 (fake)
HOOK_URL = "https://nexus.example.com/api/v1/webhooks/telegram"
CONFIGURED: dict[str, Any] = {
    "telegram_bot_token": TOKEN,
    "telegram_webhook_secret": SECRET,
    "telegram_webhook_url": HOOK_URL,
}

ROUTES = [
    ("GET", "/status"),
    ("POST", "/link-code"),
    ("POST", "/unlink"),
    ("POST", "/webhook/register"),
    ("DELETE", "/webhook"),
    ("GET", "/webhook/status"),
]


@pytest.fixture
async def factory(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Factory]:
    engine = await sqlite_engine()
    f = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(session_module, "get_session_factory", lambda settings=None: f)
    yield f
    await engine.dispose()


@pytest.fixture
def bot() -> FakeBot:
    return FakeBot()


def make_app(bot: FakeBot, **overrides: Any) -> FastAPI:
    application = build_api(**overrides)
    mounted = {getattr(r, "path", "") for r in application.routes}
    if f"{BASE}/status" not in mounted:
        application.include_router(telegram_router, prefix="/api/v1")
    application.dependency_overrides[get_telegram_bot] = lambda: bot
    return application


ClientFactory = Callable[..., httpx.AsyncClient]


@pytest.fixture
def client_for(factory: Factory, bot: FakeBot) -> ClientFactory:
    def _make(**overrides: Any) -> httpx.AsyncClient:
        return api_client(make_app(bot, **overrides))

    return _make


async def link(factory: Factory, email: str, tg_id: int = OWNER_TG_ID) -> None:
    """Link ``email``'s user to ``tg_id`` the way the bot would (issue + redeem)."""
    from tests.fakes import make_user

    async with factory() as session:
        user = await session.scalar(select(User).where(User.email == email))
        if user is None:
            user = await make_user(session, email)
        service = TelegramLinkService(session, Settings(_env_file=None, environment="test"))
        issued = await service.issue_code(user.id)
        await service.redeem(
            issued.code,
            telegram_user=TgUser(id=tg_id, first_name="Owner", username="owner"),
            chat_id=tg_id,
        )


def assert_no_secrets(text: str) -> None:
    assert TOKEN not in text
    assert TOKEN.split(":")[1] not in text
    assert SECRET not in text


# --- auth ----------------------------------------------------------------------------------


@pytest.mark.parametrize(("method", "path"), ROUTES)
async def test_every_route_requires_auth(
    client_for: ClientFactory, bot: FakeBot, method: str, path: str
) -> None:
    async with client_for(**CONFIGURED) as c:
        response = await c.request(method, BASE + path)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"
    assert bot.calls == []


# --- status --------------------------------------------------------------------------------


async def test_status_unconfigured(client_for: ClientFactory, bot: FakeBot) -> None:
    async with client_for() as c:
        response = await c.get(f"{BASE}/status", headers=ALICE)
    assert response.status_code == 200
    assert response.json() == {
        "bot_configured": False,
        "webhook_secret_configured": False,
        "webhook_url_configured": False,
        "linked": False,
        "account": None,
        "bot": None,
        "bot_error": None,
    }
    assert bot.calls == []  # no Telegram call without a token


async def test_status_configured_and_linked(
    client_for: ClientFactory, factory: Factory, bot: FakeBot
) -> None:
    await link(factory, "alice@example.com")
    async with client_for(**CONFIGURED) as c:
        response = await c.get(f"{BASE}/status", headers=ALICE)
    assert response.status_code == 200
    body = response.json()
    assert body["bot_configured"] and body["webhook_secret_configured"]
    assert body["webhook_url_configured"] and body["linked"]
    assert body["bot"] == {"username": "nexus_test_bot"}
    assert body["bot_error"] is None
    account = body["account"]
    assert account["telegram_user_id"] == OWNER_TG_ID
    assert account["username"] == "owner" and account["first_name"] == "Owner"
    assert account["linked_at"] is not None and account["last_interaction_at"] is None
    assert set(account) == {
        "telegram_user_id",
        "username",
        "first_name",
        "linked_at",
        "last_interaction_at",
    }
    assert_no_secrets(response.text)


async def test_status_bot_error_is_safe(client_for: ClientFactory, bot: FakeBot) -> None:
    bot.fail("get_me", TelegramAuthError(f"Unauthorized for bot{TOKEN}", error_code=401))
    async with client_for(**CONFIGURED) as c:
        response = await c.get(f"{BASE}/status", headers=ALICE)
    assert response.status_code == 200
    body = response.json()
    assert body["bot"] is None
    assert body["bot_error"] == "The Telegram bot could not be reached."
    assert_no_secrets(response.text)


async def test_user_isolation(client_for: ClientFactory, factory: Factory) -> None:
    await link(factory, "alice@example.com")
    async with client_for(**CONFIGURED) as c:
        bob_status = (await c.get(f"{BASE}/status", headers=BOB)).json()
        assert bob_status["linked"] is False and bob_status["account"] is None
        bob_unlink = await c.post(f"{BASE}/unlink", headers=BOB)
        assert bob_unlink.json() == {"unlinked": False}
        alice_status = (await c.get(f"{BASE}/status", headers=ALICE)).json()
    assert alice_status["linked"] is True


# --- link code / unlink --------------------------------------------------------------------


async def test_link_code_response(
    client_for: ClientFactory,
    factory: Factory,
    bot: FakeBot,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # structlog caches loggers at their first use, so capture these modules' logs directly.
    capture = structlog.testing.CapturingLogger()
    captured_logger = structlog.wrap_logger(
        capture, processors=[structlog.processors.JSONRenderer()]
    )
    monkeypatch.setattr(linking_module, "logger", captured_logger)
    monkeypatch.setattr(router_module, "logger", captured_logger)
    async with client_for(log_level="DEBUG", **CONFIGURED) as c:
        response = await c.post(f"{BASE}/link-code", headers=ALICE)
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    code = body["code"]
    assert len(code) == 32
    assert body["command"] == f"/start {code}"
    assert body["deep_link"] == f"https://t.me/nexus_test_bot?start={code}"
    assert body["expires_at"]

    logged = " ".join(str(call) for call in capture.calls)
    assert "telegram_link_code_issued" in logged
    assert code not in logged
    captured = capsys.readouterr()
    assert code not in captured.out and code not in captured.err
    assert code not in caplog.text
    async with factory() as session:
        (row,) = (await session.scalars(select(TelegramLinkCode))).all()
    assert row.code_hash == hashlib.sha256(code.encode()).hexdigest()


async def test_link_code_without_bot_has_no_deep_link(
    client_for: ClientFactory, bot: FakeBot
) -> None:
    async with client_for() as c:
        response = await c.post(f"{BASE}/link-code", headers=ALICE)
    assert response.status_code == 201
    assert response.json()["deep_link"] is None
    assert bot.calls == []


async def test_link_code_get_me_failure_still_issues(
    client_for: ClientFactory, bot: FakeBot
) -> None:
    bot.fail("get_me", TelegramAuthError("Unauthorized", error_code=401))
    async with client_for(**CONFIGURED) as c:
        response = await c.post(f"{BASE}/link-code", headers=ALICE)
    assert response.status_code == 201
    assert response.json()["deep_link"] is None


async def test_link_code_rate_limited(client_for: ClientFactory) -> None:
    async with client_for() as c:
        for _ in range(5):
            assert (await c.post(f"{BASE}/link-code", headers=ALICE)).status_code == 201
        response = await c.post(f"{BASE}/link-code", headers=ALICE)
        assert response.status_code == 429
        assert response.json()["error"]["code"] == "rate_limited"
        # Per user: Bob can still get one.
        assert (await c.post(f"{BASE}/link-code", headers=BOB)).status_code == 201


async def test_unlink(client_for: ClientFactory, factory: Factory) -> None:
    async with client_for() as c:
        await c.get(f"{BASE}/status", headers=ALICE)  # creates the user
        assert (await c.post(f"{BASE}/unlink", headers=ALICE)).json() == {"unlinked": False}
        await link(factory, "alice@example.com")
        assert (await c.post(f"{BASE}/unlink", headers=ALICE)).json() == {"unlinked": True}
        status = (await c.get(f"{BASE}/status", headers=ALICE)).json()
    assert status["linked"] is False and status["account"] is None


# --- webhook registration ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("missing", "names"),
    [
        (("telegram_bot_token",), ["TELEGRAM_BOT_TOKEN"]),
        (("telegram_webhook_secret",), ["TELEGRAM_WEBHOOK_SECRET"]),
        (("telegram_webhook_url",), ["TELEGRAM_WEBHOOK_URL"]),
        (
            ("telegram_bot_token", "telegram_webhook_secret", "telegram_webhook_url"),
            ["TELEGRAM_BOT_TOKEN", "TELEGRAM_WEBHOOK_SECRET", "TELEGRAM_WEBHOOK_URL"],
        ),
    ],
)
async def test_register_requires_configuration(
    client_for: ClientFactory, bot: FakeBot, missing: tuple[str, ...], names: list[str]
) -> None:
    config = {k: v for k, v in CONFIGURED.items() if k not in missing}
    async with client_for(**config) as c:
        response = await c.post(f"{BASE}/webhook/register", headers=ALICE)
    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "telegram_not_configured"
    assert error["details"] == {"missing": names}
    for name in names:
        assert name in error["message"]
    assert_no_secrets(response.text)
    assert bot.calls == []


@pytest.mark.parametrize(
    "url",
    [
        "http://nexus.example.com/api/v1/webhooks/telegram",
        "https://nexus.example.com/api/v1/webhooks/telegram?x=1",
        "https://nexus.example.com/api/v1/webhooks/telegram?",
        "https://nexus.example.com/api/v1/webhooks/telegram#frag",
        "https://user:pw@nexus.example.com/api/v1/webhooks/telegram",
        "https:///api/v1/webhooks/telegram",
        "/api/v1/webhooks/telegram",
        "https://nexus.example.com:notaport/hook",
    ],
)
async def test_register_rejects_invalid_url(
    client_for: ClientFactory, bot: FakeBot, url: str
) -> None:
    async with client_for(**{**CONFIGURED, "telegram_webhook_url": url}) as c:
        response = await c.post(f"{BASE}/webhook/register", headers=ALICE)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_webhook_url"
    assert "pw" not in response.json()["error"]["message"]
    assert bot.calls == []


async def test_register_success(client_for: ClientFactory, bot: FakeBot) -> None:
    async with client_for(**CONFIGURED) as c:
        response = await c.post(
            f"{BASE}/webhook/register",
            headers={**ALICE, "Host": "evil.example.org"},
            json={"drop_pending_updates": True},
        )
    assert response.status_code == 200, response.text
    assert response.json() == {"registered": True, "url": HOOK_URL, "commands_registered": True}
    assert bot.sent("set_webhook") == [
        {
            "url": HOOK_URL,
            "secret_token": SECRET,
            "allowed_updates": ["message", "callback_query"],
            "drop_pending_updates": True,
        }
    ]
    assert_no_secrets(response.text)


async def test_register_default_body(client_for: ClientFactory, bot: FakeBot) -> None:
    async with client_for(**CONFIGURED) as c:
        response = await c.post(f"{BASE}/webhook/register", headers=ALICE)
    assert response.status_code == 200
    assert bot.sent("set_webhook")[0]["drop_pending_updates"] is False


async def test_register_sets_command_menu(client_for: ClientFactory, bot: FakeBot) -> None:
    async with client_for(**CONFIGURED) as c:
        response = await c.post(f"{BASE}/webhook/register", headers=ALICE)
    assert response.status_code == 200
    assert response.json()["commands_registered"] is True
    assert bot.sent("set_my_commands") == [{"commands": BOT_COMMANDS}]
    # The menu is set only after the webhook is registered.
    methods = [call.method for call in bot.calls]
    assert methods.index("set_webhook") < methods.index("set_my_commands")


async def test_register_command_menu_failure_is_best_effort(
    client_for: ClientFactory, bot: FakeBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture = structlog.testing.CapturingLogger()
    monkeypatch.setattr(router_module, "logger", structlog.wrap_logger(capture, processors=[]))
    bot.fail("set_my_commands", TelegramBadRequestError(f"bad {TOKEN}", error_code=400))
    async with client_for(**CONFIGURED) as c:
        response = await c.post(f"{BASE}/webhook/register", headers=ALICE)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "registered": True,
        "url": HOOK_URL,
        "commands_registered": False,
    }
    warnings = [
        call.kwargs
        for call in capture.calls
        if call.method_name == "warning"
        and call.kwargs.get("event") == "telegram_set_commands_failed"
    ]
    assert warnings == [
        {"event": "telegram_set_commands_failed", "error_type": "TelegramBadRequestError"}
    ]
    assert_no_secrets(response.text)
    assert TOKEN not in str(capture.calls)


async def test_register_set_webhook_failure_skips_command_menu(
    client_for: ClientFactory, bot: FakeBot
) -> None:
    bot.fail("set_webhook", TelegramAuthError("nope", error_code=401))
    async with client_for(**CONFIGURED) as c:
        response = await c.post(f"{BASE}/webhook/register", headers=ALICE)
    assert response.status_code == 502
    assert bot.sent("set_my_commands") == []


def test_bot_commands_are_valid() -> None:
    names = [name for name, _ in BOT_COMMANDS]
    assert len(names) == len(set(names))
    for name, description in BOT_COMMANDS:
        assert re.fullmatch(r"[a-z0-9_]{1,32}", name)
        assert 3 <= len(description) <= 256


async def test_register_telegram_error_is_safe(client_for: ClientFactory, bot: FakeBot) -> None:
    bot.fail("set_webhook", TelegramAuthError(f"bad token {TOKEN} {SECRET}", error_code=401))
    async with client_for(**CONFIGURED) as c:
        response = await c.post(f"{BASE}/webhook/register", headers=ALICE)
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "telegram_api_error"
    assert_no_secrets(response.text)


async def test_not_configured_error_maps_to_503(client_for: ClientFactory, bot: FakeBot) -> None:
    bot.fail("delete_webhook", TelegramNotConfiguredError("no token"))
    async with client_for() as c:
        response = await c.delete(f"{BASE}/webhook", headers=ALICE)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "telegram_not_configured"


async def test_delete_webhook(client_for: ClientFactory, bot: FakeBot) -> None:
    async with client_for(**CONFIGURED) as c:
        response = await c.delete(f"{BASE}/webhook", headers=ALICE)
    assert response.status_code == 200
    assert response.json() == {"deleted": True}
    assert bot.sent("delete_webhook") == [{"drop_pending_updates": False}]


# --- webhook status ------------------------------------------------------------------------


async def test_webhook_status_before_and_after_register(
    client_for: ClientFactory, bot: FakeBot
) -> None:
    async with client_for(**CONFIGURED) as c:
        before = (await c.get(f"{BASE}/webhook/status", headers=ALICE)).json()
        await c.post(f"{BASE}/webhook/register", headers=ALICE)
        after = (await c.get(f"{BASE}/webhook/status", headers=ALICE)).json()
    assert before == {
        "configured_url": HOOK_URL,
        "registered_url": None,
        "matches": False,
        "pending_update_count": 0,
        "last_error_at": None,
        "last_error_message": None,
    }
    assert after["registered_url"] == HOOK_URL and after["matches"] is True


async def test_webhook_status_redacts_last_error(
    client_for: ClientFactory, bot: FakeBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.telegram.api import WebhookInfo

    async def info() -> WebhookInfo:
        return WebhookInfo(
            url=HOOK_URL,
            pending_update_count=3,
            last_error_date=1_766_400_000,
            last_error_message=f"Wrong response from {TOKEN} secret={SECRET} 777777:{'x' * 35}",
            max_connections=40,
            allowed_updates=["message"],
        )

    monkeypatch.setattr(bot, "get_webhook_info", info)
    async with client_for(**CONFIGURED) as c:
        response = await c.get(f"{BASE}/webhook/status", headers=ALICE)
    body = response.json()
    assert body["pending_update_count"] == 3
    assert body["last_error_at"].startswith("2025-12-22T")
    assert "[REDACTED]" in body["last_error_message"]
    assert "x" * 35 not in body["last_error_message"]
    assert_no_secrets(response.text)


async def test_webhook_status_without_configured_url(client_for: ClientFactory) -> None:
    async with client_for(telegram_bot_token=TOKEN) as c:
        body = (await c.get(f"{BASE}/webhook/status", headers=ALICE)).json()
    assert body["configured_url"] is None and body["matches"] is False

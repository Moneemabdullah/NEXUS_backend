"""Phase 4 production gaps: the app imports and serves unrelated routes with no Telegram
configuration at all, using the REAL TelegramClient dependency (no FakeBot override), so a
missing token can never turn into a network call or a 500.
"""

import os
import subprocess
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.database.session as session_module
from app.models import Notification, NotificationStatus, TelegramAccount, User
from tests.fakes import ALICE, FakeProvider, api_client, build_api, call, full_registry, text
from tests.fakes import tool_calls as tool_step
from tests.telegram_fakes import OWNER_TG_ID, message_update

Factory = async_sessionmaker[AsyncSession]
REPO = Path(__file__).resolve().parent.parent
TELEGRAM_ENV = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_WEBHOOK_SECRET", "TELEGRAM_WEBHOOK_URL")


def test_app_module_imports_without_telegram_credentials(tmp_path: Path) -> None:
    """``import app.main`` (what Vercel runs) with no Telegram env and no .env file."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TELEGRAM_", "GROQ_"))}
    for var in ("DATABASE_URL", "DIRECT_URL", "API_AUTH_SECRET", "OWNER_EMAIL", "VERCEL"):
        env.pop(var, None)
    env["PYTHONPATH"] = str(REPO)
    env["ENVIRONMENT"] = "production"
    script = (
        "import asyncio, httpx\n"
        "import app.main as m\n"
        "async def main():\n"
        "    t = httpx.ASGITransport(app=m.app)\n"
        "    async with httpx.AsyncClient(transport=t, base_url='http://testserver') as c:\n"
        "        assert (await c.get('/health')).status_code == 200\n"
        "        r = await c.post('/api/v1/webhooks/telegram', json={'update_id': 1},\n"
        "                         headers={'X-Telegram-Bot-Api-Secret-Token': 'x' * 40})\n"
        "        assert r.status_code == 503, r.text\n"
        "asyncio.run(main())\n"
        "print('ok')\n"
    )
    # cwd is an empty temp dir, so pydantic-settings finds no .env to load.
    result = subprocess.run(  # noqa: S603  (fixed argv, no shell)
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip().splitlines()[-1] == "ok"


@pytest.fixture
async def factory(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Factory]:
    for var in TELEGRAM_ENV:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(
        session_module, "get_session_factory", lambda settings=None: session_factory
    )
    yield session_factory


def _no_network(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Any outbound httpx request fails the test (the real TelegramClient must not call out)."""
    attempts: list[str] = []

    async def refuse(self: httpx.AsyncClient, request: httpx.Request, **_: object) -> None:
        attempts.append(str(request.url.host))
        raise AssertionError("unexpected outbound HTTP request")

    original = httpx.AsyncClient.send

    async def guarded(
        self: httpx.AsyncClient, request: httpx.Request, **kwargs: object
    ) -> httpx.Response:
        if request.url.host == "testserver":
            return await original(self, request, **kwargs)  # type: ignore[arg-type]
        await refuse(self, request)
        raise AssertionError("unreachable")

    monkeypatch.setattr(httpx.AsyncClient, "send", guarded)
    return attempts


async def test_unrelated_routes_work_without_any_telegram_config(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts = _no_network(monkeypatch)
    provider = FakeProvider(
        [
            text("plain answer"),
            tool_step(call("send_note", {"text": "hi"})),
            text("Waiting for approval."),
        ]
    )
    application = build_api(provider=provider, registry=full_registry())
    assert application.state is not None
    async with api_client(application) as client:
        assert (await client.get("/health")).status_code == 200

        plain = await client.post("/api/v1/conversations", json={"message": "hello"}, headers=ALICE)
        assert plain.status_code == 201, plain.text

        # A turn that creates an approval runs notify_pending_approvals with the real,
        # unconfigured TelegramClient: it must be skipped silently.
        pending = await client.post(
            "/api/v1/conversations", json={"message": "send a note"}, headers=ALICE
        )
        assert pending.status_code == 201, pending.text
        assert len(pending.json()["turn"]["pending_approval_ids"]) == 1

        assert (await client.get("/api/v1/approvals", headers=ALICE)).status_code == 200
        assert (await client.get("/api/v1/notifications", headers=ALICE)).status_code == 200

        status = await client.get("/api/v1/integrations/telegram/status", headers=ALICE)
        assert status.status_code == 200, status.text

        code = await client.post("/api/v1/integrations/telegram/link-code", headers=ALICE)
        assert code.status_code == 201, code.text
        assert code.json()["deep_link"] is None

        # The webhook refuses everything while unconfigured; it does not crash.
        hook = await client.post(
            "/api/v1/webhooks/telegram",
            json=message_update(1, "hi"),
            headers={"X-Telegram-Bot-Api-Secret-Token": "x" * 40},
        )
        assert hook.status_code == 503
        assert hook.json()["error"]["code"] == "webhook_not_configured"

    assert attempts == []


async def test_test_notification_without_bot_token_fails_cleanly(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Linked account but TELEGRAM_BOT_TOKEN unset: a recorded FAILED notification, not a 500."""
    attempts = _no_network(monkeypatch)
    async with factory() as s:
        user = User(email=ALICE["X-Dev-User-Email"])
        s.add(user)
        await s.flush()
        s.add(
            TelegramAccount(
                user_id=user.id,
                telegram_user_id=OWNER_TG_ID,
                telegram_chat_id=OWNER_TG_ID,
                linked_at=datetime.now(UTC),
            )
        )
        await s.commit()
    async with api_client(build_api(provider=FakeProvider())) as client:
        response = await client.post("/api/v1/notifications/test", headers=ALICE)
    assert response.status_code == 201, response.text
    assert response.json()["status"] == "failed"
    async with factory() as s:
        row = await s.scalar(select(Notification))
        assert row is not None
        assert row.status is NotificationStatus.FAILED
        assert row.error_summary is not None
        assert row.error_summary.startswith("telegram_not_configured")
    assert attempts == []

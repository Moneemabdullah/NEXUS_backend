"""HTTP: /api/v1/automation/tick authentication matrix and the owner API (SQLite)."""

from __future__ import annotations

import hmac
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import Request

import app.automation.runner as runner_module
import app.database.session as session_module
from app.api.v1.automation import get_automation_session_factory
from app.api.v1.google_sync import get_clock
from app.automation.auth import classify_trigger, execution_id, is_secret_query_name
from app.models import AutomationJob, AutomationTick, TelegramAccount, User
from app.models.enums import AutomationJobType, AutomationTrigger
from app.telegram.dependencies import get_telegram_bot
from tests.fakes import ALICE, BOB, api_client, build_api, sqlite_engine
from tests.telegram_fakes import OWNER_TG_ID, FakeBot
from tests.test_automation_runner import Recorder

Factory = async_sessionmaker[AsyncSession]
URL = "/api/v1/automation/tick"
T0 = datetime(2026, 12, 23, 2, 0, tzinfo=UTC)
CRON = "C" * 40
PINGER = "p_" * 20
API_SECRET = "a" * 40


@pytest.fixture
async def factory(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Factory]:
    engine = await sqlite_engine()
    f = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(session_module, "get_session_factory", lambda settings=None: f)
    yield f
    await engine.dispose()


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    rec = Recorder()
    monkeypatch.setattr(runner_module, "load_handler", rec.load)
    return rec


def make_app(factory: Factory, **overrides: Any) -> FastAPI:
    values: dict[str, Any] = {"cron_secret": CRON, "api_auth_secret": API_SECRET}
    values.update(overrides)
    application = build_api(**values)
    application.dependency_overrides[get_automation_session_factory] = lambda: factory
    application.dependency_overrides[get_telegram_bot] = lambda: FakeBot()
    application.dependency_overrides[get_clock] = lambda: lambda: T0
    return application


@pytest.fixture
async def client(factory: Factory, recorder: Recorder) -> AsyncIterator[httpx.AsyncClient]:
    async with api_client(make_app(factory, automation_pinger_secret=PINGER)) as c:
        yield c


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def ticks(factory: Factory) -> list[AutomationTick]:
    async with factory() as s:
        return list((await s.scalars(select(AutomationTick))).all())


# --- auth matrix ---------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_tick_with_cron_secret(
    client: httpx.AsyncClient, factory: Factory, method: str
) -> None:
    response = await client.request(method, URL, headers=bearer(CRON))
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True and body["trigger"] == "pinger"
    assert body["jobs_claimed"] == 0
    assert response.headers["cache-control"] == "no-store"
    assert len(await ticks(factory)) == 1


async def test_tick_with_pinger_secret(client: httpx.AsyncClient) -> None:
    response = await client.post(URL, headers=bearer(PINGER))
    assert response.status_code == 200 and response.json()["trigger"] == "pinger"


@pytest.mark.parametrize(
    "headers",
    [
        {},
        bearer("wrong" * 8),
        bearer(API_SECRET),  # API_AUTH_SECRET is never accepted here
        {"Authorization": f"Basic {CRON}"},
        {"Authorization": "Bearer "},
        {"Authorization": CRON},
        bearer(CRON + "x"),
        bearer(CRON[:-1]),
    ],
)
async def test_tick_rejects_bad_credentials(
    client: httpx.AsyncClient, factory: Factory, recorder: Recorder, headers: dict[str, str]
) -> None:
    response = await client.post(URL, headers=headers)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"
    assert CRON not in response.text
    assert await ticks(factory) == [] and recorder.calls == []


@pytest.mark.parametrize(
    "name",
    [
        "secret",
        "token",
        "key",
        "cron_secret",
        "auth",
        "TOKEN",
        "api_key",
        "Access_Token",
        "password",
        "bearer",
        "Authorization",
        "client_secret",
        "id_token",
        "X-Refresh-Token",
        "mySecretValue",
    ],
)
async def test_tick_rejects_secret_in_query(
    client: httpx.AsyncClient, factory: Factory, name: str
) -> None:
    # Even with the right value and a valid header: 400, nothing runs.
    response = await client.post(URL, params={name: CRON}, headers=bearer(CRON))
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "secret_in_query_not_allowed"
    assert await ticks(factory) == []


@pytest.mark.parametrize(
    ("name", "refused"),
    [
        ("job_type", False),
        ("status", False),
        ("limit", False),
        ("PASSWORD", True),
        (" bearer ", True),
        ("page_token", True),
        ("SECRET_hash", True),
    ],
)
def test_is_secret_query_name(name: str, refused: bool) -> None:
    assert is_secret_query_name(name) is refused


async def test_query_check_precedes_configuration(factory: Factory) -> None:
    async with api_client(make_app(factory, cron_secret=None)) as c:
        response = await c.get(URL, params={"secret": "x"})
    assert response.status_code == 400


@pytest.mark.parametrize("secret", [None, "", "short", "has spaces" * 5, "é" * 40])
async def test_tick_not_configured(factory: Factory, secret: str | None) -> None:
    async with api_client(make_app(factory, cron_secret=secret)) as c:
        response = await c.post(URL, headers=bearer("x" * 40))
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "automation_not_configured"
    assert await ticks(factory) == []


async def test_constant_time_compare_for_both_secrets(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[bytes, bytes]] = []
    real = hmac.compare_digest

    def spy(a: Any, b: Any) -> bool:
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(hmac, "compare_digest", spy)
    # Only CRON_SECRET configured: both comparisons still run (one against a placeholder).
    async with api_client(make_app(factory)) as c:
        assert (await c.post(URL, headers=bearer("nope" * 10))).status_code == 401
        assert len(calls) == 2
        assert all(isinstance(a, bytes) and isinstance(b, bytes) for a, b in calls)
        assert CRON.encode() in {b for _, b in calls}
        calls.clear()
        assert (await c.post(URL, headers=bearer(CRON))).status_code == 200
        assert len(calls) == 2
    calls.clear()
    async with api_client(make_app(factory, automation_pinger_secret=PINGER)) as c:
        assert (await c.post(URL, headers=bearer(PINGER))).status_code == 200
    assert {b for _, b in calls} == {CRON.encode(), PINGER.encode()}


async def test_tick_disabled(factory: Factory, recorder: Recorder) -> None:
    async with api_client(make_app(factory, automation_enabled=False)) as c:
        unauthorized = await c.post(URL)
        response = await c.post(URL, headers=bearer(CRON))
    assert unauthorized.status_code == 401  # auth first
    assert response.status_code == 200 and response.json() == {"ok": True, "disabled": True}
    assert await ticks(factory) == []


async def test_tick_rate_limited(factory: Factory, recorder: Recorder) -> None:
    async with api_client(make_app(factory, automation_max_ticks_per_minute=2)) as c:
        assert (await c.post(URL, headers=bearer(CRON))).status_code == 200
        assert (await c.post(URL, headers=bearer(CRON))).status_code == 200
        limited = await c.post(URL, headers=bearer(CRON))
    assert limited.status_code == 429
    assert limited.json()["error"]["code"] == "rate_limited"
    statuses = sorted(t.status for t in await ticks(factory))
    assert statuses == ["finished", "finished", "throttled"]


async def test_duplicate_ce_id(client: httpx.AsyncClient, factory: Factory) -> None:
    headers = {**bearer(CRON), "ce-id": "exec_123", "user-agent": "vercel-cron/1.0"}
    first = await client.post(URL, headers=headers)
    assert first.status_code == 200 and first.json()["trigger"] == "vercel_schedule"
    again = await client.post(URL, headers=headers)
    assert again.status_code == 200 and again.json() == {"ok": True, "duplicate": True}
    other = await client.post(URL, headers={**headers, "ce-id": "exec_124"})
    assert other.json().get("duplicate") is None
    rows = await ticks(factory)
    assert sorted(t.external_execution_id or "" for t in rows) == ["exec_123", "exec_124"]


async def test_vercel_cron_trigger(client: httpx.AsyncClient) -> None:
    response = await client.get(URL, headers={**bearer(CRON), "user-agent": "vercel-cron/1.0"})
    assert response.json()["trigger"] == "vercel_cron"


def _request(headers: dict[str, str]) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    return Request({"type": "http", "headers": raw, "query_string": b"", "method": "POST"})


def test_trigger_classification() -> None:
    assert classify_trigger(_request({"ce-id": "a1"})) is AutomationTrigger.VERCEL_SCHEDULE
    assert (
        classify_trigger(_request({"user-agent": "vercel-cron/1.0"}))
        is AutomationTrigger.VERCEL_CRON
    )
    assert classify_trigger(_request({"user-agent": "cron-job.org"})) is AutomationTrigger.PINGER
    assert execution_id(_request({"ce-id": "x" * 129})) is None
    assert execution_id(_request({"ce-id": "has space"})) is None
    assert execution_id(_request({"ce-id": " ok-1 "})) == "ok-1"


async def test_tick_runs_jobs_end_to_end(
    client: httpx.AsyncClient, factory: Factory, recorder: Recorder
) -> None:
    async with factory() as s:
        user = User(email="alice@example.com")
        s.add(user)
        await s.flush()
        s.add(
            TelegramAccount(
                user_id=user.id,
                telegram_user_id=OWNER_TG_ID,
                telegram_chat_id=OWNER_TG_ID,
                linked_at=T0,
            )
        )
        await s.commit()
    body = (await client.post(URL, headers=bearer(CRON))).json()
    assert body["jobs_succeeded"] == 2
    assert [r["job_type"] for r in body["runs"]] == ["reminder_dispatch", "monitor"]
    assert all("user" not in key for key in body)


# --- owner API -----------------------------------------------------------------------------


async def test_owner_api_requires_auth(client: httpx.AsyncClient) -> None:
    for method, path in (
        ("GET", "/api/v1/automation/status"),
        ("GET", "/api/v1/automation/runs"),
        ("GET", "/api/v1/automation/failures"),
        ("POST", "/api/v1/automation/jobs/monitor/run"),
    ):
        response = await client.request(method, path, headers=bearer(CRON))
        assert response.status_code == 401, path


async def test_status_reports_booleans_only(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/v1/automation/status", headers=ALICE)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["health"]["cron_secret_configured"] is True
    assert body["health"]["pinger_secret_configured"] is True
    assert CRON not in response.text and PINGER not in response.text
    assert {j["job_type"] for j in body["jobs"]} == {t.value for t in AutomationJobType}
    assert all(j["running"] is False for j in body["jobs"])


async def test_manual_run_history_and_failures(
    client: httpx.AsyncClient, factory: Factory, recorder: Recorder
) -> None:
    from tests.test_automation_runner import ok

    recorder.set(AutomationJobType.MONITOR, ok("failed", error_code="boom"))
    response = await client.post("/api/v1/automation/jobs/monitor/run", headers=ALICE)
    assert response.status_code == 200
    run = response.json()
    assert run["status"] == "failed" and run["trigger"] == "manual" and run["error_code"] == "boom"
    ok_run = await client.post("/api/v1/automation/jobs/morning_briefing/run", headers=ALICE)
    assert ok_run.json()["run_key"] == "2026-12-23"

    history = (await client.get("/api/v1/automation/runs", headers=ALICE)).json()
    assert history["total"] == 2
    filtered = (
        await client.get("/api/v1/automation/runs", params={"status": "failed"}, headers=ALICE)
    ).json()
    assert [r["job_type"] for r in filtered["items"]] == ["monitor"]
    # Isolation: Bob sees nothing.
    assert (await client.get("/api/v1/automation/runs", headers=BOB)).json()["total"] == 0

    failures = (await client.get("/api/v1/automation/failures", headers=ALICE)).json()
    assert [r["job_type"] for r in failures["recent_runs"]] == ["monitor"]
    assert failures["jobs"] == []  # manual failures do not count towards backoff

    async with factory() as s:
        await s.execute(
            update(AutomationJob)
            .where(AutomationJob.job_type == AutomationJobType.MONITOR)
            .values(consecutive_failures=5)
        )
        await s.commit()
    failing = (await client.get("/api/v1/automation/failures", headers=ALICE)).json()["jobs"]
    assert failing[0]["job_type"] == "monitor" and failing[0]["attempts_exceeded"] is True


async def test_manual_run_409_when_leased(
    client: httpx.AsyncClient, factory: Factory, recorder: Recorder
) -> None:
    await client.get("/api/v1/automation/status", headers=ALICE)
    async with factory() as s:
        await s.execute(
            update(AutomationJob)
            .where(AutomationJob.job_type == AutomationJobType.MONITOR)
            .values(lease_owner=uuid.uuid4(), lease_expires_at=T0 + timedelta(minutes=1))
        )
        await s.commit()
    response = await client.post("/api/v1/automation/jobs/monitor/run", headers=ALICE)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "job_running"
    status = (await client.get("/api/v1/automation/status", headers=ALICE)).json()
    assert {j["job_type"]: j["running"] for j in status["jobs"]}["monitor"] is True
    assert recorder.calls == []


async def test_patch_job_and_unknown_type(client: httpx.AsyncClient) -> None:
    response = await client.patch(
        "/api/v1/automation/jobs/monitor", json={"enabled": False}, headers=ALICE
    )
    assert response.status_code == 200 and response.json()["enabled"] is False
    bad = await client.patch(
        "/api/v1/automation/jobs/monitor", json={"enabled": False, "x": 1}, headers=ALICE
    )
    assert bad.status_code == 422
    unknown = await client.post("/api/v1/automation/jobs/nope/run", headers=ALICE)
    assert unknown.status_code == 422


async def test_tick_non_ascii_token_is_unauthorized(client: httpx.AsyncClient) -> None:
    headers = {"Authorization": b"Bearer " + "\xe9".encode("latin-1") * 40}
    response = await client.post(URL, headers=headers)  # type: ignore[arg-type]
    assert response.status_code == 401

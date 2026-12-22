"""HTTP API: /api/v1/conversations with a scripted provider on in-memory SQLite."""

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.database.session as session_module
from app.agent.prompts import SYSTEM_PROMPT
from app.ai.errors import LLMRateLimitError
from app.models import ActivityType, AgentActivity, AgentActivityStatus, Message, MessageRole
from app.schemas.conversations import MAX_MESSAGE_CHARS
from tests.fakes import (
    ALICE,
    BOB,
    FakeProvider,
    api_client,
    build_api,
    call,
    sqlite_engine,
    text,
    tool_calls,
)

BASE = "/api/v1/conversations"
SYSTEM_LINE = SYSTEM_PROMPT.splitlines()[0]
Factory = async_sessionmaker[AsyncSession]


@pytest.fixture
async def factory(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Factory]:
    engine = await sqlite_engine()
    f = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(session_module, "get_session_factory", lambda settings=None: f)
    yield f
    await engine.dispose()


@pytest.fixture
def provider() -> FakeProvider:
    return FakeProvider()


@pytest.fixture
async def client(factory: Factory, provider: FakeProvider) -> AsyncIterator[httpx.AsyncClient]:
    async with api_client(build_api(provider=provider)) as c:
        yield c


def assert_no_internals(response: httpx.Response) -> None:
    body = response.text
    assert SYSTEM_LINE not in body
    assert "How to work:" not in body
    assert "tool_call_id" not in body
    assert '\\"status\\": \\"ok\\"' not in body and '"result":' not in body


async def create(client: httpx.AsyncClient, headers: dict[str, str], **body: Any) -> Any:
    response = await client.post(BASE, json=body, headers=headers)
    assert response.status_code == 201, response.text
    assert_no_internals(response)
    return response.json()


# --- create / send -------------------------------------------------------------------------


async def test_create_without_message(client: httpx.AsyncClient, provider: FakeProvider) -> None:
    data = await create(client, ALICE, title="Plans")
    assert data["turn"] is None
    conv = data["conversation"]
    assert conv["title"] == "Plans" and conv["status"] == "active"
    assert conv["last_message_at"] is None
    assert set(conv) == {
        "id",
        "title",
        "status",
        "channel",
        "created_at",
        "updated_at",
        "last_message_at",
    }
    assert conv["channel"] == "api"
    assert provider.calls == []


async def test_create_with_message_runs_turn(
    client: httpx.AsyncClient, provider: FakeProvider
) -> None:
    provider.script = [tool_calls(call("list_tasks", call_id="c1")), text("No tasks yet.")]
    data = await create(client, ALICE, message="What are my tasks?")
    turn = data["turn"]
    assert data["conversation"] == turn["conversation"]
    assert turn["conversation"]["title"] == "What are my tasks?"
    assert turn["user_message"]["role"] == "user"
    assert turn["user_message"]["sequence"] == 1
    assert turn["assistant_message"] == {
        **turn["assistant_message"],
        "role": "assistant",
        "content": "No tasks yet.",
        "sequence": 4,
    }
    assert turn["state"] == "completed"
    assert turn["tool_calls"] == [
        {"name": "list_tasks", "status": "succeeded", "approval_id": None}
    ]
    assert turn["pending_approval_ids"] == []
    assert turn["usage"] == {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}
    assert turn["model"] == "fake-model"


async def test_create_with_message_and_title(
    client: httpx.AsyncClient, provider: FakeProvider
) -> None:
    provider.script = [text("hi")]
    data = await create(client, ALICE, message="hello", title="Custom")
    assert data["conversation"]["title"] == "Custom"


async def test_post_message_continues_conversation(
    client: httpx.AsyncClient, provider: FakeProvider
) -> None:
    provider.script = [text("one"), text("two")]
    conv_id = (await create(client, ALICE, message="first"))["conversation"]["id"]
    response = await client.post(
        f"{BASE}/{conv_id}/messages", json={"content": "second"}, headers=ALICE
    )
    assert response.status_code == 200, response.text
    assert_no_internals(response)
    turn = response.json()
    assert turn["user_message"]["sequence"] == 3
    assert turn["assistant_message"]["content"] == "two"
    assert turn["conversation"]["id"] == conv_id
    # The second request included the first turn's history.
    assert [m.content for m in provider.calls[1].messages[1:]] == ["first", "one", "second"]


async def test_post_message_unknown_conversation(client: httpx.AsyncClient) -> None:
    response = await client.post(
        f"{BASE}/{uuid.uuid4()}/messages", json={"content": "x"}, headers=ALICE
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


# --- reading -------------------------------------------------------------------------------


async def test_get_one_and_list_with_ordering_and_pagination(
    client: httpx.AsyncClient, provider: FakeProvider
) -> None:
    provider.script = [text("a"), text("b"), text("a again")]
    a = (await create(client, ALICE, message="conv A"))["conversation"]["id"]
    b = (await create(client, ALICE, message="conv B"))["conversation"]["id"]
    empty = (await create(client, ALICE, title="empty"))["conversation"]["id"]
    await client.post(f"{BASE}/{a}/messages", json={"content": "bump A"}, headers=ALICE)

    response = await client.get(BASE, headers=ALICE)
    assert response.status_code == 200
    page = response.json()
    assert page["total"] == 3 and page["limit"] == 20 and page["offset"] == 0
    assert [c["id"] for c in page["items"]] == [a, b, empty]

    page = (await client.get(BASE, params={"limit": 1, "offset": 1}, headers=ALICE)).json()
    assert page == {**page, "total": 3, "limit": 1, "offset": 1}
    assert [c["id"] for c in page["items"]] == [b]

    one = await client.get(f"{BASE}/{b}", headers=ALICE)
    assert one.status_code == 200 and one.json()["title"] == "conv B"

    assert (await client.get(BASE, params={"limit": 0}, headers=ALICE)).status_code == 422
    assert (await client.get(BASE, params={"limit": 101}, headers=ALICE)).status_code == 422
    assert (await client.get(BASE, params={"offset": -1}, headers=ALICE)).status_code == 422


async def test_messages_only_visible_text_in_order(
    client: httpx.AsyncClient, provider: FakeProvider, factory: Factory
) -> None:
    provider.script = [
        tool_calls(call("create_task", {"title": "Secret-ish tool arg"}, call_id="c1")),
        text("Created your task."),
        tool_calls(call("list_tasks", call_id="c2"), content="Let me check."),
        text("You have one task."),
    ]
    conv_id = (await create(client, ALICE, message="add a task"))["conversation"]["id"]
    await client.post(f"{BASE}/{conv_id}/messages", json={"content": "list them"}, headers=ALICE)

    async with factory() as s:
        stored = (await s.scalars(select(Message).order_by(Message.sequence))).all()
    assert [m.role for m in stored].count(MessageRole.TOOL) == 2
    assert len(stored) == 8

    response = await client.get(f"{BASE}/{conv_id}/messages", headers=ALICE)
    assert response.status_code == 200
    assert_no_internals(response)
    assert "Secret-ish tool arg" not in response.text
    page = response.json()
    items = page["items"]
    assert page["total"] == 5
    assert [(m["role"], m["content"]) for m in items] == [
        ("user", "add a task"),
        ("assistant", "Created your task."),
        ("user", "list them"),
        ("assistant", "Let me check."),
        ("assistant", "You have one task."),
    ]
    sequences = [m["sequence"] for m in items]
    assert sequences == sorted(sequences)
    assert set(items[0]) == {"id", "conversation_id", "sequence", "role", "content", "created_at"}

    page2 = (
        await client.get(
            f"{BASE}/{conv_id}/messages", params={"limit": 2, "offset": 2}, headers=ALICE
        )
    ).json()
    assert page2["total"] == 5
    assert [m["content"] for m in page2["items"]] == ["list them", "Let me check."]


async def test_no_response_ever_exposes_system_prompt_or_tool_payloads(
    client: httpx.AsyncClient, provider: FakeProvider
) -> None:
    provider.script = [tool_calls(call("get_user_profile", call_id="cx")), text("You're Alice.")]
    data = await create(client, ALICE, message="who am I")
    conv_id = data["conversation"]["id"]
    responses = [
        await client.get(BASE, headers=ALICE),
        await client.get(f"{BASE}/{conv_id}", headers=ALICE),
        await client.get(f"{BASE}/{conv_id}/messages", headers=ALICE),
    ]
    for response in responses:
        assert response.status_code == 200
        assert_no_internals(response)
        assert "alice@example.com" not in response.text  # tool result contents stay internal
    # The model DID receive the system prompt and the tool payload.
    sent = provider.calls[1].messages
    assert (sent[0].content or "").startswith(SYSTEM_LINE)
    assert json.loads(sent[-1].content or "")["result"]["email"] == "alice@example.com"


# --- validation ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"content": ""},
        {"content": "   \n\t "},
        {"content": "hi", "role": "system"},
        {"content": "x" * (MAX_MESSAGE_CHARS + 1)},
        {},
        {"content": 5},
    ],
)
async def test_message_body_validation(
    client: httpx.AsyncClient, provider: FakeProvider, body: dict[str, Any]
) -> None:
    conv_id = (await create(client, ALICE))["conversation"]["id"]
    response = await client.post(f"{BASE}/{conv_id}/messages", json=body, headers=ALICE)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert provider.calls == []


@pytest.mark.parametrize(
    "body",
    [
        {"message": "   "},
        {"message": ""},
        {"message": "x" * (MAX_MESSAGE_CHARS + 1)},
        {"title": "x" * 201},
        {"title": "ok", "role": "system"},
        {"message": "hi", "user_id": str(uuid.uuid4())},
    ],
)
async def test_create_body_validation(
    client: httpx.AsyncClient, provider: FakeProvider, body: dict[str, Any]
) -> None:
    response = await client.post(BASE, json=body, headers=ALICE)
    assert response.status_code == 422
    assert provider.calls == []


async def test_max_length_message_accepted(
    client: httpx.AsyncClient, provider: FakeProvider
) -> None:
    provider.script = [text("long one")]
    data = await create(client, ALICE, message="x" * MAX_MESSAGE_CHARS)
    assert data["turn"]["user_message"]["content"] == "x" * MAX_MESSAGE_CHARS
    assert len(data["conversation"]["title"]) <= 80


# --- auth and isolation --------------------------------------------------------------------


async def test_every_endpoint_requires_auth(client: httpx.AsyncClient) -> None:
    some = uuid.uuid4()
    requests = [
        ("POST", BASE, {"message": "hi"}),
        ("GET", BASE, None),
        ("GET", f"{BASE}/{some}", None),
        ("GET", f"{BASE}/{some}/messages", None),
        ("POST", f"{BASE}/{some}/messages", {"content": "hi"}),
    ]
    for method, url, body in requests:
        for headers in ({}, {"X-Dev-User-Email": "not-an-email"}, {"Authorization": "Bearer x"}):
            response = await client.request(method, url, json=body, headers=headers)
            assert response.status_code == 401, (method, url, headers)
            assert response.json()["error"]["code"] == "unauthorized"


async def test_dev_header_ignored_when_dev_auth_disabled(factory: Factory) -> None:
    async with api_client(build_api(provider=FakeProvider(), dev_auth_enabled=False)) as c:
        response = await c.get(BASE, headers=ALICE)
    assert response.status_code == 401


async def test_users_are_isolated(client: httpx.AsyncClient, provider: FakeProvider) -> None:
    provider.script = [text("for alice")]
    conv_id = (await create(client, ALICE, message="alice private"))["conversation"]["id"]

    for method, url, body in [
        ("GET", f"{BASE}/{conv_id}", None),
        ("GET", f"{BASE}/{conv_id}/messages", None),
        ("POST", f"{BASE}/{conv_id}/messages", {"content": "let me in"}),
    ]:
        response = await client.request(method, url, json=body, headers=BOB)
        assert response.status_code == 404, (method, url)
        assert "alice private" not in response.text
    listing = (await client.get(BASE, headers=BOB)).json()
    assert listing["items"] == [] and listing["total"] == 0
    assert len(provider.calls) == 1  # Bob's message never reached the model


# --- provider errors -----------------------------------------------------------------------


async def test_provider_not_configured_returns_503(factory: Factory) -> None:
    async with api_client(build_api()) as c:  # real GroqProvider, no GROQ_API_KEY
        response = await c.post(BASE, json={"message": "hello"}, headers=ALICE)
        assert response.status_code == 503
        error = response.json()["error"]
        assert error["code"] == "llm_not_configured"
        assert set(error) == {"code", "message", "details", "request_id"}
        assert error["request_id"] == response.headers["X-Request-ID"]
        conv_id = error["details"]["conversation_id"]

        # The user's message is kept; creating a conversation without a message still works.
        msgs = (await c.get(f"{BASE}/{conv_id}/messages", headers=ALICE)).json()
        assert [m["content"] for m in msgs["items"]] == ["hello"]
        assert (await c.post(BASE, json={"title": "t"}, headers=ALICE)).status_code == 201


async def test_rate_limit_returns_429_with_details(
    client: httpx.AsyncClient, provider: FakeProvider, factory: Factory
) -> None:
    provider.script = [LLMRateLimitError("Too many requests.", retry_after_seconds=7)]
    response = await client.post(BASE, json={"message": "hi"}, headers=ALICE)
    assert response.status_code == 429
    error = response.json()["error"]
    assert error["code"] == "rate_limited"
    assert error["details"]["retry_after_seconds"] == 7
    conv_id = error["details"]["conversation_id"]
    async with factory() as s:
        acts = (await s.scalars(select(AgentActivity))).all()
    assert [(a.activity_type, a.status, str(a.conversation_id)) for a in acts] == [
        (ActivityType.CHAT_TURN, AgentActivityStatus.FAILED, conv_id)
    ]


async def test_turn_timeout_returns_504(factory: Factory) -> None:
    slow = FakeProvider([text("late")], delay=0.5)
    async with api_client(build_api(provider=slow, agent_turn_timeout_seconds=0.05)) as c:
        response = await c.post(BASE, json={"message": "hi"}, headers=ALICE)
    assert response.status_code == 504
    assert response.json()["error"]["code"] == "agent_timeout"


# --- PostgreSQL ----------------------------------------------------------------------------


@pytest.fixture
async def pg_factory(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Factory]:
    """Migrated throwaway database (see conftest); tables truncated afterwards."""
    from sqlalchemy import text as sql
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from app.database.base import Base

    url = request.getfixturevalue("migrated_postgres_url")
    engine = create_async_engine(url, poolclass=NullPool)
    f = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(session_module, "get_session_factory", lambda settings=None: f)
    try:
        yield f
    finally:
        tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
        async with engine.begin() as conn:
            await conn.execute(sql(f"TRUNCATE {tables} CASCADE"))
        await engine.dispose()


async def _sequences(factory: Factory, conv_id: str) -> list[int]:
    async with factory() as s:
        rows = await s.scalars(
            select(Message.sequence)
            .where(Message.conversation_id == uuid.UUID(conv_id))
            .order_by(Message.sequence)
        )
        return list(rows.all())


@pytest.mark.postgres
async def test_pg_full_turn_persists_ordered_messages_and_jsonb(pg_factory: Factory) -> None:
    from sqlalchemy import text as sql

    provider = FakeProvider(
        [
            tool_calls(
                call("create_task", {"title": "Ünïcode ✓", "priority": "high"}, call_id="c1"),
                call("list_tasks", call_id="c2"),
            ),
            text("Done."),
        ]
    )
    async with api_client(build_api(provider=provider)) as c:
        response = await c.post(BASE, json={"message": "add it"}, headers=ALICE)
        assert response.status_code == 201, response.text
        conv_id = response.json()["conversation"]["id"]
        visible = (await c.get(f"{BASE}/{conv_id}/messages", headers=ALICE)).json()
    assert [m["content"] for m in visible["items"]] == ["add it", "Done."]
    assert await _sequences(pg_factory, conv_id) == [1, 2, 3, 4, 5]

    async with pg_factory() as s:
        rows = (
            await s.execute(
                sql(
                    "SELECT sequence, role, jsonb_typeof(metadata), "
                    "metadata->'tool_calls'->0->>'name', metadata->>'tool_call_id', "
                    "token_usage->>'total_tokens' "
                    "FROM messages WHERE conversation_id = :c ORDER BY sequence"
                ),
                {"c": uuid.UUID(conv_id)},
            )
        ).all()
        assert [tuple(r) for r in rows] == [
            (1, "user", "object", None, None, None),
            (2, "assistant", "object", "create_task", None, None),
            (3, "tool", "object", None, "c1", None),
            (4, "tool", "object", None, "c2", None),
            (5, "assistant", "object", None, None, "30"),
        ]
        stored = await s.scalar(select(Message).where(Message.sequence == 2))
        assert stored is not None
        assert stored.meta["tool_calls"][0]["arguments"] == json.dumps(
            {"title": "Ünïcode ✓", "priority": "high"}
        )


@pytest.mark.postgres
async def test_pg_sequential_and_concurrent_turns_keep_sequences_unique(
    pg_factory: Factory,
) -> None:
    import asyncio

    provider = FakeProvider([text(f"a{i}") for i in range(5)], delay=0.2)
    async with api_client(build_api(provider=provider)) as c:
        conv_id = (await c.post(BASE, json={"message": "q0"}, headers=ALICE)).json()[
            "conversation"
        ]["id"]
        url = f"{BASE}/{conv_id}/messages"
        r1 = await c.post(url, json={"content": "q1"}, headers=ALICE)
        assert r1.status_code == 200
        # Two at once: the conversation row lock serialises them.
        r2, r3 = await asyncio.gather(
            c.post(url, json={"content": "q2"}, headers=ALICE),
            c.post(url, json={"content": "q3"}, headers=ALICE),
        )
    assert (r2.status_code, r3.status_code) == (200, 200), (r2.text, r3.text)
    assert await _sequences(pg_factory, conv_id) == list(range(1, 9))
    pairs = sorted(
        (t["user_message"]["sequence"], t["assistant_message"]["sequence"])
        for t in (r2.json(), r3.json())
    )
    assert pairs == [(5, 6), (7, 8)]


async def _lock_conversation(factory: Factory, conv_id: str, mode: str) -> AsyncSession:
    from sqlalchemy import text as sql

    holder = factory()
    await holder.execute(
        sql(f"SELECT id FROM conversations WHERE id = :c FOR {mode}"),  # noqa: S608
        {"c": uuid.UUID(conv_id)},
    )
    return holder


@pytest.mark.postgres
async def test_pg_locked_conversation_returns_409_busy(
    pg_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.conversations.repository as repo_module

    monkeypatch.setattr(repo_module, "LOCK_TIMEOUT", "200ms")
    provider = FakeProvider([text("first"), text("after unlock")])
    async with api_client(build_api(provider=provider)) as c:
        conv_id = (await c.post(BASE, json={"message": "hi"}, headers=ALICE)).json()[
            "conversation"
        ]["id"]
        holder = await _lock_conversation(pg_factory, conv_id, "UPDATE")
        try:
            busy = await c.post(f"{BASE}/{conv_id}/messages", json={"content": "x"}, headers=ALICE)
        finally:
            await holder.rollback()
            await holder.close()
        assert busy.status_code == 409
        assert busy.json()["error"]["code"] == "conversation_busy"
        assert len(provider.calls) == 1  # the model was never called
        ok = await c.post(f"{BASE}/{conv_id}/messages", json={"content": "y"}, headers=ALICE)
        assert ok.status_code == 200
    assert await _sequences(pg_factory, conv_id) == [1, 2, 3, 4]


@pytest.mark.postgres
async def test_pg_approve_does_not_block_on_locked_conversation(pg_factory: Factory) -> None:
    import asyncio

    from tests.fakes import full_registry

    provider = FakeProvider([tool_calls(call("send_note", {"text": "go"})), text("waiting")])
    async with api_client(build_api(provider=provider, registry=full_registry())) as c:
        turn = (await c.post(BASE, json={"message": "send"}, headers=ALICE)).json()["turn"]
        conv_id = turn["conversation"]["id"]
        (approval_id,) = turn["pending_approval_ids"]
        # Same lock a running turn holds.
        holder = await _lock_conversation(pg_factory, conv_id, "NO KEY UPDATE")
        try:
            response = await asyncio.wait_for(
                c.post(f"/api/v1/approvals/{approval_id}/approve", headers=ALICE), timeout=4
            )
        finally:
            await holder.rollback()
            await holder.close()
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "executed"


@pytest.mark.postgres
async def test_pg_activity_order_within_one_turn(pg_factory: Factory) -> None:
    # On PostgreSQL every row of a turn shares created_at (transaction start), so the
    # started_at tiebreak decides the order: newest first, the chat turn (started first) last.
    provider = FakeProvider(
        [tool_calls(call("list_tasks", call_id="c1"), call("get_current_datetime")), text("ok")]
    )
    async with api_client(build_api(provider=provider)) as c:
        await c.post(BASE, json={"message": "go"}, headers=ALICE)
        items = (await c.get("/api/v1/agent/activity", headers=ALICE)).json()["items"]
    assert [(a["activity_type"], a["tool_name"]) for a in items] == [
        ("tool_execution", "get_current_datetime"),
        ("tool_execution", "list_tasks"),
        ("chat_turn", None),
    ]

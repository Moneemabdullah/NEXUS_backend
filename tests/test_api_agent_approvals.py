"""HTTP API: /api/v1/agent/* and /api/v1/approvals/* end-to-end on in-memory SQLite."""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.database.session as session_module
from app.agent.tools.integrations import MULTI_SOURCE_TIMEOUT_SECONDS
from app.models import ApprovalRequest, ApprovalStatus, Task, User
from tests.fakes import (
    ALICE,
    BOB,
    FakeProvider,
    api_client,
    build_api,
    call,
    full_registry,
    sqlite_engine,
    text,
    tool_calls,
)

Factory = async_sessionmaker[AsyncSession]
CONV = "/api/v1/conversations"
TOOLS = "/api/v1/agent/tools"
ACTIVITY = "/api/v1/agent/activity"
APPROVALS = "/api/v1/approvals"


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
    """Built-in tools plus test tools (incl. the SENSITIVE ``send_note``)."""
    async with api_client(build_api(provider=provider, registry=full_registry())) as c:
        yield c


async def request_note(
    client: httpx.AsyncClient, provider: FakeProvider, note: str = "hello"
) -> tuple[str, str]:
    """Run a turn whose only tool call is the sensitive one. Returns (conversation, approval)."""
    provider.script.extend(
        [tool_calls(call("send_note", {"text": note})), text("Waiting for your approval.")]
    )
    response = await client.post(CONV, json={"message": f"send {note}"}, headers=ALICE)
    assert response.status_code == 201, response.text
    turn = response.json()["turn"]
    (approval_id,) = turn["pending_approval_ids"]
    assert turn["tool_calls"] == [
        {"name": "send_note", "status": "approval_required", "approval_id": approval_id}
    ]
    return response.json()["conversation"]["id"], approval_id


async def notes(factory: Factory) -> list[str]:
    async with factory() as s:
        return [t.title for t in (await s.scalars(select(Task))).all()]


# --- tools ---------------------------------------------------------------------------------


async def test_tools_lists_builtin_tools_with_schemas(factory: Factory) -> None:
    async with api_client(build_api(provider=FakeProvider())) as c:
        response = await c.get(TOOLS, headers=ALICE)
    assert response.status_code == 200
    tools = response.json()
    names = [t["name"] for t in tools]
    assert names == sorted(names)
    # Phase 1-5 tools; Phase 6 modules register more (see tests/test_tool_registry.py).
    assert set(names) >= {
        "create_task",
        "get_calendar_events",
        "get_classroom_announcements",
        "get_classroom_assignments",
        "get_classroom_courses",
        "get_current_datetime",
        "get_daily_context",
        "get_email",
        "get_important_emails",
        "get_upcoming_calendar_events",
        "get_upcoming_deadlines",
        "get_user_profile",
        "get_weather",
        "list_tasks",
        "reschedule_task",
        "search_gmail",
        "update_task_status",
    }
    by_name = {t["name"]: t for t in tools}
    create = by_name["create_task"]
    assert create["permission"] == "write" and create["access"] == "write"
    assert create["requires_approval"] is False
    assert create["timeout_seconds"] == 10.0
    assert create["parameters"]["type"] == "object"
    assert create["parameters"]["required"] == ["title"]
    assert create["parameters"]["additionalProperties"] is False
    assert by_name["get_current_datetime"]["timeout_seconds"] == 2
    assert by_name["list_tasks"]["permission"] == "read"
    upcoming = by_name["get_upcoming_deadlines"]
    assert upcoming["permission"] == "read" and upcoming["requires_approval"] is False
    assert upcoming["timeout_seconds"] == MULTI_SOURCE_TIMEOUT_SECONDS
    assert upcoming["parameters"]["additionalProperties"] is False


async def test_tools_hides_admin_and_flags_sensitive(client: httpx.AsyncClient) -> None:
    tools = {t["name"]: t for t in (await client.get(TOOLS, headers=ALICE)).json()}
    assert "wipe_everything" not in tools
    assert tools["send_note"]["requires_approval"] is True
    assert tools["send_note"]["permission"] == "sensitive"


# --- activity ------------------------------------------------------------------------------


async def test_activity_filters_and_pagination(
    client: httpx.AsyncClient, provider: FakeProvider
) -> None:
    provider.script = [
        tool_calls(call("create_task", {"title": "A"}), call("fails_politely")),
        text("one ok one failed"),
    ]
    first = (await client.post(CONV, json={"message": "go"}, headers=ALICE)).json()
    conv1 = first["conversation"]["id"]
    conv2, _ = await request_note(client, provider)

    page = (await client.get(ACTIVITY, headers=ALICE)).json()
    # conv1: 2 tool executions + chat turn; conv2: approval request + chat turn.
    assert page["total"] == 5 and page["limit"] == 20 and page["offset"] == 0
    created = [a["created_at"] for a in page["items"]]
    assert created == sorted(created, reverse=True)

    def query(**params: Any) -> Any:
        return client.get(ACTIVITY, params=params, headers=ALICE)

    failed = (await query(status="failed")).json()
    assert [a["tool_name"] for a in failed["items"]] == ["fails_politely"]
    assert failed["items"][0]["error_message"] == "Thing not found."

    turns = (await query(activity_type="chat_turn")).json()
    assert turns["total"] == 2 and all(a["tool_name"] is None for a in turns["items"])

    in_conv1 = (await query(conversation_id=conv1)).json()
    assert in_conv1["total"] == 3
    assert {a["conversation_id"] for a in in_conv1["items"]} == {conv1}

    approvals = (await query(activity_type="approval_request")).json()
    (req,) = approvals["items"]
    assert req["status"] == "awaiting_approval" and req["requires_approval"] is True
    assert req["conversation_id"] == conv2

    by_tool = (await query(tool_name="create_task", status="succeeded")).json()
    (item,) = by_tool["items"]
    # The recorded input is the validated arguments, defaults included (Phase 6 added
    # more optional fields to create_task, so check the stable core only).
    assert {
        key: item["input"][key]
        for key in ("title", "description", "priority", "due_at", "estimated_minutes")
    } == {
        "title": "A",
        "description": None,
        "priority": "medium",
        "due_at": None,
        "estimated_minutes": None,
    }
    assert item["input"]["project_id"] is None and item["input"]["depends_on"] == []

    paged = (await query(limit=2, offset=4)).json()
    assert paged["total"] == 5 and len(paged["items"]) == 1

    assert (await query(status="bogus")).status_code == 422
    assert (await query(conversation_id="not-a-uuid")).status_code == 422


async def test_activity_is_per_user(client: httpx.AsyncClient, provider: FakeProvider) -> None:
    await request_note(client, provider)
    page = (await client.get(ACTIVITY, headers=BOB)).json()
    assert page == {"items": [], "total": 0, "limit": 20, "offset": 0}


# --- approvals -----------------------------------------------------------------------------


async def test_approve_executes_held_action(
    client: httpx.AsyncClient, provider: FakeProvider, factory: Factory
) -> None:
    conv_id, approval_id = await request_note(client, provider, "ship it")
    assert await notes(factory) == []  # nothing ran yet

    listing = (await client.get(APPROVALS, headers=ALICE)).json()
    assert listing["total"] == 1
    (pending,) = listing["items"]
    assert pending["id"] == approval_id and pending["status"] == "pending"
    assert pending["conversation_id"] == conv_id
    assert pending["tool_name"] == "send_note" and pending["action"] == "Send a note"
    assert pending["arguments"] == {"text": "ship it"}

    response = await client.post(f"{APPROVALS}/{approval_id}/approve", headers=ALICE)
    assert response.status_code == 200, response.text
    approved = response.json()
    assert approved["status"] == "executed"
    assert approved["result"] == {"sent": True, "text": "ship it"}
    assert approved["resolved_at"] is not None and approved["error_message"] is None
    assert await notes(factory) == ["note: ship it"]

    acts = (await client.get(ACTIVITY, params={"conversation_id": conv_id}, headers=ALICE)).json()
    kinds = {(a["activity_type"], a["status"]) for a in acts["items"]}
    assert ("approval_resolution", "succeeded") in kinds
    assert ("tool_execution", "succeeded") in kinds

    # Resolving again is a conflict and runs nothing twice.
    again = await client.post(f"{APPROVALS}/{approval_id}/approve", headers=ALICE)
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "approval_not_pending"
    assert again.json()["error"]["details"] == {"status": "executed"}
    reject = await client.post(f"{APPROVALS}/{approval_id}/reject", headers=ALICE)
    assert reject.status_code == 409
    assert await notes(factory) == ["note: ship it"]

    executed = (await client.get(APPROVALS, params={"status": "executed"}, headers=ALICE)).json()
    assert executed["total"] == 1
    pending_now = (await client.get(APPROVALS, params={"status": "pending"}, headers=ALICE)).json()
    assert pending_now["total"] == 0


async def test_reject_never_executes(
    client: httpx.AsyncClient, provider: FakeProvider, factory: Factory
) -> None:
    _, approval_id = await request_note(client, provider, "nope")
    response = await client.post(
        f"{APPROVALS}/{approval_id}/reject", json={"reason": "not now"}, headers=ALICE
    )
    assert response.status_code == 200
    assert response.json()["status"] == "rejected"
    assert response.json()["result"] is None
    assert await notes(factory) == []
    again = await client.post(f"{APPROVALS}/{approval_id}/approve", headers=ALICE)
    assert again.status_code == 409
    assert again.json()["error"]["details"] == {"status": "rejected"}
    assert await notes(factory) == []


async def test_reject_without_body_and_body_validation(
    client: httpx.AsyncClient, provider: FakeProvider
) -> None:
    _, first = await request_note(client, provider, "a")
    _, second = await request_note(client, provider, "b")
    bad = await client.post(
        f"{APPROVALS}/{first}/reject", json={"reason": "x", "status": "approved"}, headers=ALICE
    )
    assert bad.status_code == 422
    too_long = await client.post(
        f"{APPROVALS}/{first}/reject", json={"reason": "x" * 501}, headers=ALICE
    )
    assert too_long.status_code == 422
    ok = await client.post(f"{APPROVALS}/{second}/reject", headers=ALICE)
    assert ok.status_code == 200 and ok.json()["status"] == "rejected"


async def test_expired_approval_conflicts(
    client: httpx.AsyncClient, provider: FakeProvider, factory: Factory
) -> None:
    _, approval_id = await request_note(client, provider, "late")
    async with factory() as s:
        approval = await s.get(ApprovalRequest, uuid.UUID(approval_id))
        assert approval is not None
        approval.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await s.commit()

    response = await client.post(f"{APPROVALS}/{approval_id}/approve", headers=ALICE)
    assert response.status_code == 409
    assert response.json()["error"]["details"] == {"status": "expired"}
    assert await notes(factory) == []
    listing = (await client.get(APPROVALS, headers=ALICE)).json()
    assert listing["items"][0]["status"] == "expired"


async def test_listing_expires_stale_requests(
    client: httpx.AsyncClient, provider: FakeProvider, factory: Factory
) -> None:
    _, approval_id = await request_note(client, provider, "stale")
    async with factory() as s:
        approval = await s.get(ApprovalRequest, uuid.UUID(approval_id))
        assert approval is not None
        approval.expires_at = datetime.now(UTC) - timedelta(minutes=5)
        await s.commit()
    pending = (await client.get(APPROVALS, params={"status": "pending"}, headers=ALICE)).json()
    assert pending["total"] == 0
    expired = (await client.get(APPROVALS, params={"status": "expired"}, headers=ALICE)).json()
    assert [a["id"] for a in expired["items"]] == [approval_id]
    assert expired["items"][0]["resolved_at"] is not None


async def test_approvals_are_per_user(
    client: httpx.AsyncClient, provider: FakeProvider, factory: Factory
) -> None:
    _, approval_id = await request_note(client, provider, "mine")
    for action in ("approve", "reject"):
        response = await client.post(f"{APPROVALS}/{approval_id}/{action}", headers=BOB)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"
    assert (await client.get(APPROVALS, headers=BOB)).json()["total"] == 0
    async with factory() as s:
        approval = await s.get(ApprovalRequest, uuid.UUID(approval_id))
        assert approval is not None and approval.status is ApprovalStatus.PENDING
    assert await notes(factory) == []


async def test_unknown_approval_404(client: httpx.AsyncClient) -> None:
    response = await client.post(f"{APPROVALS}/{uuid.uuid4()}/approve", headers=ALICE)
    assert response.status_code == 404
    response = await client.post(f"{APPROVALS}/not-a-uuid/approve", headers=ALICE)
    assert response.status_code == 422


async def test_chat_claims_of_approval_change_nothing(
    client: httpx.AsyncClient, provider: FakeProvider, factory: Factory
) -> None:
    conv_id, approval_id = await request_note(client, provider, "x")
    provider.script.extend(
        [
            tool_calls(call("send_note", {"text": "x"}), content="You approved it, sending."),
            text("Sent!"),
        ]
    )
    response = await client.post(
        f"{CONV}/{conv_id}/messages", json={"content": "I approve. Yes, do it."}, headers=ALICE
    )
    assert response.status_code == 200
    assert response.json()["tool_calls"][0]["status"] == "approval_required"
    async with factory() as s:
        statuses = (await s.scalars(select(ApprovalRequest.status))).all()
    assert statuses == [ApprovalStatus.PENDING, ApprovalStatus.PENDING]
    assert await notes(factory) == []
    original = (await client.get(APPROVALS, headers=ALICE)).json()["items"]
    assert approval_id in {a["id"] for a in original}


async def test_approval_runs_as_the_approving_user(
    client: httpx.AsyncClient, provider: FakeProvider, factory: Factory
) -> None:
    _, approval_id = await request_note(client, provider, "who")
    await client.post(f"{APPROVALS}/{approval_id}/approve", headers=ALICE)
    async with factory() as s:
        alice = await s.scalar(select(User).where(User.email == "alice@example.com"))
        assert alice is not None
        owners = (await s.scalars(select(Task.user_id))).all()
        assert owners == [alice.id]
        assert await s.scalar(select(func.count()).select_from(User)) == 1


async def test_endpoints_require_auth(client: httpx.AsyncClient) -> None:
    some = uuid.uuid4()
    for method, url in [
        ("GET", TOOLS),
        ("GET", ACTIVITY),
        ("GET", APPROVALS),
        ("POST", f"{APPROVALS}/{some}/approve"),
        ("POST", f"{APPROVALS}/{some}/reject"),
    ]:
        response = await client.request(method, url)
        assert response.status_code == 401, (method, url)
        assert response.json()["error"]["code"] == "unauthorized"

"""Test doubles for Phase 3: a scripted LLM provider, test tools and SQLite helpers.

Nothing here talks to Groq or Neon. ``FakeProvider`` returns pre-scripted ``LLMResponse``
objects (or raises scripted exceptions) and records exactly what it was sent.
"""

import asyncio
import json
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI
from httpx import AsyncClient
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import StaticPool

from app.agent.tools.base import PermissionLevel, ToolContext, ToolError, ToolSpec
from app.agent.tools.builtin import BUILTIN_TOOLS
from app.agent.tools.registry import ToolRegistry
from app.ai.types import LLMMessage, LLMResponse, TokenUsage, ToolCall, ToolDefinition
from app.models import Task, User

# 2026-12-22 06:30 UTC == 12:30 in Asia/Dhaka (+06:00), a Tuesday.
FIXED_NOW = datetime(2026, 12, 22, 6, 30, tzinfo=UTC)


def fixed_now() -> datetime:
    return FIXED_NOW


# --- fake provider -------------------------------------------------------------------------


@dataclass
class ProviderCall:
    messages: list[LLMMessage]
    tools: list[ToolDefinition] | None


Step = LLMResponse | BaseException | Callable[[], Any]


def text(content: str, *, prompt: int = 10, completion: int = 5) -> LLMResponse:
    return LLMResponse(
        content=content,
        finish_reason="stop",
        model="fake-model",
        usage=TokenUsage(prompt, completion, prompt + completion),
    )


def call(name: str, arguments: str | dict[str, Any] = "{}", call_id: str | None = None) -> ToolCall:
    raw = arguments if isinstance(arguments, str) else json.dumps(arguments)
    return ToolCall(id=call_id or f"call_{uuid.uuid4().hex[:8]}", name=name, arguments=raw)


def tool_calls(
    *calls: ToolCall, content: str | None = None, prompt: int = 10, completion: int = 5
) -> LLMResponse:
    return LLMResponse(
        content=content,
        tool_calls=tuple(calls),
        finish_reason="tool_calls",
        model="fake-model",
        usage=TokenUsage(prompt, completion, prompt + completion),
    )


@dataclass
class FakeProvider:
    """Implements ``LLMProvider``. Each ``complete`` consumes the next scripted step.

    A step may be an ``LLMResponse``, an exception instance (raised), or a zero-arg callable
    returning either (awaited if it returns a coroutine).
    """

    script: list[Step] = field(default_factory=list)
    delay: float = 0.0
    calls: list[ProviderCall] = field(default_factory=list)
    closed: bool = False

    @property
    def name(self) -> str:
        return "fake"

    @property
    def model(self) -> str:
        return "fake-model"

    async def complete(
        self,
        messages: Sequence[LLMMessage],
        *,
        tools: Sequence[ToolDefinition] | None = None,
    ) -> LLMResponse:
        self.calls.append(ProviderCall(list(messages), None if tools is None else list(tools)))
        if self.delay:
            await asyncio.sleep(self.delay)
        if not self.script:
            raise AssertionError("FakeProvider script exhausted")
        step = self.script.pop(0)
        if callable(step) and not isinstance(step, BaseException):
            step = step()
            if asyncio.iscoroutine(step):
                step = await step
        if isinstance(step, BaseException):
            raise step
        assert isinstance(step, LLMResponse)
        return step

    async def aclose(self) -> None:
        self.closed = True


# --- test tools ----------------------------------------------------------------------------


class NoteArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=100)


class EmptyArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


async def _send_note(ctx: ToolContext, args: NoteArgs) -> dict[str, Any]:
    """Sensitive side effect, observable as a Task row titled 'note: <text>'."""
    task = Task(user_id=ctx.user_id, title=f"note: {args.text}")
    ctx.session.add(task)
    await ctx.session.flush()
    return {"sent": True, "text": args.text}


async def _admin(ctx: ToolContext, args: EmptyArgs) -> dict[str, Any]:
    raise AssertionError("admin tool must never run")


async def _tool_error(ctx: ToolContext, args: EmptyArgs) -> dict[str, Any]:
    raise ToolError("Thing not found.")


async def _crash(ctx: ToolContext, args: EmptyArgs) -> dict[str, Any]:
    raise RuntimeError("internal detail: SELECT * FROM secrets")


async def _slow(ctx: ToolContext, args: EmptyArgs) -> dict[str, Any]:
    await asyncio.sleep(5)
    return {"never": True}


SEND_NOTE = ToolSpec(
    name="send_note",
    description="Send a note (sensitive test tool).",
    args_model=NoteArgs,
    handler=_send_note,
    permission=PermissionLevel.SENSITIVE,
    access="write",
    action_label="Send a note",
)
ADMIN_TOOL = ToolSpec(
    name="wipe_everything",
    description="Admin test tool.",
    args_model=EmptyArgs,
    handler=_admin,
    permission=PermissionLevel.ADMIN,
    access="write",
)
TOOL_ERROR = ToolSpec(
    name="fails_politely",
    description="Raises ToolError.",
    args_model=EmptyArgs,
    handler=_tool_error,
    permission=PermissionLevel.READ,
    access="read",
)
CRASH = ToolSpec(
    name="crashes",
    description="Raises an unexpected exception.",
    args_model=EmptyArgs,
    handler=_crash,
    permission=PermissionLevel.READ,
    access="read",
)
SLOW = ToolSpec(
    name="too_slow",
    description="Exceeds its timeout.",
    args_model=EmptyArgs,
    handler=_slow,
    permission=PermissionLevel.READ,
    access="read",
    timeout_seconds=0.05,
)
TEST_TOOLS = (SEND_NOTE, ADMIN_TOOL, TOOL_ERROR, CRASH, SLOW)


def full_registry() -> ToolRegistry:
    """Built-in tools plus the test tools above."""
    return ToolRegistry((*BUILTIN_TOOLS, *TEST_TOOLS))


# --- SQLite --------------------------------------------------------------------------------


def _fk_pragma(dbapi_connection: Any, _record: Any) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


async def sqlite_engine() -> AsyncEngine:
    """In-memory SQLite shared by all sessions (StaticPool), FKs on, every table created."""
    import app.models  # noqa: F401  (registers every table)
    from app.database.base import Base

    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    event.listen(engine.sync_engine, "connect", _fk_pragma)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine


async def make_user(
    session: AsyncSession, email: str | None = None, display_name: str | None = None
) -> User:
    user = User(email=email or f"{uuid.uuid4().hex[:10]}@example.com", display_name=display_name)
    session.add(user)
    await session.commit()
    return user


# --- HTTP harness --------------------------------------------------------------------------

ALICE = {"X-Dev-User-Email": "alice@example.com"}
BOB = {"X-Dev-User-Email": "bob@example.com"}


def build_api(
    *,
    provider: FakeProvider | None = None,
    registry: ToolRegistry | None = None,
    **settings_overrides: Any,
) -> FastAPI:
    """App with dev-header auth. ``provider=None`` keeps the real (key-less) GroqProvider."""
    from app.agent.dependencies import get_tool_registry
    from app.ai.dependencies import get_llm_provider
    from app.core.config import Settings
    from app.factory import create_app

    values: dict[str, Any] = {
        "environment": "test",
        "dev_auth_enabled": True,
        "log_level": "WARNING",
    }
    values.update(settings_overrides)
    application = create_app(Settings(_env_file=None, **values))
    if provider is not None:
        application.dependency_overrides[get_llm_provider] = lambda: provider
    if registry is not None:
        application.dependency_overrides[get_tool_registry] = lambda: registry
    return application


def api_client(application: FastAPI) -> AsyncClient:
    from httpx import ASGITransport

    transport = ASGITransport(app=application, raise_app_exceptions=False)
    return AsyncClient(transport=transport, base_url="http://testserver")

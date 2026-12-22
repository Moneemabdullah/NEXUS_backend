"""Builds the message list sent to the LLM: system prompt, bounded history, new message.

History is trimmed to the most recent messages that fit both a message-count limit and an
estimated token budget. Trimming happens in whole turns (a user message plus everything
after it up to the next user message) so an assistant tool call is never separated from its
tool results.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from app.agent.prompts import CHANNEL_STYLE, SYSTEM_PROMPT, render_user_block
from app.ai.types import LLMMessage, ToolCall
from app.models import Message, MessageRole

_CHARS_PER_TOKEN = 4
_MESSAGE_OVERHEAD_TOKENS = 4


def estimate_tokens(message: LLMMessage) -> int:
    chars = len(message.content or "")
    chars += sum(len(c.name) + len(c.arguments) for c in message.tool_calls)
    return chars // _CHARS_PER_TOKEN + _MESSAGE_OVERHEAD_TOKENS


def message_to_llm(message: Message) -> LLMMessage | None:
    """Convert a stored message. System messages are never replayed from storage."""
    meta = message.meta or {}
    if message.role is MessageRole.USER:
        return LLMMessage(role="user", content=message.content)
    if message.role is MessageRole.ASSISTANT:
        calls = tuple(
            ToolCall(id=str(c["id"]), name=str(c["name"]), arguments=str(c["arguments"]))
            for c in meta.get("tool_calls", [])
        )
        return LLMMessage(role="assistant", content=message.content or None, tool_calls=calls)
    if message.role is MessageRole.TOOL:
        return LLMMessage(
            role="tool",
            content=message.content,
            tool_call_id=str(meta.get("tool_call_id", "")),
            name=meta.get("tool_name"),
        )
    return None


def _group_turns(messages: Sequence[LLMMessage]) -> list[list[LLMMessage]]:
    turns: list[list[LLMMessage]] = []
    for m in messages:
        if m.role == "user" or not turns:
            turns.append([m])
        else:
            turns[-1].append(m)
    # A leading group that doesn't start with a user message is an orphaned tail: drop it.
    return [t for t in turns if t[0].role == "user"]


def trim_history(
    history: Sequence[LLMMessage], *, max_messages: int, max_tokens: int
) -> list[LLMMessage]:
    kept: list[list[LLMMessage]] = []
    count = tokens = 0
    for turn in reversed(_group_turns(history)):
        turn_tokens = sum(estimate_tokens(m) for m in turn)
        if count + len(turn) > max_messages or tokens + turn_tokens > max_tokens:
            break
        kept.append(turn)
        count += len(turn)
        tokens += turn_tokens
    return [m for turn in reversed(kept) for m in turn]


@dataclass(frozen=True)
class UserContext:
    display_name: str | None
    timezone: str
    has_profile: bool
    channel: str = "api"


def build_system_prompt(user: UserContext, now: datetime) -> str:
    local = now.astimezone(ZoneInfo(user.timezone))
    prompt = SYSTEM_PROMPT.format(
        now_local=local.isoformat(timespec="minutes"),
        weekday=local.strftime("%A"),
        timezone=user.timezone,
        user_block=render_user_block(user.display_name, user.has_profile),
    ).strip()
    style = CHANNEL_STYLE.get(user.channel)
    return f"{prompt}\n\n{style}" if style else prompt


def build_context(
    *,
    user: UserContext,
    history: Sequence[Message],
    user_message: str,
    now: datetime,
    max_history_messages: int,
    max_history_tokens: int,
) -> list[LLMMessage]:
    converted = [m for m in (message_to_llm(h) for h in history) if m is not None]
    trimmed = trim_history(
        converted, max_messages=max_history_messages, max_tokens=max_history_tokens
    )
    return [
        LLMMessage(role="system", content=build_system_prompt(user, now)),
        *trimmed,
        LLMMessage(role="user", content=user_message),
    ]

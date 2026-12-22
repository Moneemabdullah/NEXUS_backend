"""Normalized, provider-independent LLM data types."""

from dataclasses import dataclass, field
from typing import Any, Literal

Role = Literal["system", "user", "assistant", "tool"]


@dataclass(frozen=True)
class ToolCall:
    """A tool invocation requested by the model. ``arguments`` is the raw JSON string."""

    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class LLMMessage:
    role: Role
    content: str | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    # For role="tool": which call this result answers, and the tool name.
    tool_call_id: str | None = None
    name: str | None = None


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    # JSON Schema of the arguments object.
    parameters: dict[str, Any]


@dataclass(frozen=True)
class TokenUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0

    def __add__(self, other: "TokenUsage") -> "TokenUsage":
        return TokenUsage(
            self.prompt_tokens + other.prompt_tokens,
            self.completion_tokens + other.completion_tokens,
            self.total_tokens + other.total_tokens,
        )


@dataclass(frozen=True)
class LLMResponse:
    content: str | None
    tool_calls: tuple[ToolCall, ...] = ()
    finish_reason: str | None = None
    model: str = ""
    usage: TokenUsage = field(default_factory=TokenUsage)


# --- structured extraction (Phase 6 documents) ----------------------------------------------


@dataclass(frozen=True)
class TextPart:
    """Plain text sent to a structured extraction call (e.g. a PDF text layer)."""

    text: str


@dataclass(frozen=True)
class ImagePart:
    """An image sent inline (base64) to a vision model. ``data`` holds the encoded bytes,
    already downscaled; it is never a URL (a Telegram file URL contains the bot token)."""

    data: bytes
    mime_type: str = "image/jpeg"


ContentPart = TextPart | ImagePart


@dataclass(frozen=True)
class OutputSchema:
    """A JSON Schema the model's answer must follow. ``schema`` must be strict-compatible
    (every property required, ``additionalProperties: false``) so it can be sent as
    ``json_schema`` with ``strict: true`` where the model supports it."""

    name: str
    schema: dict[str, Any]


@dataclass(frozen=True)
class StructuredResult:
    """The parsed JSON object the model returned (not yet validated by the caller)."""

    data: dict[str, Any]
    model: str
    usage: TokenUsage = field(default_factory=TokenUsage)

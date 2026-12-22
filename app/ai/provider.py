"""The interface the orchestrator depends on. Providers translate to and from their own SDKs."""

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from app.ai.types import LLMMessage, LLMResponse, ToolDefinition


@runtime_checkable
class LLMProvider(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def model(self) -> str: ...

    async def complete(
        self,
        messages: Sequence[LLMMessage],
        *,
        tools: Sequence[ToolDefinition] | None = None,
    ) -> LLMResponse:
        """Return the model's next message. Raises an ``LLMError`` subclass on failure."""
        ...

    async def aclose(self) -> None:
        """Release network resources. Safe to call more than once."""
        ...

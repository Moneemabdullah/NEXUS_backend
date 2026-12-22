"""Single-shot structured extraction: one tool-less model call that returns one JSON object.

This is not a conversational engine. It has no tools, no history and no memory: the caller
sends a fixed system prompt and the untrusted content (text and/or images) and gets back a
JSON object that it validates itself. ``GroqProvider`` implements ``StructuredExtractor``.
"""

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from app.ai.errors import LLMError
from app.ai.types import ContentPart, OutputSchema, StructuredResult


class ExtractionOutputError(LLMError):
    """The model's answer was not a JSON object (after the provider's one retry)."""

    status_code = 502
    code = "extraction_invalid"


class VisionNotSupportedError(LLMError):
    """Images were sent but no vision model is configured."""

    status_code = 422
    code = "vision_unavailable"


# Groq allows at most this many images in one request.
MAX_IMAGES_PER_REQUEST = 3


@runtime_checkable
class StructuredExtractor(Protocol):
    async def extract(
        self,
        parts: Sequence[ContentPart],
        schema: OutputSchema,
        model: str,
        *,
        system_prompt: str,
        max_tokens: int = 8192,
    ) -> StructuredResult:
        """Return the JSON object the model produced for ``parts``.

        Raises ``ExtractionOutputError`` when the answer is not a JSON object (one retry is
        made first), ``VisionNotSupportedError`` for images without a model, or another
        ``LLMError`` subclass for provider failures.
        """
        ...

    async def aclose(self) -> None: ...

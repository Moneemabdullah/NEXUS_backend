"""Provider-independent LLM errors.

They subclass ``AppError`` so the Phase 1 handlers render them in the standard envelope.
Messages are fixed strings: provider error text is never forwarded to clients because it
can contain request details.
"""

from app.core.errors import AppError


class LLMError(AppError):
    status_code = 502
    code = "llm_error"


class LLMNotConfiguredError(LLMError):
    status_code = 503
    code = "llm_not_configured"


class LLMAuthenticationError(LLMError):
    status_code = 503
    code = "llm_unavailable"


class LLMRateLimitError(LLMError):
    status_code = 429
    code = "rate_limited"

    def __init__(self, message: str, *, retry_after_seconds: float | None = None) -> None:
        super().__init__(message, details={"retry_after_seconds": retry_after_seconds})
        self.retry_after_seconds = retry_after_seconds


class LLMInvalidRequestError(LLMError):
    status_code = 502
    code = "llm_invalid_request"

    def __init__(self, message: str, *, provider_code: str | None = None) -> None:
        super().__init__(message)
        self.provider_code = provider_code


class LLMTimeoutError(LLMError):
    status_code = 504
    code = "llm_timeout"


class LLMProviderError(LLMError):
    status_code = 502
    code = "llm_provider_error"

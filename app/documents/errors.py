"""Document pipeline errors. Messages are fixed, user-facing strings; they never contain
document content, file paths or URLs."""

from app.core.errors import AppError


class DocumentError(AppError):
    """A document could not be imported. ``code`` is a stable machine-readable reason that
    is also stored as ``document_imports.error_code`` when a row exists."""

    status_code = 422

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def too_large(max_bytes: int) -> DocumentError:
    return DocumentError(
        "too_large", f"That file is too large. The limit is {max_bytes // (1024 * 1024)} MB."
    )


def rate_limited(per_hour: int) -> DocumentError:
    error = DocumentError(
        "rate_limited", f"You can send at most {per_hour} documents per hour. Try again later."
    )
    error.status_code = 429
    return error


UNSUPPORTED_TYPE = (
    "unsupported_type",
    "I can read PDFs, photos (JPEG, PNG, WEBP) and plain-text files only.",
)

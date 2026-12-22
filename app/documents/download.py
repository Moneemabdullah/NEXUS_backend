"""Downloading a Telegram file with a hard size cap.

The protocol below is what the Telegram client (``BotApi``, WS11) implements:

* ``get_file(file_id)`` calls ``getFile`` and returns an object with ``file_path`` and
  ``file_size`` (either may be None);
* ``download_file(file_path, *, max_bytes)`` streams
  ``<TELEGRAM_API_BASE_URL>/file/bot<token>/<file_path>`` and raises once more than
  ``max_bytes`` arrive. The URL contains the bot token: it is never logged or returned.

Both raise a ``TelegramError`` subclass on failure; this module maps any failure to
``DocumentError("download_failed")`` without echoing it.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

from app.core.logging import get_logger
from app.documents.errors import DocumentError, too_large
from app.telegram.api import TelegramFileTooLargeError

logger = get_logger(__name__)


class TelegramFileInfo(Protocol):
    @property
    def file_path(self) -> str | None: ...

    @property
    def file_size(self) -> int | None: ...


class FileDownloader(Protocol):
    async def get_file(self, file_id: str) -> TelegramFileInfo: ...

    async def download_file(self, file_path: str, *, max_bytes: int) -> bytes: ...


class PhotoSizeLike(Protocol):
    @property
    def file_id(self) -> str: ...

    @property
    def file_size(self) -> int | None: ...

    @property
    def width(self) -> int: ...

    @property
    def height(self) -> int: ...


@dataclass(frozen=True)
class IncomingFile:
    """A file the user sent, as described by Telegram (all declared values untrusted)."""

    file_id: str
    kind: Literal["document", "photo"]
    file_unique_id: str | None = None
    file_name: str | None = None
    declared_size: int | None = None


def pick_photo[P: PhotoSizeLike](sizes: Sequence[P], max_bytes: int) -> P | None:
    """The largest photo size whose declared size fits ``max_bytes`` (unknown sizes count
    as fitting: the download is capped anyway)."""
    fitting = [s for s in sizes if s.file_size is None or s.file_size <= max_bytes]
    if not fitting:
        return None
    return max(fitting, key=lambda s: (s.width * s.height, s.file_size or 0))


def check_declared_size(declared: int | None, max_bytes: int) -> None:
    """Refuse before downloading when Telegram already says the file is too large."""
    if declared is not None and declared > max_bytes:
        raise too_large(max_bytes)


async def download(bot: FileDownloader, file: IncomingFile, *, max_bytes: int) -> bytes:
    """The file's bytes, at most ``max_bytes``. Raises ``DocumentError``."""
    check_declared_size(file.declared_size, max_bytes)
    try:
        info = await bot.get_file(file.file_id)
    except Exception as exc:
        logger.warning("document_get_file_failed", error_type=type(exc).__name__)
        raise DocumentError("download_failed", "I couldn't fetch that file.") from None
    check_declared_size(info.file_size, max_bytes)
    if not info.file_path:
        raise DocumentError("download_failed", "Telegram did not provide that file.")
    try:
        data = await bot.download_file(info.file_path, max_bytes=max_bytes)
    except DocumentError:
        raise
    except TelegramFileTooLargeError:
        raise too_large(max_bytes) from None
    except Exception as exc:
        logger.warning("document_download_failed", error_type=type(exc).__name__)
        raise DocumentError("download_failed", "I couldn't download that file.") from None
    if len(data) > max_bytes:
        raise too_large(max_bytes)
    if not data:
        raise DocumentError("empty_document", "That file is empty.")
    return data

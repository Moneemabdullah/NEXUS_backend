"""File type detection from magic bytes. The declared MIME type and file name are never
trusted: a file is what its first bytes say it is."""

import hashlib
from typing import Literal

from app.documents.errors import UNSUPPORTED_TYPE, DocumentError

SniffedType = Literal["application/pdf", "image/png", "image/jpeg", "image/webp", "text/plain"]
IMAGE_TYPES: frozenset[str] = frozenset({"image/png", "image/jpeg", "image/webp"})

_PDF = b"%PDF-"
_PNG = b"\x89PNG\r\n\x1a\n"
_JPEG = b"\xff\xd8\xff"
_UTF8_BOM = b"\xef\xbb\xbf"
# The PDF header may follow a few bytes of junk (the spec allows it within 1024 bytes).
_PDF_HEADER_WINDOW = 1024


def sniff(data: bytes) -> SniffedType:
    """The content type of ``data`` or ``DocumentError("unsupported_type")``."""
    if data.startswith(_PNG):
        return "image/png"
    if data.startswith(_JPEG):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if _PDF in data[:_PDF_HEADER_WINDOW]:
        return "application/pdf"
    if is_text(data):
        return "text/plain"
    raise DocumentError(*UNSUPPORTED_TYPE)


def is_text(data: bytes) -> bool:
    """Strict UTF-8 without NUL bytes and with almost no other control characters."""
    if not data or b"\x00" in data:
        return False
    try:
        text = data.removeprefix(_UTF8_BOM).decode("utf-8")
    except UnicodeDecodeError:
        return False
    controls = sum(1 for ch in text if ord(ch) < 32 and ch not in "\t\n\r\f")
    return controls <= max(2, len(text) // 1000)


def decode_text(data: bytes) -> str:
    return data.removeprefix(_UTF8_BOM).decode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

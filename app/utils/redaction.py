"""Scrub secrets and bound the size of data before it is logged or stored in audit records."""

import json
import re
from typing import Any

_PATTERNS = (
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"gsk_[A-Za-z0-9]{10,}"),  # Groq keys
    re.compile(r"\b(?:sk|pk|rk)_[A-Za-z0-9_-]{16,}"),
    re.compile(r"npg_[A-Za-z0-9]{8,}"),  # Neon passwords
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),  # GitHub tokens
    re.compile(r"ya29\.[A-Za-z0-9._-]{10,}"),  # Google OAuth access tokens
    re.compile(r"1//[A-Za-z0-9_-]{20,}"),  # Google OAuth refresh tokens
    re.compile(r"(?i)(postgres(?:ql)?(?:\+\w+)?://[^:/\s]+:)[^@\s]+(@)"),
)
_SENSITIVE_KEYS = re.compile(
    r"(?i)(?:^|[_\-.])(?:pass(?:word|wd|phrase)?|secret|api[_-]?key|apikey|token|"
    r"authorization|cookie|credentials?|private[_-]?key)(?:$|[_\-.])"
    r"|(?:token|secret|password|apikey|api_key)$"
)
REDACTED = "[REDACTED]"


def redact_text(text: str, *, max_length: int = 500) -> str:
    for pattern in _PATTERNS:
        if pattern.groups == 2:
            text = pattern.sub(rf"\1{REDACTED}\2", text)
        else:
            text = pattern.sub(REDACTED, text)
    if len(text) > max_length:
        text = text[: max_length - 1] + "…"
    return text


def sanitize(value: Any, *, max_string: int = 500, max_items: int = 50, depth: int = 0) -> Any:
    """Return a JSON-safe copy with secrets redacted and long strings/lists truncated."""
    if depth > 6:
        return "…"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for i, (key, item) in enumerate(value.items()):
            if i >= max_items:
                out["…"] = f"{len(value) - max_items} more"
                break
            k = str(key)
            out[k] = (
                REDACTED
                if _SENSITIVE_KEYS.search(k)
                else sanitize(item, max_string=max_string, max_items=max_items, depth=depth + 1)
            )
        return out
    if isinstance(value, list | tuple):
        items = [
            sanitize(v, max_string=max_string, max_items=max_items, depth=depth + 1)
            for v in value[:max_items]
        ]
        if len(value) > max_items:
            items.append(f"… {len(value) - max_items} more")
        return items
    if isinstance(value, str):
        return redact_text(value, max_length=max_string)
    if value is None or isinstance(value, bool | int | float):
        return value
    return redact_text(json.dumps(value, default=str), max_length=max_string)

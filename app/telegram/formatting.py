"""Safe Telegram HTML. All dynamic text goes through ``escape`` before being sent with
parse_mode=HTML; only the fixed tags below are produced by NEXUS itself."""

import html

MAX_MESSAGE_LENGTH = 4096


def escape(text: str) -> str:
    return html.escape(text, quote=False)


def bold(text: str) -> str:
    return f"<b>{escape(text)}</b>"


def italic(text: str) -> str:
    return f"<i>{escape(text)}</i>"


def code(text: str) -> str:
    return f"<code>{escape(text)}</code>"


def truncate(text: str, limit: int = MAX_MESSAGE_LENGTH) -> str:
    """Trim plain text to fit one message. Apply before escaping/wrapping when possible."""
    return text if len(text) <= limit else text[: limit - 1] + "…"

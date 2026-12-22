"""LLM markdown -> safe Telegram HTML, and splitting long HTML into message-sized chunks.

Everything is escaped first; only a small, fixed set of tags is produced by NEXUS itself
(``<b>``, ``<i>``, ``<code>``, ``<pre>``), always balanced and properly nested. Anything the
converter does not understand (links, tables, raw HTML) stays visible as escaped text.
"""

import re

from app.telegram.formatting import MAX_MESSAGE_LENGTH, escape

ALLOWED_TAGS = ("b", "i", "code", "pre")

# Code-span placeholders use NUL, which is stripped from the input beforehand.
_PLACEHOLDER = "\x00{}\x00"
_PLACEHOLDER_RE = re.compile(r"\x00(\d+)\x00")
_CODE_SPAN = re.compile(r"`([^`\n]+)`")
_BOLD_STARS = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_BOLD_UNDERSCORES = re.compile(r"(?<![\w])__(?=\S)([^<>]+?)(?<=\S)__(?![\w])")
# Italic content may not contain a tag ("<" / ">" only appear in our own tags after escaping),
# so an italic span can never straddle a bold boundary: the output stays properly nested.
_ITALIC_STAR = re.compile(r"(?<![\w*])\*(?=[^\s*])([^*<>]*?[^\s*<>])\*(?![\w*])")
_ITALIC_UNDERSCORE = re.compile(r"(?<![\w_])_(?=[^\s_])([^_<>]*?[^\s_<>])_(?![\w_])")

_FENCE = re.compile(r"^\s*```")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
_TABLE_SEPARATOR = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_TAG_RE = re.compile(r"<(/?)(b|i|code|pre)>")


def _inline(line: str, *, allow_bold: bool = True) -> str:
    spans: list[str] = []

    def stash(match: re.Match[str]) -> str:
        spans.append(f"<code>{escape(match.group(1))}</code>")
        return _PLACEHOLDER.format(len(spans) - 1)

    work = _CODE_SPAN.sub(stash, line)
    work = escape(work)
    if allow_bold:
        work = _BOLD_STARS.sub(r"<b>\1</b>", work)
        work = _BOLD_UNDERSCORES.sub(r"<b>\1</b>", work)
    else:
        work = work.replace("**", "").replace("__", "")
    work = _ITALIC_STAR.sub(r"<i>\1</i>", work)
    work = _ITALIC_UNDERSCORE.sub(r"<i>\1</i>", work)
    return _PLACEHOLDER_RE.sub(lambda m: spans[int(m.group(1))], work)


def _table_row(line: str) -> str:
    cells = [c.strip() for c in line.strip().strip("|").split("|")]
    return _inline(" · ".join(c for c in cells if c))


def render_markdown(text: str) -> str:
    """Convert a model reply to Telegram HTML. Never emits unescaped input."""
    text = _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    out: list[str] = []
    fence: list[str] | None = None
    for line in text.split("\n"):
        if fence is not None:
            if _FENCE.match(line):
                out.append("<pre>" + escape("\n".join(fence)) + "</pre>")
                fence = None
            else:
                fence.append(line)
            continue
        if _FENCE.match(line):
            fence = []
            continue
        if _TABLE_SEPARATOR.match(line) and "-" in line and "|" in line:
            continue
        if _TABLE_ROW.match(line):
            out.append(_table_row(line))
            continue
        heading = _HEADING.match(line)
        if heading:
            content = _inline(heading.group(1), allow_bold=False)
            out.append(f"<b>{content}</b>" if content else "")
            continue
        bullet = _BULLET.match(line)
        if bullet:
            out.append(f"{bullet.group(1)}• {_inline(bullet.group(2))}")
            continue
        out.append(_inline(line))
    if fence is not None:  # unclosed fence: still a code block
        out.append("<pre>" + escape("\n".join(fence)) + "</pre>")
    return "\n".join(out).strip("\n")


# --- splitting ------------------------------------------------------------------------------


def telegram_length(text: str) -> int:
    """Length as Telegram counts it (UTF-16 code units). Markup is counted too: conservative."""
    return len(text.encode("utf-16-le")) // 2


def _apply_tags(stack: list[str], piece: str) -> list[str]:
    stack = list(stack)
    for closing, tag in _TAG_RE.findall(piece):
        if not closing:
            stack.append(tag)
        elif stack and stack[-1] == tag:
            stack.pop()
    return stack


def _closers(stack: list[str]) -> str:
    return "".join(f"</{t}>" for t in reversed(stack))


def _openers(stack: list[str]) -> str:
    return "".join(f"<{t}>" for t in stack)


_ATOM = re.compile(r"<\/?(?:b|i|code|pre)>|&#?\w+;|.", re.S)


def _hard_split(line: str, budget: int) -> list[str]:
    """Split one over-long line at atom boundaries (never inside a tag or an entity)."""
    pieces: list[str] = []
    current = ""
    size = 0
    for atom in _ATOM.findall(line):
        atom_size = telegram_length(atom)
        if current and size + atom_size > budget:
            pieces.append(current)
            current, size = "", 0
        current += atom
        size += atom_size
    if current:
        pieces.append(current)
    return pieces


def split_html(html: str, limit: int = MAX_MESSAGE_LENGTH) -> list[str]:
    """Split rendered HTML into chunks of at most ``limit``, on line boundaries where
    possible. Tags open across a boundary are closed and reopened, so each chunk is valid."""
    if telegram_length(html) <= limit:
        return [html] if html.strip() else []
    reserve = 64  # room for closing/reopening tags
    budget = max(limit - reserve, 1)
    chunks: list[str] = []
    prefix = ""
    lines: list[str] = []
    stack: list[str] = []
    for line in html.split("\n"):
        pieces = [line] if telegram_length(line) <= budget else _hard_split(line, budget)
        for piece in pieces:
            new_stack = _apply_tags(stack, piece)
            candidate = prefix + "\n".join([*lines, piece]) + _closers(new_stack)
            if lines and telegram_length(candidate) > limit:
                chunks.append(prefix + "\n".join(lines) + _closers(stack))
                prefix, lines = _openers(stack), []
            lines.append(piece)
            stack = new_stack
    if lines:
        chunks.append(prefix + "\n".join(lines) + _closers(stack))
    return [c for c in chunks if _TAG_RE.sub("", c).strip()]

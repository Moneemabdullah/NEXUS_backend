"""render.py: markdown -> safe Telegram HTML, and splitting into message-sized chunks."""

import random
import re

import pytest

from app.telegram.formatting import MAX_MESSAGE_LENGTH
from app.telegram.render import render_markdown, split_html, telegram_length

_TAG = re.compile(r"<(/?)([a-z]+)>")
_ENTITY = re.compile(r"&(amp|lt|gt|quot);")


def assert_safe(html: str) -> None:
    """Only our tags, properly nested and balanced; no raw '<', '>' or bare '&'."""
    stack: list[str] = []
    for closing, tag in _TAG.findall(html):
        assert tag in ("b", "i", "code", "pre"), html
        if closing:
            assert stack and stack[-1] == tag, html
            stack.pop()
        else:
            stack.append(tag)
    assert stack == [], html
    stripped = _TAG.sub("", html)
    assert "<" not in stripped and ">" not in stripped, html
    assert "&" not in _ENTITY.sub("", stripped), html


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("**bold**", "<b>bold</b>"),
        ("*italic* and _also_", "<i>italic</i> and <i>also</i>"),
        ("`x < y`", "<code>x &lt; y</code>"),
        ("```python\nif a<b and c>d:\n    pass\n```", "<pre>if a&lt;b and c&gt;d:\n    pass</pre>"),
        ("# Heading **x**", "<b>Heading x</b>"),
        ("- one\n- two", "• one\n• two"),
        ("<script>alert(1)</script>", "&lt;script&gt;alert(1)&lt;/script&gt;"),
        ("Tom &amp; Jerry & co", "Tom &amp;amp; Jerry &amp; co"),
        ("**unclosed bold", "**unclosed bold"),
        ("**bold *nested* text**", "<b>bold <i>nested</i> text</b>"),
        ("snake_case_name", "snake_case_name"),
        ("2 * 3 * 4", "2 * 3 * 4"),
        ("| a | b |\n|---|:-:|\n| 1 | 2 |", "a · b\n1 · 2"),
        ("```\nunclosed <fence>", "<pre>unclosed &lt;fence&gt;</pre>"),
        ("**`code` inside**", "<b><code>code</code> inside</b>"),
        ("`**not bold**`", "<code>**not bold**</code>"),
        ('<a href="http://x">link</a>', '&lt;a href="http://x"&gt;link&lt;/a&gt;'),
    ],
)
def test_render_cases(source: str, expected: str) -> None:
    rendered = render_markdown(source)
    assert rendered == expected
    assert_safe(rendered)


@pytest.mark.parametrize(
    "source",
    [
        "**a *b** c*",
        "*a **b* c**",
        "__a **b__ c**",
        "***x***",
        "**<b>**",
        "`a` **`b` *c* `d`** e`",
        "\x00 0 \x00 *\x001\x00*",
        "&lt;b&gt; &#60;b&#62; &",
        "# **\n- *\n```\n**\n```\n|x|",
    ],
)
def test_tricky_inputs_stay_safe(source: str) -> None:
    assert_safe(render_markdown(source))


def test_property_random_markdown_is_always_safe() -> None:
    pieces = [
        "*", "**", "_", "__", "`", "```", "\n", " ", "#", "- ", "|", "<", ">", "&", "&amp;",
        "<b>", "</i>", "<script>", "a", "word", "x_y", "😀", "\x00", "1",
    ]  # fmt: skip
    rng = random.Random(20261222)  # noqa: S311  (deterministic fuzzing)
    for _ in range(3000):
        source = "".join(rng.choice(pieces) for _ in range(rng.randint(0, 40)))
        rendered = render_markdown(source)
        assert_safe(rendered)
        for chunk in split_html(rendered, limit=60):
            assert_safe(chunk)
            assert telegram_length(chunk) <= 60


def test_split_short_text_is_single_chunk() -> None:
    assert split_html("hello") == ["hello"]
    assert split_html("") == []
    assert split_html("  \n ") == []


def test_split_on_line_boundaries() -> None:
    lines = [f"line {i} " + "x" * 50 for i in range(200)]
    html = "\n".join(lines)
    chunks = split_html(html)
    assert len(chunks) > 1
    assert all(telegram_length(c) <= MAX_MESSAGE_LENGTH for c in chunks)
    assert "\n".join(chunks) == html  # nothing lost, splits only between lines


def test_split_reopens_tags_across_chunks() -> None:
    code = "\n".join(f"print({i})" for i in range(2000))
    html = render_markdown(f"```\n{code}\n```")
    chunks = split_html(html)
    assert len(chunks) > 1
    for chunk in chunks:
        assert chunk.startswith("<pre>") and chunk.endswith("</pre>")
        assert_safe(chunk)
        assert telegram_length(chunk) <= MAX_MESSAGE_LENGTH


def test_split_hard_splits_one_huge_line_without_breaking_entities() -> None:
    html = render_markdown("**" + "a&b<" * 3000 + "**")
    chunks = split_html(html)
    assert len(chunks) > 1
    for chunk in chunks:
        assert_safe(chunk)
        assert telegram_length(chunk) <= MAX_MESSAGE_LENGTH


def test_length_counts_utf16_units() -> None:
    assert telegram_length("😀") == 2
    chunks = split_html("😀" * 5000)
    assert all(telegram_length(c) <= MAX_MESSAGE_LENGTH for c in chunks)
    assert "".join(c.replace("\n", "") for c in chunks) == "😀" * 5000

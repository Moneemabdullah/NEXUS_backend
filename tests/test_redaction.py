"""Secret scrubbing and size bounds applied before data is logged or stored in audit rows."""

from datetime import date
from typing import Any

import pytest

from app.utils.redaction import REDACTED, redact_text, sanitize


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("Authorization: Bearer abcdefgh12345.xyz", "abcdefgh12345.xyz"),
        ("header bearer ABCDEFGHIJKLMNOP", "ABCDEFGHIJKLMNOP"),
        ("key gsk_abcdefghijklmnopqrstuvwxyz0123", "gsk_abcdefghijklmnopqrstuvwxyz0123"),
        ("password npg_AbCdEf123456 here", "npg_AbCdEf123456"),
        ("token ghp_abcdefghijklmnopqrstuvwxyz0123 end", "ghp_abcdefghijklmnopqrstuvwxyz0123"),
        ("token gho_ABCDEFGHIJKLMNOPQRSTUVWX", "gho_ABCDEFGHIJKLMNOPQRSTUVWX"),
        ("google ya29.a0AfH6SMBabcdefghijk", "ya29.a0AfH6SMBabcdefghijk"),
        ("stripe sk_live_abcdefghijklmnop1234", "sk_live_abcdefghijklmnop1234"),
    ],
)
def test_token_patterns_redacted(text: str, secret: str) -> None:
    out = redact_text(text)
    assert secret not in out
    assert REDACTED in out


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "postgresql://neondb_owner:hunter2pass@ep-x.neon.tech/neondb?sslmode=require",
            f"postgresql://neondb_owner:{REDACTED}@ep-x.neon.tech/neondb?sslmode=require",
        ),
        ("postgres://u:p4ss@localhost/db", f"postgres://u:{REDACTED}@localhost/db"),
        (
            "postgresql+psycopg://user:s3cr3t@host:5432/db",
            f"postgresql+psycopg://user:{REDACTED}@host:5432/db",
        ),
    ],
)
def test_postgres_url_password_redacted_keeping_user_and_host(url: str, expected: str) -> None:
    assert redact_text(f"connect to {url} failed") == f"connect to {expected} failed"


def test_plain_text_unchanged() -> None:
    text = "Create a task called 'bearer of news' due tomorrow"
    assert redact_text(text) == text


def test_redact_text_truncates() -> None:
    out = redact_text("x" * 1000, max_length=100)
    assert len(out) == 100
    assert out.endswith("…")
    assert redact_text("short", max_length=100) == "short"


def test_redaction_happens_before_truncation() -> None:
    secret = "gsk_" + "a" * 40
    out = redact_text("y" * 10 + " " + secret, max_length=20)
    assert "gsk_" not in out


@pytest.mark.parametrize(
    "key",
    [
        "password",
        "Password",
        "db_pass",
        "client_secret",
        "access_token",
        "api_key",
        "apiKey",
        "API-KEY",
        "Authorization",
        "cookie",
        "accessToken",
    ],
)
def test_sensitive_keys_redacted(key: str) -> None:
    assert sanitize({key: "anything", "title": "keep"}) == {key: REDACTED, "title": "keep"}


def test_nested_values_redacted() -> None:
    value = {
        "outer": {"note": "use Bearer abcdefghijklmnop", "list": ["gsk_abcdefghijklmnopqrst"]},
        "items": ({"secret": {"deep": 1}},),
    }
    out = sanitize(value)
    assert out == {
        "outer": {"note": f"use {REDACTED}", "list": [REDACTED]},
        "items": [{"secret": REDACTED}],
    }


def test_scalars_preserved() -> None:
    value: dict[str, Any] = {"n": 1, "f": 1.5, "b": True, "none": None, "s": "ok"}
    assert sanitize(value) == value


def test_non_json_values_become_strings() -> None:
    assert sanitize({"d": date(2026, 1, 1)}) == {"d": '"2026-01-01"'}


def test_string_truncation() -> None:
    out = sanitize({"s": "z" * 2000}, max_string=50)
    assert len(out["s"]) == 50


def test_list_limit() -> None:
    out = sanitize(list(range(60)), max_items=50)
    assert out[:50] == list(range(50))
    assert out[50] == "… 10 more"
    assert len(out) == 51


def test_dict_item_limit() -> None:
    out = sanitize({f"k{i}": i for i in range(55)}, max_items=50)
    assert len(out) == 51
    assert out["…"] == "5 more"
    assert "k49" in out
    assert "k50" not in out


def test_depth_limit() -> None:
    nested: dict[str, Any] = {}
    cursor = nested
    for _ in range(10):
        cursor["k"] = {}
        cursor = cursor["k"]
    out = sanitize(nested)
    depth = 0
    node: Any = out
    while isinstance(node, dict):
        node = node["k"]
        depth += 1
    assert node == "…"
    assert depth == 7


def test_sanitize_does_not_mutate_input() -> None:
    value = {"password": "x", "list": [1, 2]}
    sanitize(value)
    assert value == {"password": "x", "list": [1, 2]}


@pytest.mark.parametrize(
    "key", ["prompt_tokens", "completion_tokens", "total_tokens", "compass", "bypass_mode"]
)
def test_non_secret_keys_kept(key: str) -> None:
    assert sanitize({key: 5}) == {key: 5}

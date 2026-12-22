"""Phase 6 settings: automation secrets and limits, reminders, briefings, planning and the
document import budget."""

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from app.core.config import (
    AUTOMATION_OVERHEAD_SECONDS,
    DEFAULT_GROQ_MODEL,
    DEFAULT_GROQ_VISION_MODEL,
    DOCUMENT_HARD_MAX_BYTES,
    DOCUMENT_OVERHEAD_SECONDS,
    SYNC_REQUEST_LIMIT_SECONDS,
    Settings,
)
from tests.conftest import ISOLATED_ENV_VARS, make_settings

STRONG = "a" * 32
STRONG_2 = "B-_9" * 16  # 64 allowed characters
WEAK = "short"

PHASE6_ENV_VARS = (
    "CRON_SECRET",
    "AUTOMATION_PINGER_SECRET",
    "AUTOMATION_ENABLED",
    "AUTOMATION_TICK_BUDGET_SECONDS",
    "AUTOMATION_MAX_TICKS_PER_MINUTE",
    "AUTOMATION_MAX_JOB_ATTEMPTS",
    "AUTOMATION_RETRY_BASE_SECONDS",
    "AUTOMATION_RETRY_MAX_SECONDS",
    "AUTOMATION_OPPORTUNISTIC_BUDGET_SECONDS",
    "AUTOMATION_RUN_RETENTION_DAYS",
    "REMINDER_DEFAULT_HOUR",
    "REMINDER_MAX_LATENESS_MINUTES",
    "REMINDER_DISPATCH_BATCH",
    "MONITOR_MAX_NOTIFICATIONS_PER_RUN",
    "BRIEFING_AI_SUMMARY",
    "BRIEFING_AI_TIMEOUT_SECONDS",
    "PLANNING_MAX_TASKS",
    "DOCUMENT_MAX_UPLOADS_PER_HOUR",
    "DOCUMENT_MAX_BYTES",
    "DOCUMENT_MAX_PDF_PAGES",
    "DOCUMENT_EXTRACTION_BUDGET_SECONDS",
    "GROQ_EXTRACTION_MODEL",
    "GROQ_VISION_MODEL",
)


def test_phase6_defaults() -> None:
    s = make_settings()
    assert s.cron_secret is None and s.automation_pinger_secret is None
    assert not s.cron_secret_ok and not s.pinger_secret_ok and not s.automation_configured
    assert s.automation_enabled is True
    assert s.automation_tick_budget_seconds == 25
    assert s.automation_max_ticks_per_minute == 6
    assert s.automation_max_job_attempts == 5
    assert s.automation_retry_base_seconds == 60
    assert s.automation_retry_max_seconds == 3600
    assert s.automation_opportunistic_budget_seconds == 5
    assert s.automation_run_retention_days == 30
    assert s.reminder_default_hour == 9
    assert s.reminder_max_lateness_minutes == 720
    assert s.reminder_dispatch_batch == 25
    assert s.monitor_max_notifications_per_run == 5
    assert s.briefing_ai_summary is True
    assert s.briefing_ai_timeout_seconds == 15
    assert s.planning_max_tasks == 200
    assert s.document_max_uploads_per_hour == 10
    assert s.document_max_bytes == 8 * 1024 * 1024
    assert s.document_max_pdf_pages == 10
    assert s.document_extraction_budget_seconds == 90
    assert s.groq_extraction_model is None
    assert s.groq_extraction_model_name == DEFAULT_GROQ_MODEL
    assert s.groq_vision_model == DEFAULT_GROQ_VISION_MODEL == "qwen/qwen3.8-27b"


def test_every_phase6_variable_is_isolated_in_tests() -> None:
    assert set(PHASE6_ENV_VARS) <= set(ISOLATED_ENV_VARS)


@pytest.mark.parametrize(
    "name", ["cron_secret", "automation_pinger_secret", "groq_extraction_model"]
)
@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
def test_blank_values_become_none(name: str, blank: str) -> None:
    assert getattr(make_settings(**{name: blank}), name) is None


@pytest.mark.parametrize("name", ["CRON_SECRET", "AUTOMATION_PINGER_SECRET"])
def test_blank_env_secret_becomes_none(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv(name, "  ")
    assert getattr(make_settings(), name.lower()) is None


def test_blank_vision_model_disables_images_but_unset_uses_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert make_settings().groq_vision_model == DEFAULT_GROQ_VISION_MODEL
    monkeypatch.setenv("GROQ_VISION_MODEL", "")
    assert make_settings().groq_vision_model is None


def test_extraction_model_override() -> None:
    s = make_settings(groq_extraction_model="openai/gpt-oss-20b")
    assert s.groq_extraction_model_name == "openai/gpt-oss-20b"
    assert make_settings(groq_model="x/model").groq_extraction_model_name == "x/model"


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        (STRONG, True),
        (STRONG_2, True),
        ("a" * 256, True),
        ("a" * 31, False),  # too short
        ("a" * 257, False),  # too long
        ("a" * 31 + "!", False),  # outside the charset
        ("a" * 31 + " ", False),
        ("ä" * 32, False),
    ],
)
def test_secret_strength(value: str, ok: bool) -> None:
    s = make_settings(cron_secret=value, automation_pinger_secret=value)
    assert s.cron_secret_ok is ok
    assert s.pinger_secret_ok is ok
    assert s.automation_configured is ok


def test_either_secret_configures_automation() -> None:
    assert make_settings(cron_secret=STRONG).automation_configured
    assert make_settings(automation_pinger_secret=STRONG).automation_configured
    only_weak = make_settings(cron_secret=WEAK, automation_pinger_secret=STRONG)
    assert not only_weak.cron_secret_ok and only_weak.automation_configured


def test_secrets_are_never_rendered() -> None:
    s = make_settings(cron_secret=STRONG, automation_pinger_secret=STRONG_2)
    text = repr(s) + str(s.model_dump())
    assert STRONG not in text and STRONG_2 not in text


def test_secrets_read_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CRON_SECRET", STRONG)
    monkeypatch.setenv("AUTOMATION_PINGER_SECRET", STRONG_2)
    s = make_settings()
    assert s.cron_secret is not None and s.cron_secret.get_secret_value() == STRONG
    assert s.cron_secret_ok and s.pinger_secret_ok


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("automation_tick_budget_seconds", 4),
        ("automation_tick_budget_seconds", 241),
        ("automation_max_ticks_per_minute", 0),
        ("automation_max_job_attempts", 0),
        ("automation_retry_base_seconds", 0),
        ("automation_opportunistic_budget_seconds", -1),
        ("automation_opportunistic_budget_seconds", 31),
        ("automation_run_retention_days", 0),
        ("reminder_default_hour", -1),
        ("reminder_default_hour", 24),
        ("reminder_max_lateness_minutes", 0),
        ("reminder_dispatch_batch", 0),
        ("reminder_dispatch_batch", 201),
        ("monitor_max_notifications_per_run", 0),
        ("briefing_ai_timeout_seconds", 0),
        ("planning_max_tasks", 0),
        ("document_max_uploads_per_hour", 0),
        ("document_max_bytes", DOCUMENT_HARD_MAX_BYTES + 1),
        ("document_max_bytes", 0),
        ("document_max_pdf_pages", 0),
        ("document_max_pdf_pages", 51),
        ("document_extraction_budget_seconds", 4),
    ],
)
def test_out_of_range_values_rejected(field: str, bad: Any) -> None:
    with pytest.raises(ValidationError):
        make_settings(**{field: bad})


def test_document_cap_allows_telegram_maximum() -> None:
    assert make_settings(document_max_bytes=DOCUMENT_HARD_MAX_BYTES).document_max_bytes == (
        20 * 1024 * 1024
    )


def test_tick_budget_must_fit_request_limit() -> None:
    # 25 + 2 * 15 + 20 = 75: fine. The largest valid budget at the default API timeout:
    largest = SYNC_REQUEST_LIMIT_SECONDS - 2 * 15 - AUTOMATION_OVERHEAD_SECONDS
    assert make_settings(automation_tick_budget_seconds=largest)
    with pytest.raises(ValidationError, match="AUTOMATION_TICK_BUDGET_SECONDS"):
        make_settings(automation_tick_budget_seconds=largest + 1)
    # The Google API timeout counts twice.
    with pytest.raises(ValidationError, match="AUTOMATION_TICK_BUDGET_SECONDS"):
        make_settings(
            automation_tick_budget_seconds=210,
            google_api_timeout_seconds=30,
            google_sync_budget_seconds=60,
        )


def test_document_budget_must_fit_request_limit() -> None:
    largest = SYNC_REQUEST_LIMIT_SECONDS - 90 - DOCUMENT_OVERHEAD_SECONDS
    assert make_settings(document_extraction_budget_seconds=largest)
    with pytest.raises(ValidationError, match="DOCUMENT_EXTRACTION_BUDGET_SECONDS"):
        make_settings(document_extraction_budget_seconds=largest + 1)
    # A longer agent turn leaves less room for extraction.
    with pytest.raises(ValidationError, match="DOCUMENT_EXTRACTION_BUDGET_SECONDS"):
        make_settings(agent_turn_timeout_seconds=200)
    assert make_settings(agent_turn_timeout_seconds=200, document_extraction_budget_seconds=50)


def test_retry_max_must_not_be_below_base() -> None:
    with pytest.raises(ValidationError, match="AUTOMATION_RETRY_MAX_SECONDS"):
        make_settings(automation_retry_base_seconds=600, automation_retry_max_seconds=60)
    s = make_settings(automation_retry_base_seconds=60, automation_retry_max_seconds=60)
    assert s.automation_retry_max_seconds == 60


def test_no_default_secret_values() -> None:
    fields = Settings.model_fields
    for name in ("cron_secret", "automation_pinger_secret"):
        assert fields[name].default is None


def test_env_example_lists_phase6_variables_without_values() -> None:
    lines = (Path(__file__).resolve().parent.parent / ".env.example").read_text().splitlines()
    assignments = dict(
        line.lstrip("# ").split("=", 1) for line in lines if "=" in line and line[:1] != " "
    )
    for name in PHASE6_ENV_VARS:
        assert name in assignments, name
    assert assignments["CRON_SECRET"] == ""
    assert assignments["AUTOMATION_PINGER_SECRET"] == ""

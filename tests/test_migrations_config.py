"""Alembic configuration (no database connection is ever opened here).

Every test runs with the working directory set to tmp_path so pydantic-settings cannot find
the developer's .env (it resolves ".env" relative to the cwd), and DATABASE_URL/DIRECT_URL are
removed from the environment by the autouse fixture in conftest.
"""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.core.config import Settings
from app.database.url import DatabaseConfigError

REPO_ROOT = Path(__file__).resolve().parent.parent
ALEMBIC_INI = REPO_ROOT / "alembic.ini"


def alembic_config() -> Config:
    cfg = Config(str(ALEMBIC_INI))
    cfg.attributes["configure_logger"] = False
    return cfg


@pytest.fixture(autouse=True)
def _no_dotenv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    # Guard: if this ever fails, the tests below could reach a real database.
    settings = Settings()
    assert settings.direct_url is None
    assert settings.database_url is None


def test_script_location_resolves() -> None:
    script = ScriptDirectory.from_config(alembic_config())
    assert Path(script.dir) == REPO_ROOT / "migrations"
    assert (Path(script.dir) / "env.py").is_file()


def test_single_head_and_linear_history() -> None:
    script = ScriptDirectory.from_config(alembic_config())
    heads = script.get_heads()
    assert len(heads) == 1
    bases = script.get_bases()
    assert len(bases) == 1
    revisions = list(script.walk_revisions())
    assert revisions
    for rev in revisions:
        assert rev.module.downgrade is not None, rev.revision


def test_alembic_ini_contains_no_database_url() -> None:
    cfg = alembic_config()
    assert cfg.get_main_option("sqlalchemy.url") is None
    assert "postgresql://" not in ALEMBIC_INI.read_text()


def test_upgrade_without_direct_url_fails_with_actionable_message() -> None:
    with pytest.raises(Exception) as exc_info:
        command.upgrade(alembic_config(), "head")
    assert type(exc_info.value).__name__ == "MigrationConfigError"
    message = str(exc_info.value)
    assert "DIRECT_URL is not set" in message
    assert "pooler" in message.lower()


def test_pooled_database_url_is_never_used_for_migrations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db.example.invalid/app")
    with pytest.raises(Exception) as exc_info:
        command.upgrade(alembic_config(), "head")
    assert type(exc_info.value).__name__ == "MigrationConfigError"
    assert "DIRECT_URL" in str(exc_info.value)


def test_pooler_host_in_direct_url_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "DIRECT_URL",
        "postgresql://u:secret@ep-fake-1-pooler.us-east-2.aws.neon.invalid/app?sslmode=require",
    )
    with pytest.raises(Exception) as exc_info:
        command.upgrade(alembic_config(), "head")
    assert type(exc_info.value).__name__ == "MigrationConfigError"
    assert "-pooler" in str(exc_info.value)
    assert "secret" not in str(exc_info.value)


def test_non_postgres_direct_url_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DIRECT_URL", "mysql://u:p@host/db")
    with pytest.raises(DatabaseConfigError, match="DIRECT_URL"):
        command.upgrade(alembic_config(), "head")


def test_offline_sql_generation_with_override(capsys: pytest.CaptureFixture[str]) -> None:
    """--sql mode renders the full DDL without connecting (host does not exist)."""
    cfg = alembic_config()
    cfg.attributes["database_url"] = "postgresql://u:p@db.example.invalid/app"
    command.upgrade(cfg, "head", sql=True)
    sql = capsys.readouterr().out
    for table in ("users", "tasks", "calendar_events", "agent_activities"):
        assert f"CREATE TABLE {table}" in sql
    assert "CREATE UNIQUE INDEX uq_users_email_lower ON users (lower(email))" in sql
    assert "JSONB" in sql
    assert "TIMESTAMP WITH TIME ZONE" in sql
    assert "ON DELETE SET NULL" in sql

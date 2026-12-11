import subprocess

from sqlalchemy import create_engine, inspect

from app.core.config import get_settings

EXPECTED_TABLES = {
    "users",
    "pyrus_sources",
    "pyrus_tasks",
    "pyrus_task_sources",
    "pyrus_task_versions",
    "pyrus_comments",
    "sync_runs",
    "sync_watermarks",
    "analysis_profiles",
    "analysis_jobs",
    "analysis_results",
    "search_chunks",
    "webhook_events",
    "writeback_jobs",
    "audit_log",
    "alembic_version",
}


def test_migrations_create_all_expected_tables() -> None:
    settings = get_settings()
    engine = create_engine(settings.database_url)
    try:
        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
    finally:
        engine.dispose()
    missing = EXPECTED_TABLES - tables
    assert not missing, f"Отсутствуют таблицы после миграции: {missing}"


def test_alembic_upgrade_head_is_idempotent() -> None:
    result = subprocess.run(
        ["alembic", "upgrade", "head"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    current = subprocess.run(
        ["alembic", "current"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert current.returncode == 0
    assert "(head)" in current.stdout

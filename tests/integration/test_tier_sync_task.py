"""Этап G3, раздел G3B-14/19: tier sync — занятый источник пропускается
(не блокирует остальные), ошибка одного источника не останавливает
подволну. Тестирует app.services.sync.schedule.run_tier_sync напрямую
(та же сессия db_session, без создания отдельного SessionLocal — Celery
task в app.tasks.sync_tasks.py — тонкая обёртка над этой функцией)."""

import uuid

import httpx
import pytest
import respx
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.enums import SourceGovernanceStatus, SourceType
from app.db.models.source import PyrusSource
from app.services.sync.lock import SyncSourceLock
from app.services.sync.schedule import (
    run_raw_reconciliation_sync,
    run_tier_sync,
    sources_for_raw_reconciliation,
)

AUTH_URL = "https://accounts.pyrus.test/api/v4/auth"
API_URL = "https://api.pyrus.test"


def _settings() -> Settings:
    return Settings(
        _env_file=None, pyrus_auth_url=AUTH_URL, pyrus_login="bot@example.com",
        pyrus_security_key="secret",
    )


def _source(db: Session, domain: str) -> PyrusSource:
    form_id = uuid.uuid4().int % 1_000_000
    source = PyrusSource(
        source_type=SourceType.FORM, pyrus_source_id=str(form_id), name=f"tier-task-{form_id}",
        enabled=True, business_domain=domain, governance_status=SourceGovernanceStatus.APPROVED_ACTIVE,
    )
    db.add(source)
    db.commit()
    db.refresh(source)
    return source


async def test_locked_source_is_skipped_not_failed(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    # db_session — реальная БД под SAVEPOINT (см. conftest.py): sources_for_tier
    # без scoping увидел бы и уже синхронизированные production-источники
    # Волны 4 ("Финансы и платежи"), поэтому явно подменяем список источников
    # только тестовыми (тот же урок, что backfill_task_status_batch ранее).
    from app.services.sync import schedule as schedule_module

    source = _source(db_session, "Финансы и платежи")
    monkeypatch.setattr(schedule_module, "sources_for_tier", lambda db, tier: [source])

    lock = SyncSourceLock(source.id, owner="someone-else")
    lock.acquire()
    try:
        result = await run_tier_sync(db_session, "wave4", settings=_settings())
    finally:
        lock.release()

    assert result == {"synced": 0, "skipped": 1, "failed": 0}


async def test_empty_tier_returns_zero_counts(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.sync import schedule as schedule_module

    monkeypatch.setattr(schedule_module, "sources_for_tier", lambda db, tier: [])
    result = await run_tier_sync(db_session, "wave4", settings=_settings())
    assert result == {"synced": 0, "skipped": 0, "failed": 0}


@respx.mock
async def test_one_source_error_does_not_abort_others_in_tier(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.sync import schedule as schedule_module

    respx.post(AUTH_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "tok", "api_url": API_URL})
    )
    broken = _source(db_session, "Финансы и платежи")
    working = _source(db_session, "Финансы и платежи")
    monkeypatch.setattr(schedule_module, "sources_for_tier", lambda db, tier: [broken, working])

    respx.get(f"{API_URL}/forms/{broken.pyrus_source_id}/register").mock(
        return_value=httpx.Response(500, json={"error": "boom"})
    )
    respx.get(f"{API_URL}/forms/{working.pyrus_source_id}/register").mock(
        return_value=httpx.Response(200, json={"tasks": []})
    )

    result = await run_tier_sync(db_session, "wave4", settings=_settings())
    assert result["synced"] + result["failed"] == 2
    assert result["synced"] >= 1  # working-источник не должен пострадать из-за broken
    assert result["failed"] >= 1


def test_raw_reconciliation_includes_non_canonical_raw_sync_enabled_sources(db_session: Session) -> None:
    """Раздел 2 Этапа "Единый Hub 1.0": архивный/пустой/pending_business_review
    источник с raw_sync_enabled=true входит в raw-reconciliation, даже не
    будучи APPROVED_ACTIVE+enabled (в отличие от sources_for_tier)."""
    archived = PyrusSource(
        source_type=SourceType.FORM, pyrus_source_id=str(uuid.uuid4().int % 1_000_000),
        name="archived-raw-sync", enabled=False, raw_sync_enabled=True,
        governance_status=SourceGovernanceStatus.EXCLUDED_ARCHIVE,
    )
    db_session.add(archived)
    db_session.commit()
    db_session.refresh(archived)

    ids = {s.id for s in sources_for_raw_reconciliation(db_session)}
    assert archived.id in ids


def test_raw_reconciliation_excludes_canonical_tier_sync_sources(db_session: Session) -> None:
    """Источник уже покрытый tier-sync-* (APPROVED_ACTIVE+enabled) не
    должен попадать в raw-reconciliation тоже — иначе двойной sync одного
    источника в разных расписаниях."""
    canonical = _source(db_session, "Финансы и платежи")
    canonical.raw_sync_enabled = True
    db_session.commit()

    ids = {s.id for s in sources_for_raw_reconciliation(db_session)}
    assert canonical.id not in ids


def test_raw_reconciliation_excludes_raw_sync_disabled_sources(db_session: Session) -> None:
    not_enabled = PyrusSource(
        source_type=SourceType.FORM, pyrus_source_id=str(uuid.uuid4().int % 1_000_000),
        name="raw-sync-disabled", enabled=False, raw_sync_enabled=False,
        governance_status=SourceGovernanceStatus.EXCLUDED_ARCHIVE,
    )
    db_session.add(not_enabled)
    db_session.commit()

    ids = {s.id for s in sources_for_raw_reconciliation(db_session)}
    assert not_enabled.id not in ids


async def test_raw_reconciliation_locked_source_is_skipped_not_failed(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.sync import schedule as schedule_module

    source = PyrusSource(
        source_type=SourceType.FORM, pyrus_source_id=str(uuid.uuid4().int % 1_000_000),
        name="raw-reconciliation-locked", enabled=False, raw_sync_enabled=True,
        governance_status=SourceGovernanceStatus.EXCLUDED_ARCHIVE,
    )
    db_session.add(source)
    db_session.commit()
    db_session.refresh(source)
    monkeypatch.setattr(schedule_module, "sources_for_raw_reconciliation", lambda db: [source])

    lock = SyncSourceLock(source.id, owner="someone-else")
    lock.acquire()
    try:
        result = await run_raw_reconciliation_sync(db_session, settings=_settings())
    finally:
        lock.release()

    assert result == {"synced": 0, "skipped": 1, "failed": 0}

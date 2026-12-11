"""Этап G3, раздел G3B-5/18: watchdog для sync без прогресса (найдено живым
инцидентом — обрыв SSH-сессии оставил зависший процесс и неосвобождённую
Redis-блокировку, источник 69, Волна 3)."""

import datetime
import uuid

import redis
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.enums import Completeness, SourceType, SyncStatus, SyncType
from app.db.models.audit import AuditLog
from app.db.models.source import PyrusSource
from app.db.models.sync import SyncRun
from app.services.sync.lock import SyncSourceLock
from app.services.sync.watchdog import detect_and_recover_stalled_runs

_NOW = datetime.datetime(2026, 8, 23, 12, 0, 0, tzinfo=datetime.UTC)


def _source(db: Session) -> PyrusSource:
    # GATE E.4D.1C.3A: раньше здесь было uuid4().int % 1_000_000 — случайное
    # шестизначное число в ТОМ ЖЕ пространстве, где живут настоящие формы
    # Pyrus. Столкновение было делом времени и случилось: после того как
    # плановое обнаружение завело форму 917301 реальным источником, тест
    # начал падать на уникальном ключе. Нечисловой префикс делает
    # столкновение невозможным по построению — колонка VARCHAR.
    form_id = f"test-{uuid.uuid4().hex[:12]}"
    source = PyrusSource(
        source_type=SourceType.FORM, pyrus_source_id=form_id, name="Watchdog test", enabled=True,
    )
    db.add(source)
    db.commit()
    db.refresh(source)
    return source


def _run(
    db: Session, source: PyrusSource, *, status: SyncStatus, heartbeat: datetime.datetime | None
) -> SyncRun:
    run = SyncRun(
        source_id=source.id, sync_type=SyncType.HISTORICAL,
        window_start=None, window_end=_NOW, cursor_last_id=None, page_size=100,
        include_archived=False, status=status, completeness=Completeness.UNKNOWN,
        started_at=_NOW, last_heartbeat_at=heartbeat,
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    return run


def test_stalled_run_is_marked_and_lock_released(db_session: Session) -> None:
    source = _source(db_session)
    stale_heartbeat = _NOW - datetime.timedelta(minutes=20)
    run = _run(db_session, source, status=SyncStatus.RUNNING, heartbeat=stale_heartbeat)

    lock = SyncSourceLock(source.id, owner=str(run.id), settings=get_settings())
    lock.acquire()

    recoveries = detect_and_recover_stalled_runs(
        db_session, threshold=datetime.timedelta(minutes=10), now=_NOW
    )

    assert len(recoveries) == 1
    assert recoveries[0].run_id == run.id
    assert recoveries[0].lock_released is True

    db_session.refresh(run)
    assert run.status == SyncStatus.STALLED

    r = redis.Redis.from_url(get_settings().redis_url)
    try:
        assert r.get(f"pyrus_ai:sync_lock:source:{source.id}") is None
    finally:
        r.close()


def test_stalled_run_records_audit_log(db_session: Session) -> None:
    source = _source(db_session)
    stale_heartbeat = _NOW - datetime.timedelta(minutes=20)
    run = _run(db_session, source, status=SyncStatus.RUNNING, heartbeat=stale_heartbeat)

    detect_and_recover_stalled_runs(db_session, threshold=datetime.timedelta(minutes=10), now=_NOW)

    entry = db_session.execute(
        select(AuditLog).where(
            AuditLog.action == "sync_stalled", AuditLog.entity_id == str(run.id)
        )
    ).scalar_one()
    assert entry.actor == "watchdog"
    assert entry.details_json["source_id"] == source.id
    # Не должно быть полного payload/PII в audit — только счётчики.
    assert "normalized_payload" not in entry.details_json

    stale_lock_entry = db_session.execute(
        select(AuditLog).where(
            AuditLog.action == "stale_lock_recovered", AuditLog.entity_id == str(run.id)
        )
    ).scalar_one()
    assert stale_lock_entry.actor == "watchdog"


def test_recent_heartbeat_is_not_flagged_stalled(db_session: Session) -> None:
    source = _source(db_session)
    recent_heartbeat = _NOW - datetime.timedelta(minutes=2)
    run = _run(db_session, source, status=SyncStatus.RUNNING, heartbeat=recent_heartbeat)

    recoveries = detect_and_recover_stalled_runs(
        db_session, threshold=datetime.timedelta(minutes=10), now=_NOW
    )

    assert recoveries == []
    db_session.refresh(run)
    assert run.status == SyncStatus.RUNNING


def test_run_without_heartbeat_is_not_flagged(db_session: Session) -> None:
    # Раздел G3B-5: last_heartbeat_at=None (например, старые записи до
    # миграции) не должны ложно считаться зависшими — нет данных для сравнения.
    source = _source(db_session)
    run = _run(db_session, source, status=SyncStatus.RUNNING, heartbeat=None)

    recoveries = detect_and_recover_stalled_runs(
        db_session, threshold=datetime.timedelta(minutes=10), now=_NOW
    )

    assert recoveries == []
    db_session.refresh(run)
    assert run.status == SyncStatus.RUNNING


def test_non_running_status_is_never_touched(db_session: Session) -> None:
    source = _source(db_session)
    stale_heartbeat = _NOW - datetime.timedelta(minutes=20)
    for status in (SyncStatus.SUCCESS, SyncStatus.FAILED, SyncStatus.PARTIAL, SyncStatus.QUEUED):
        run = _run(db_session, source, status=status, heartbeat=stale_heartbeat)
        detect_and_recover_stalled_runs(db_session, threshold=datetime.timedelta(minutes=10), now=_NOW)
        db_session.refresh(run)
        assert run.status == status

"""Инкрементальная синхронизация: окно вычисляется из watermark + overlap/safety lag.

modified_after/modified_before подтверждены live-тестом Этапа B как рабочий
фильтр register (см. docs/SYNC_DESIGN.md), поэтому incremental run
использует их вместо created_after/created_before историчeского режима —
см. execute_run в forms.py, который применяет created_after/before к window;
для incremental соответствующий diapazon передаётся как modified-фильтр через
отдельный вызов ниже.
"""

import datetime

from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.enums import Completeness, SourceType, SyncStatus, SyncType
from app.db.models.audit import AuditLog
from app.db.models.source import PyrusSource
from app.db.models.sync import SyncRun, SyncWatermark
from app.services.sync.forms import UnresolvableSourceError


def compute_incremental_window(
    source_id: int, db: Session, settings: Settings | None = None
) -> tuple[datetime.datetime | None, datetime.datetime]:
    settings = settings or get_settings()
    watermark = db.get(SyncWatermark, source_id)
    now = datetime.datetime.now(tz=datetime.UTC)
    window_end = now - datetime.timedelta(seconds=settings.sync_safety_lag_seconds)

    if watermark is None or watermark.last_successful_cutoff is None:
        return None, window_end

    window_start = watermark.last_successful_cutoff - datetime.timedelta(
        seconds=settings.sync_overlap_seconds
    )
    return window_start, window_end


def create_incremental_run(
    db: Session,
    source_id: int,
    *,
    page_size: int,
    include_archived: bool,
    max_tasks: int | None = None,
    settings: Settings | None = None,
) -> SyncRun:
    settings = settings or get_settings()
    source = db.get(PyrusSource, source_id)
    if source is None or source.source_type != SourceType.FORM:
        raise UnresolvableSourceError(
            f"Источник id={source_id} не найден или не является формой"
        )

    window_start, window_end = compute_incremental_window(source_id, db, settings)
    now = datetime.datetime.now(tz=datetime.UTC)
    run = SyncRun(
        source_id=source_id,
        sync_type=SyncType.INCREMENTAL,
        window_start=window_start,
        window_end=window_end,
        cursor_last_id=None,
        page_size=page_size,
        include_archived=include_archived,
        max_tasks=max_tasks,
        status=SyncStatus.RUNNING,
        completeness=Completeness.UNKNOWN,
        started_at=now,
    )
    db.add(run)
    db.add(
        AuditLog(
            actor="system",
            action="sync_started",
            entity_type="sync_run",
            entity_id=None,
            details_json={
                "sync_type": "incremental",
                "source_id": source_id,
                "window_start": window_start.isoformat() if window_start else None,
                "window_end": window_end.isoformat(),
            },
            created_at=now,
        )
    )
    db.commit()
    db.refresh(run)
    return run


def update_watermark_if_complete(db: Session, run: SyncRun) -> bool:
    """Обновляет last_successful_cutoff ТОЛЬКО если run завершён без ошибок.

    Правило Этапа C: частично завершённый incremental sync не должен двигать
    watermark вперёд — иначе неполученные изменения будут потеряны навсегда.
    """
    if run.sync_type != SyncType.INCREMENTAL:
        return False
    if run.status != SyncStatus.SUCCESS or run.completeness != Completeness.COMPLETE:
        return False

    now = datetime.datetime.now(tz=datetime.UTC)
    watermark = db.get(SyncWatermark, run.source_id)
    if watermark is None:
        watermark = SyncWatermark(
            source_id=run.source_id, last_successful_cutoff=run.window_end, updated_at=now
        )
        db.add(watermark)
    else:
        watermark.last_successful_cutoff = run.window_end
        watermark.updated_at = now
    db.commit()
    return True

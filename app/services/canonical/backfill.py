"""Этап G5, раздел 25: batch-wise canonical backfill для существующих
задач — checkpoint/resume, idempotency, изоляция ошибок одной задачи."""

import dataclasses

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask, PyrusTaskSource
from app.services.canonical.data_quality import compute_data_quality
from app.services.canonical.dimensions import sync_business_domains
from app.services.canonical.extraction import extract_task_canonical_facts

logger = get_logger(__name__)


@dataclasses.dataclass
class BackfillResult:
    tasks_scanned: int = 0
    tasks_mapped: int = 0
    tasks_failed: int = 0
    last_task_id: int = 0


def _source_for_task(db: Session, task_id: int) -> PyrusSource | None:
    task_source = db.execute(
        select(PyrusTaskSource).where(PyrusTaskSource.task_id == task_id).limit(1)
    ).scalar_one_or_none()
    if task_source is None:
        return None
    return db.get(PyrusSource, task_source.source_id)


def backfill_canonical_batch(
    db: Session, *, after_task_id: int = 0, batch_size: int = 200, settings: Settings | None = None,
    source_ids: list[int] | None = None,
) -> BackfillResult:
    """source_ids — GATE D.3: пересчёт только выбранных источников. Нужен,
    чтобы после расширения маппинга (валюта / номер ПП / дата платежа)
    обновить финансовые источники, НЕ прогоняя все ~44 тыс. задач: этот же
    VM сегодня уже пережил host-level OOM, убивший антивирус, а документный
    backlog должен продолжать работать во время пересчёта."""
    settings = settings or get_settings()
    result = BackfillResult()

    query = select(PyrusTask).where(PyrusTask.id > after_task_id)
    if source_ids:
        query = query.where(
            PyrusTask.id.in_(
                select(PyrusTaskSource.task_id).where(PyrusTaskSource.source_id.in_(source_ids))
            )
        )
    tasks = db.execute(query.order_by(PyrusTask.id).limit(batch_size)).scalars().all()

    for task in tasks:
        result.tasks_scanned += 1
        result.last_task_id = task.id
        try:
            source = _source_for_task(db, task.id)
            task_fact = extract_task_canonical_facts(db, task, source, settings)
            compute_data_quality(db, task_fact)
            db.commit()
            result.tasks_mapped += 1
        except Exception as exc:  # noqa: BLE001 - раздел 25: одна плохая задача не должна останавливать весь backfill
            db.rollback()
            logger.warning("canonical_backfill_task_failed", task_id=task.id, error=str(exc))
            result.tasks_failed += 1

    return result


def backfill_canonical_for_source(
    db: Session, *, source_id: int, settings: Settings | None = None
) -> BackfillResult:
    """Раздел G5C/22: incremental update — при подтверждении/отклонении
    catalog mapping пересчитываются ТОЛЬКО задачи затронутого source_id, не
    весь backfill (раздел: "не выполнять полный backfill без необходимости").
    Источник ограничен по объёму (десятки-тысячи задач на источник, не 34к),
    поэтому вызывается синхронно из CLI/Web-хендлера approve/reject."""
    settings = settings or get_settings()
    result = BackfillResult()

    task_ids = db.execute(
        select(PyrusTaskSource.task_id).where(PyrusTaskSource.source_id == source_id)
    ).scalars().all()
    source = db.get(PyrusSource, source_id)

    for task_id in task_ids:
        task = db.get(PyrusTask, task_id)
        if task is None:
            continue
        result.tasks_scanned += 1
        result.last_task_id = task.id
        try:
            task_fact = extract_task_canonical_facts(db, task, source, settings)
            compute_data_quality(db, task_fact)
            db.commit()
            result.tasks_mapped += 1
        except Exception as exc:  # noqa: BLE001 - изоляция ошибки одной задачи
            db.rollback()
            logger.warning("canonical_incremental_task_failed", task_id=task.id, error=str(exc))
            result.tasks_failed += 1

    logger.info(
        "canonical_incremental_update_completed",
        source_id=source_id, scanned=result.tasks_scanned, mapped=result.tasks_mapped, failed=result.tasks_failed,
    )
    return result


def backfill_canonical_fully(
    db: Session, *, batch_size: int = 200, settings: Settings | None = None, max_batches: int | None = None,
    source_ids: list[int] | None = None,
) -> BackfillResult:
    settings = settings or get_settings()
    sync_business_domains(db)
    db.commit()

    total = BackfillResult()
    after_task_id = 0
    batches = 0
    while True:
        batch = backfill_canonical_batch(
            db, after_task_id=after_task_id, batch_size=batch_size, settings=settings,
            source_ids=source_ids,
        )
        total.tasks_scanned += batch.tasks_scanned
        total.tasks_mapped += batch.tasks_mapped
        total.tasks_failed += batch.tasks_failed
        if batch.tasks_scanned == 0:
            break
        after_task_id = batch.last_task_id
        total.last_task_id = after_task_id
        batches += 1
        if max_batches is not None and batches >= max_batches:
            break
    return total

"""GATE E.4D.1C.2, разделы 10/11: догоняющая обработка НОВЫХ задач.

ЧТО БЫЛО НЕ ТАК. Две готовые функции — переиндексация задачи и
обнаружение вложений в её payload — существовали, но вызывались только из
CLI. Инкрементальная синхронизация исправно приносила новые задачи, а
дальше они останавливались: поисковый индекс стоял на 25 августа (13 000
задач без строки индекса, включая все появившиеся после сборки), а строк
Document за сутки не создалось ни одной при живом потоке задач с
вложениями. Найдено проверкой свежих задач, а не по логам: у задач
7000000001/7000000001/7000000001 индекс отсутствовал при живом sync.

ПОЧЕМУ БАТЧ, А НЕ «ВСЁ СРАЗУ». Это догоняющая обработка, а не исторический
backfill: каждый прогон берёт ограниченную порцию, поэтому очередь
рассасывается за несколько проходов и не конкурирует с документным
конвейером и синхронизацией. Порядок — от самых свежих задач: новые
данные владельцу нужнее старых.
"""

import datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.celery_app import celery_app
from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.metrics import (
    CELERY_TASKS_TOTAL,
    DOCUMENTS_DISCOVERED_TOTAL,
    SEARCH_INDEX_MISSING,
    TASKS_REINDEXED_TOTAL,
)
from app.db.models.document import Document
from app.db.models.search_document import TaskSearchDocument
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask, PyrusTaskSource
from app.db.session import SessionLocal
from app.services import search_index
from app.services.documents import discovery_sync

logger = get_logger(__name__)

SEARCH_BATCH = 400
DOCUMENT_BATCH = 200
#: Окно свежести для обнаружения вложений. Без него задача без вложений
#: пересматривалась бы на каждом прогоне и вытесняла из порции те, где
#: вложения есть: строка Document для неё не появится никогда, потому что
#: обнаруживать нечего.
DOCUMENT_RECENCY_DAYS = 3


def _tasks_missing_index(db: Session, limit: int) -> list[PyrusTask]:
    """Задачи без строки поискового индекса — свежие первыми."""
    return list(db.execute(
        select(PyrusTask)
        .where(~select(TaskSearchDocument.id)
               .where(TaskSearchDocument.task_id == PyrusTask.id)
               .exists())
        .order_by(PyrusTask.first_seen_at.desc().nullslast(), PyrusTask.id.desc())
        .limit(limit)
    ).scalars().all())


def _tasks_index_stale(db: Session, limit: int) -> list[PyrusTask]:
    """Задачи, изменившиеся уже после того, как их проиндексировали."""
    return list(db.execute(
        select(PyrusTask)
        .join(TaskSearchDocument, TaskSearchDocument.task_id == PyrusTask.id)
        .where(PyrusTask.updated_at > TaskSearchDocument.indexed_at)
        .order_by(PyrusTask.updated_at.desc())
        .limit(limit)
    ).scalars().all())


@celery_app.task(
    name="app.tasks.incremental_tasks.incremental_search_reindex",
    bind=True, max_retries=0,
)
def incremental_search_reindex_task(self: Any, limit: int = SEARCH_BATCH) -> dict[str, int]:
    """Доиндексирует новые и изменившиеся задачи ограниченной порцией."""
    db = SessionLocal()
    try:
        missing = _tasks_missing_index(db, limit)
        remaining = max(0, limit - len(missing))
        stale = _tasks_index_stale(db, remaining) if remaining else []

        for task in missing + stale:
            search_index.reindex_task(db, task)
        db.commit()

        still_missing = db.execute(
            select(func.count()).select_from(PyrusTask)
            .where(~select(TaskSearchDocument.id)
                   .where(TaskSearchDocument.task_id == PyrusTask.id)
                   .exists())
        ).scalar_one()
        SEARCH_INDEX_MISSING.set(still_missing)
        TASKS_REINDEXED_TOTAL.inc(len(missing) + len(stale))

        result = {
            "indexed_new": len(missing),
            "reindexed_stale": len(stale),
            "still_missing": int(still_missing),
        }
        CELERY_TASKS_TOTAL.labels(
            task_name="incremental_search_reindex", status="success"
        ).inc()
        logger.info("incremental_search_reindex_done", **result)
        return result
    except Exception:
        db.rollback()
        CELERY_TASKS_TOTAL.labels(
            task_name="incremental_search_reindex", status="exception"
        ).inc()
        logger.exception("incremental_search_reindex_failed")
        raise
    finally:
        db.close()


@celery_app.task(
    name="app.tasks.incremental_tasks.incremental_document_discovery",
    bind=True, max_retries=0,
)
def incremental_document_discovery_task(
    self: Any, limit: int = DOCUMENT_BATCH
) -> dict[str, int]:
    """Заводит строки Document для вложений новых задач.

    Только обнаружение метаданных: сама загрузка и разбор идут прежним
    документным конвейером, который выберет эти строки из очереди.
    """
    db = SessionLocal()
    settings = get_settings()
    try:
        # Свежие задачи с сырым payload, у которых ещё нет ни одного
        # документа. Задача без payload сюда не попадает: вложения в ней
        # искать негде, и это отдельная проблема исторической синхронизации.
        cutoff = datetime.datetime.now(datetime.UTC) - datetime.timedelta(
            days=DOCUMENT_RECENCY_DAYS
        )
        tasks = list(db.execute(
            select(PyrusTask)
            .where(PyrusTask.encrypted_raw_payload.is_not(None))
            .where(or_(PyrusTask.first_seen_at >= cutoff,
                       PyrusTask.updated_at >= cutoff))
            .where(~select(Document.id)
                   .where(Document.task_id == PyrusTask.id).exists())
            .order_by(PyrusTask.first_seen_at.desc().nullslast())
            .limit(limit)
        ).scalars().all())

        created_total = 0
        scanned = 0
        for task in tasks:
            source_id = db.execute(
                select(PyrusTaskSource.source_id)
                .where(PyrusTaskSource.task_id == task.id)
                .order_by(PyrusTaskSource.id).limit(1)
            ).scalar_one_or_none()
            if source_id is None:
                continue
            source = db.get(PyrusSource, source_id)
            if source is None:
                continue
            created_total += discovery_sync.sync_documents_for_task(
                db, task, source, settings
            )
            scanned += 1
        db.commit()

        if created_total:
            DOCUMENTS_DISCOVERED_TOTAL.inc(created_total)
        result = {"tasks_scanned": scanned, "documents_created": created_total}
        CELERY_TASKS_TOTAL.labels(
            task_name="incremental_document_discovery", status="success"
        ).inc()
        logger.info("incremental_document_discovery_done", **result)
        return result
    except Exception:
        db.rollback()
        CELERY_TASKS_TOTAL.labels(
            task_name="incremental_document_discovery", status="exception"
        ).inc()
        logger.exception("incremental_document_discovery_failed")
        raise
    finally:
        db.close()

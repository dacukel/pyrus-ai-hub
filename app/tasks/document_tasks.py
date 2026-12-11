import asyncio
from typing import Any

from app.celery_app import celery_app
from app.core.logging import get_logger
from app.core.metrics import CELERY_TASKS_TOTAL
from app.db.session import SessionLocal
from app.services.documents.backlog import process_document_backlog_tier
from app.services.documents.knowledge_sync import sync_knowledge_base
from app.services.documents.preflight import run_preflight_check

logger = get_logger(__name__)


@celery_app.task(name="app.tasks.document_tasks.process_document_backlog", bind=True, max_retries=0)
def process_document_backlog_task(self: Any, tier: str, limit: int = 150) -> dict[str, int]:
    """Продолжение Этапа G4, раздел 16/17: staggered фоновая обработка
    backlog документов по tier — тонкая обёртка над
    app.services.documents.backlog.process_document_backlog_tier.

    GATE D.3: limit поднят 10 -> 50. Временный ручной bash-скрипт
    (process_backlog2.sh) остановился во время OOM-инцидента 2026-08-26, и
    при limit=10 расписание beat давало ~90 документов/час — для остатка
    в ~17.8 тыс. это около 200 часов. С limit=50 Celery самостоятельно
    держит ~450 документов/час без конкурирующего внешнего процесса
    (раздел 4 GATE D.2: "после готовности Celery backlog отключить
    временный ручной backlog script"). Выше не поднимаем сознательно:
    ровно этот же VM только что пережил host-level OOM, а worker_documents
    — самый крупный потребитель памяти."""
    db = SessionLocal()
    try:
        result = asyncio.run(process_document_backlog_tier(db, tier, limit=limit))
        CELERY_TASKS_TOTAL.labels(task_name=f"process_document_backlog.{tier}", status="success").inc()
        return result
    except Exception:
        CELERY_TASKS_TOTAL.labels(task_name=f"process_document_backlog.{tier}", status="exception").inc()
        logger.exception("document_backlog_task_exception", tier=tier)
        raise
    finally:
        db.close()


@celery_app.task(name="app.tasks.document_tasks.sync_knowledge_base_scheduled", bind=True, max_retries=0)
def sync_knowledge_base_scheduled_task(self: Any) -> dict[str, int]:
    """Раздел 13/17 продолжения G4: периодическая read-only синхронизация БЗ."""
    from app.clients.pyrus import PyrusClient
    from app.core.config import get_settings

    db = SessionLocal()
    try:
        settings = get_settings()

        async def _run() -> dict[str, int]:
            async with PyrusClient(settings) as client:
                return await sync_knowledge_base(db, client)

        result = asyncio.run(_run())
        db.commit()
        CELERY_TASKS_TOTAL.labels(task_name="sync_knowledge_base_scheduled", status="success").inc()
        return result
    except Exception:
        CELERY_TASKS_TOTAL.labels(task_name="sync_knowledge_base_scheduled", status="exception").inc()
        logger.exception("knowledge_base_sync_task_exception")
        raise
    finally:
        db.close()


@celery_app.task(name="app.tasks.document_tasks.detect_stalled_documents", bind=True, max_retries=0)
def detect_stalled_documents_task(self: Any) -> int:
    from app.services.documents.watchdog import detect_and_recover_stalled_documents

    db = SessionLocal()
    try:
        return detect_and_recover_stalled_documents(db)
    finally:
        db.close()


@celery_app.task(name="app.tasks.document_tasks.document_preflight_alert", bind=True, max_retries=0)
def document_preflight_alert_task(self: Any) -> dict[str, object]:
    """Раздел 25 продолжения G4: периодическая проверка pre-flight для
    алертинга (низкая квота/недоступный ClamAV/недоступный ключ) — сама НЕ
    запускает волны, только логирует warning при блокирующих условиях."""
    from app.core.config import get_settings

    db = SessionLocal()
    try:
        report = run_preflight_check(db, get_settings())
        if not report.ok:
            logger.warning("document_preflight_alert", blockers=report.blockers)
        return {"ok": report.ok, "blockers_count": len(report.blockers)}
    finally:
        db.close()

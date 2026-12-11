import asyncio
from typing import Any

from app.celery_app import celery_app
from app.core.logging import get_logger
from app.core.metrics import CELERY_TASKS_TOTAL
from app.db.session import SessionLocal
from app.services.sync.forms import execute_run
from app.services.sync.schedule import run_raw_reconciliation_sync, run_tier_sync

logger = get_logger(__name__)


@celery_app.task(name="app.tasks.sync_tasks.run_sync", bind=True, max_retries=0)
def run_sync_task(self: Any, run_id: int) -> str:
    """Выполняет (или продолжает) SyncRun в фоне. HTTP-эндпоинты не ждут завершения."""
    db = SessionLocal()
    try:
        run = asyncio.run(execute_run(db, run_id, actor="celery"))
        CELERY_TASKS_TOTAL.labels(task_name="run_sync", status=run.status.value).inc()
        return run.status.value
    except Exception:
        CELERY_TASKS_TOTAL.labels(task_name="run_sync", status="exception").inc()
        logger.exception("sync_task_exception", run_id=run_id)
        raise
    finally:
        db.close()


def _enqueue_stale_canonical_rebuild() -> None:
    """Ставит пересборку отставших задач в очередь finance.

    Отдельной задачей, а не в этом же процессе: синхронизация не должна
    ждать пересборку, а сбой пересборки не должен помечать синхронизацию
    неуспешной. Ошибка постановки проглатывается сознательно — страховкой
    служит расписание каждые пять минут.
    """
    try:
        from app.tasks.canonical_tasks import rebuild_stale_canonical_task

        rebuild_stale_canonical_task.delay()
    except Exception:  # noqa: BLE001 — постановка в очередь не критична
        logger.warning("stale_canonical_enqueue_failed", exc_info=True)


@celery_app.task(name="app.tasks.sync_tasks.run_tier_incremental_sync", bind=True, max_retries=0)
def run_tier_incremental_sync_task(self: Any, tier: str) -> dict[str, int]:
    """Раздел G3B-14 Этапа G3: staggered incremental sync по tier — тонкая
    обёртка над app.services.sync.schedule.run_tier_sync (там же основная
    логика, тестируется напрямую без создания отдельной сессии/Celery)."""
    db = SessionLocal()
    try:
        result = asyncio.run(run_tier_sync(db, tier))
        # Sprint 1, раздел 4: изменившаяся задача получает свежий canonical
        # сразу, а не ждёт общего расписания. Без этого владелец видел
        # «не оплачено» по заявке с уже проставленным номером ПП.
        _enqueue_stale_canonical_rebuild()
        CELERY_TASKS_TOTAL.labels(task_name=f"run_tier_incremental_sync.{tier}", status="success").inc()
        return result
    finally:
        db.close()


@celery_app.task(name="app.tasks.sync_tasks.run_raw_reconciliation", bind=True, max_retries=0)
def run_raw_reconciliation_task(self: Any, *args: Any, **kwargs: Any) -> dict[str, int]:
    """Раздел 2 Этапа "Единый Hub 1.0": низкочастотный incremental sync для
    raw_sync_enabled источников вне tier-sync-* (архив/дубли/пустые/
    pending_business_review) — обёртка над run_raw_reconciliation_sync."""
    db = SessionLocal()
    try:
        result = asyncio.run(run_raw_reconciliation_sync(db))
        _enqueue_stale_canonical_rebuild()
        CELERY_TASKS_TOTAL.labels(task_name="run_raw_reconciliation", status="success").inc()
        return result
    finally:
        db.close()

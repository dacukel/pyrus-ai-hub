"""Плановые сквозные проходы: вложения и история изменений.

Тонкие обёртки над app.services.sweeps — вся логика там, чтобы её можно
было проверять тестом без поднятия Celery.
"""

from typing import Any

from app.celery_app import celery_app
from app.core.logging import get_logger
from app.core.metrics import CELERY_TASKS_TOTAL
from app.db.session import SessionLocal
from app.services import sweeps

logger = get_logger(__name__)


@celery_app.task(
    name="app.tasks.sweep_tasks.document_discovery_sweep", bind=True, max_retries=0
)
def document_discovery_sweep_task(self: Any, limit: int = 200) -> dict[str, Any]:
    """Сквозной обход вложений по кругу.

    Инкрементальный обходчик берёт только свежие задачи БЕЗ документов и
    сортирует их «сначала новые» — из-за чего задача, до которой очередь
    не дошла, не дойдёт никогда, а файл, добавленный в задачу с уже
    известным вложением, не найдётся вовсе. Этот проход идёт по id и
    пересматривает задачу независимо от того, есть ли у неё документы.
    """
    db = SessionLocal()
    try:
        result = sweeps.sweep_documents(db, limit=limit)
        CELERY_TASKS_TOTAL.labels(
            task_name="document_discovery_sweep", status="success"
        ).inc()
        return result
    except Exception:
        CELERY_TASKS_TOTAL.labels(
            task_name="document_discovery_sweep", status="exception"
        ).inc()
        logger.exception("document_discovery_sweep_failed")
        raise
    finally:
        db.close()


@celery_app.task(
    name="app.tasks.sweep_tasks.history_sweep", bind=True, max_retries=0
)
def history_sweep_task(self: Any, limit: int = 120) -> dict[str, Any]:
    """Плановое накопление истории изменений.

    Журнал и снимки полей строились только по запросу, поэтому события
    были лишь у тех задач, о которых кто-то спрашивал. Снимок нужен
    следующему изменению: Pyrus прежнее значение не отдаёт, и без снимка
    старое значение навсегда остаётся UNKNOWN_PRIOR_VALUE.
    """
    db = SessionLocal()
    try:
        result = sweeps.sweep_history(db, limit=limit)
        CELERY_TASKS_TOTAL.labels(task_name="history_sweep", status="success").inc()
        return result
    except Exception:
        CELERY_TASKS_TOTAL.labels(task_name="history_sweep", status="exception").inc()
        logger.exception("history_sweep_failed")
        raise
    finally:
        db.close()

import asyncio
from typing import Any

from app.celery_app import celery_app
from app.core.logging import get_logger
from app.core.metrics import CELERY_TASKS_TOTAL
from app.db.session import SessionLocal
from app.services.analysis.analyzer import execute_analysis_job

logger = get_logger(__name__)


@celery_app.task(name="app.tasks.analysis_tasks.run_analysis", bind=True, max_retries=0)
def run_analysis_task(self: Any, job_id: int) -> str:
    """Выполняет один AnalysisJob. Ошибка одной задачи не влияет на остальные."""
    db = SessionLocal()
    try:
        job = asyncio.run(execute_analysis_job(db, job_id, actor="celery"))
        CELERY_TASKS_TOTAL.labels(task_name="run_analysis", status=job.status.value).inc()
        return job.status.value
    except Exception:
        CELERY_TASKS_TOTAL.labels(task_name="run_analysis", status="exception").inc()
        logger.exception("analysis_task_exception", job_id=job_id)
        raise
    finally:
        db.close()

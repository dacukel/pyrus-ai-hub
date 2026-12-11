"""GATE E.4D.1C.2, разделы 5/6: плановое обнаружение форм и сверка шаблонов.

До этого гейта обнаружение форм запускалось только руками (`discover-pyrus`),
и `last_discovered_at` показывал разброс в неделю. Форма, заведённая в
Pyrus сегодня, попадала в Hub только когда кто-нибудь вспоминал запустить
команду.

Обе задачи read-only и намеренно осторожны: новая форма заводится в
состоянии DISCOVERED и НЕ входит в метрики по умолчанию
(default_metrics_included=false), а дрейф шаблона только фиксируется —
маппинги не переписываются автоматически.
"""

import asyncio
from typing import Any

from app.celery_app import celery_app
from app.core.logging import get_logger
from app.core.metrics import (
    CELERY_TASKS_TOTAL,
    SCHEMA_DRIFT_EVENTS_TOTAL,
    SCHEMA_DRIFT_OPEN,
    SOURCES_DISCOVERED_TOTAL,
)
from app.db.session import SessionLocal
from app.services import discovery
from app.services.schema_drift_scan import open_drift_summary, scan_schema_drift

logger = get_logger(__name__)


@celery_app.task(
    name="app.tasks.discovery_tasks.scheduled_form_discovery",
    bind=True, max_retries=0,
)
def scheduled_form_discovery_task(self: Any) -> dict[str, Any]:
    """Плановое обнаружение форм и списков Pyrus (только чтение)."""
    db = SessionLocal()
    try:
        result = asyncio.run(discovery.discover(db, actor="scheduler"))
        new_total = int(result.get("forms_new", 0)) + int(result.get("lists_new", 0))
        if new_total:
            SOURCES_DISCOVERED_TOTAL.inc(new_total)
            logger.info(
                "scheduled_discovery_found_new",
                forms_new=result.get("forms_new"),
                lists_new=result.get("lists_new"),
            )
        CELERY_TASKS_TOTAL.labels(
            task_name="scheduled_form_discovery", status="success"
        ).inc()
        return result
    except Exception:
        CELERY_TASKS_TOTAL.labels(
            task_name="scheduled_form_discovery", status="exception"
        ).inc()
        logger.exception("scheduled_discovery_failed")
        raise
    finally:
        db.close()


@celery_app.task(
    name="app.tasks.discovery_tasks.scheduled_schema_drift_scan",
    bind=True, max_retries=0,
)
def scheduled_schema_drift_scan_task(self: Any, limit: int | None = None) -> dict[str, Any]:
    """Плановая сверка живых шаблонов форм с сохранёнными снимками."""
    db = SessionLocal()
    try:
        result = asyncio.run(scan_schema_drift(db, actor="scheduler", limit=limit))
        for drift_class, count in (result.get("drift_counts") or {}).items():
            if drift_class != "UNCHANGED" and count:
                SCHEMA_DRIFT_EVENTS_TOTAL.labels(drift_class=drift_class).inc(count)
        summary = open_drift_summary(db)
        SCHEMA_DRIFT_OPEN.set(summary["open_events_total"])
        result["open_summary"] = summary
        CELERY_TASKS_TOTAL.labels(
            task_name="scheduled_schema_drift_scan", status="success"
        ).inc()
        return result
    except Exception:
        CELERY_TASKS_TOTAL.labels(
            task_name="scheduled_schema_drift_scan", status="exception"
        ).inc()
        logger.exception("scheduled_schema_drift_scan_failed")
        raise
    finally:
        db.close()

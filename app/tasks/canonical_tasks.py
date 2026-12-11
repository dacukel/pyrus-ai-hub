"""Этап G5C, раздел 23: refresh schedule для canonical-слоя. Порядок
"canonical facts → domain marts → executive mart" (раздел 23) реализован
органически: marts/executive_overview — НЕ материализованные представления,
а SQL-агрегаты, вычисляемые на лету поверх task_facts/financial_facts
(раздел G5B, docs/ARCHITECTURE.md — "физические таблицы, обычный агрегат
укладывается в целевые тайминги без отдельного refresh") — поэтому
единственное, что нужно периодически обновлять, это САМИ canonical-факты
(task_facts/financial_facts/counterparties/...), не отдельные витрины.

Раз в час — компромисс между свежестью и нагрузкой (полный backfill на
34к задач занимает ~8 минут, раздел 27: "не пересчитывать всё при каждом
открытии страницы" уже выполнено тем, что витрины не пересчитывают факты
сами — они просто читают уже посчитанные)."""

from app.celery_app import celery_app
from app.core.config import get_settings
from app.core.logging import get_logger
from app.core.metrics import CELERY_TASKS_TOTAL
from app.db.session import SessionLocal
from app.services.canonical.backfill import backfill_canonical_for_source, backfill_canonical_fully

logger = get_logger(__name__)


@celery_app.task(name="app.tasks.canonical_tasks.refresh_canonical_facts")
def refresh_canonical_facts(*, batch_size: int = 500) -> dict:
    db = SessionLocal()
    settings = get_settings()
    try:
        result = backfill_canonical_fully(db, batch_size=batch_size, settings=settings)
        logger.info(
            "canonical_refresh_completed",
            scanned=result.tasks_scanned, mapped=result.tasks_mapped, failed=result.tasks_failed,
        )
        CELERY_TASKS_TOTAL.labels(
            task_name="refresh_canonical_facts", status="failed" if result.tasks_failed else "success"
        ).inc()
        return {"scanned": result.tasks_scanned, "mapped": result.tasks_mapped, "failed": result.tasks_failed}
    finally:
        db.close()


@celery_app.task(name="app.tasks.canonical_tasks.refresh_canonical_facts_for_source")
def refresh_canonical_facts_for_source(source_id: int) -> dict:
    """Раздел G5C/22: incremental update при подтверждении/отклонении catalog
    mapping. ЖИВОЙ замер (раздел G5C, source_id с 26k+ occurrences) показал,
    что даже "один источник" может занять несколько минут для источников с
    большим объёмом задач — поэтому CLI/Web-хендлеры approve/reject
    ДИСПАТЧАТ эту задачу асинхронно (.delay()), не блокируют запрос
    (см. app/services/canonical/catalog_mappings.py вызовы)."""
    db = SessionLocal()
    settings = get_settings()
    try:
        result = backfill_canonical_for_source(db, source_id=source_id, settings=settings)
        CELERY_TASKS_TOTAL.labels(
            task_name="refresh_canonical_facts_for_source", status="failed" if result.tasks_failed else "success"
        ).inc()
        return {"scanned": result.tasks_scanned, "mapped": result.tasks_mapped, "failed": result.tasks_failed}
    finally:
        db.close()


@celery_app.task(name="app.tasks.canonical_tasks.rebuild_payment_facts")
def rebuild_payment_facts_task(limit: int | None = None, batch_size: int = 500) -> dict:
    """GATE E.1, раздел 9: пересборка task-level payment_facts.

    Идемпотентна: payment_facts задачи удаляются и создаются заново, поэтому
    повторный прогон (в т.ч. после смены версии маппинга) не плодит
    дубликаты — уникальность (task_id, payment_sequence) это гарантирует
    на уровне БД, а не на доверии к коду.

    Раздел 21: живёт в очереди finance и НЕ отбирает ресурсы у
    document/ocr/vision воркеров — document backlog продолжает идти.
    Маршрут задан в app/celery_app.py.

    Сырые financial_facts не изменяются: payment_facts производны от них.
    """
    from app.services.canonical.payment_facts import rebuild_payment_facts

    db = SessionLocal()
    try:
        stats = rebuild_payment_facts(db, batch_size=batch_size, limit=limit)
        CELERY_TASKS_TOTAL.labels(task_name="rebuild_payment_facts", status="success").inc()
        logger.info("payment_facts_rebuild_done", **stats.as_dict())
        return stats.as_dict()
    except Exception:
        CELERY_TASKS_TOTAL.labels(task_name="rebuild_payment_facts", status="failed").inc()
        raise
    finally:
        db.close()


@celery_app.task(
    name="app.tasks.canonical_tasks.rebuild_stale_canonical",
    bind=True,
    max_retries=3,
    default_retry_delay=30,
)
def rebuild_stale_canonical_task(
    self: object, limit: int = 2000, batch_size: int = 100
) -> dict:
    """Sprint 1, раздел 4: пересборка задач, чей canonical отстал от raw.

    ПОЧЕМУ ОТДЕЛЬНО ОТ ЧАСОВОГО ОБНОВЛЕНИЯ. Часовое обновление считает всё
    подряд и потому идёт долго; изменившаяся задача ждала своей очереди
    сутками. Живой замер на момент правки: 302 payment_facts построены
    раньше, чем задача последний раз менялась в Pyrus, и владелец читал
    «не оплачено» по заявке с уже проставленным номером платёжного
    поручения. Здесь пересобираются ТОЛЬКО отставшие задачи, поэтому
    вызов дёшев и уместен сразу после инкрементальной синхронизации.

    Идемпотентна: payment_facts задачи удаляются и создаются заново.

    ПОЧЕМУ КОРОТКИЙ ТАЙМАУТ БЛОКИРОВКИ И ПОВТОР. Задача ходит каждые пять
    минут и трогает те же строки, что и остальная работа с финансовыми
    фактами. В первом же прогоне после включения это дало взаимную
    блокировку: две транзакции взяли связанные строки в разном порядке.
    Фоновая пересборка не должна выигрывать такие гонки — она обязана
    отступить и повторить, а не отменять чужую работу. Пять секунд
    ожидания и повтор через полминуты делают её заведомо уступающей
    стороной; батч уменьшен по той же причине — короче транзакция, меньше
    удерживаемых блокировок.
    """
    from sqlalchemy import text as _text
    from sqlalchemy.exc import OperationalError

    from app.services.canonical.payment_facts import rebuild_payment_facts
    from app.services.canonical.raw_canonical import stale_task_pks

    db = SessionLocal()
    try:
        db.execute(_text("SET LOCAL lock_timeout = '5s'"))
        task_pks = stale_task_pks(db, limit=limit)
        if not task_pks:
            CELERY_TASKS_TOTAL.labels(task_name="rebuild_stale_canonical", status="success").inc()
            return {"stale_tasks": 0, "rebuilt": 0}

        # Фиксация после каждой сотни задач. Одна транзакция на две тысячи
        # задач держала блокировки минутами — этого хватило, чтобы столкнуться
        # с параллельной работой над теми же строками. Короткая транзакция
        # решает не только дедлок, но и его причину.
        written = 0
        for start in range(0, len(task_pks), batch_size):
            chunk = task_pks[start:start + batch_size]
            stats = rebuild_payment_facts(db, task_pks=chunk, batch_size=batch_size)
            db.commit()
            written += stats.payment_facts_written
        CELERY_TASKS_TOTAL.labels(task_name="rebuild_stale_canonical", status="success").inc()
        result = {"stale_tasks": len(task_pks), "payment_facts_written": written}
        logger.info("rebuild_stale_canonical_done", **result)
        return result
    except OperationalError as exc:
        # Блокировка или дедлок: отступаем и повторяем. Ничего не потеряно —
        # выборка отставших задач пересчитывается заново на следующем заходе.
        db.rollback()
        CELERY_TASKS_TOTAL.labels(task_name="rebuild_stale_canonical", status="retry").inc()
        logger.warning("rebuild_stale_canonical_lock_conflict", error=str(exc)[:200])
        raise self.retry(exc=exc) from exc  # type: ignore[attr-defined]
    except Exception:
        db.rollback()
        CELERY_TASKS_TOTAL.labels(task_name="rebuild_stale_canonical", status="failed").inc()
        raise
    finally:
        db.close()

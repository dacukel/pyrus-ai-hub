import datetime

from app.celery_app import celery_app
from app.core.logging import get_logger
from app.core.metrics import CELERY_TASKS_TOTAL
from app.db.session import SessionLocal
from app.services.auth.invites import expire_stale_invites
from app.services.sync.watchdog import detect_and_recover_stalled_runs

logger = get_logger(__name__)


@celery_app.task(name="app.tasks.maintenance_tasks.ping")
def ping() -> str:
    """Тестовая задача для проверки связи Celery worker <-> Redis <-> клиент."""
    CELERY_TASKS_TOTAL.labels(task_name="ping", status="success").inc()
    return "pong"


@celery_app.task(name="app.tasks.maintenance_tasks.heartbeat")
def heartbeat() -> str:
    """Периодическая проверка живости Celery beat/worker."""
    timestamp = datetime.datetime.now(tz=datetime.UTC).isoformat()
    logger.info("celery_heartbeat", timestamp=timestamp)
    CELERY_TASKS_TOTAL.labels(task_name="heartbeat", status="success").inc()
    return timestamp


@celery_app.task(name="app.tasks.maintenance_tasks.detect_stalled_syncs")
def detect_stalled_syncs() -> int:
    """Раздел G3B-5 Этапа G3: периодический watchdog — помечает RUNNING
    SyncRun без heartbeat как STALLED и снимает связанную Redis-блокировку.
    См. app/services/sync/watchdog.py."""
    db = SessionLocal()
    try:
        recoveries = detect_and_recover_stalled_runs(db)
        if recoveries:
            logger.warning(
                "sync_watchdog_recovered_stalled_runs",
                count=len(recoveries),
                run_ids=[r.run_id for r in recoveries],
            )
        CELERY_TASKS_TOTAL.labels(task_name="detect_stalled_syncs", status="success").inc()
        return len(recoveries)
    finally:
        db.close()


@celery_app.task(name="app.tasks.maintenance_tasks.expire_stale_invites_task")
def expire_stale_invites_task() -> int:
    """Этап G6.6A, раздел 12: периодическая гигиена статуса приглашений
    (status='expired' для pending/active с истёкшим expires_at). Вторичная
    линия — реальный гейт доступа проверяется в реальном времени на каждом
    запросе (app/services/auth/query_scope.py::_accepted_invite_for_
    identity), эта задача только приводит статус в БД в соответствие для
    отчётности/списка пользователей в Web UI."""
    db = SessionLocal()
    try:
        count = expire_stale_invites(db)
        db.commit()
        if count:
            logger.info("invites_expired", count=count)
        CELERY_TASKS_TOTAL.labels(task_name="expire_stale_invites", status="success").inc()
        return count
    finally:
        db.close()


@celery_app.task(name="app.tasks.maintenance_tasks.cleanup_artifacts_task")
def cleanup_artifacts_task() -> dict[str, int]:
    """GATE E.4C.2, раздел 14: уборка просроченных выгрузок и сверка хранилища.

    Удаление содержимого перенесено СЮДА из пути скачивания. Раньше файл
    стирался сразу после первого запроса — а первым запросом вполне может
    оказаться предпросмотр ссылки браузером или сканером безопасности, и
    владелец, кликнув, получал пустоту.

    Задача идемпотентна: повторный прогон ничего не удаляет заново.
    Дополнительно сверяет метаданные с файлами и помечает записи, у
    которых содержимое пропало, — ту самую асимметрию, которая привела к
    ARTIFACT_CONTENT_MISSING.
    """
    from app.services.artifacts import delivery

    db = SessionLocal()
    try:
        stats = delivery.purge_expired(db)
        mismatch = delivery.reconcile_storage(db)
        db.commit()
        stats["metadata_without_content"] = len(mismatch["metadata_without_content"])
        stats["orphan_files"] = len(mismatch["orphan_files"])
        if stats["content_removed"] or stats["metadata_without_content"]:
            logger.info("artifact_cleanup", **stats)
        if mismatch["metadata_without_content"]:
            logger.warning(
                "artifact_metadata_without_content",
                artifact_ids=mismatch["metadata_without_content"][:10],
            )
        CELERY_TASKS_TOTAL.labels(task_name="cleanup_artifacts", status="success").inc()
        return stats
    finally:
        db.close()

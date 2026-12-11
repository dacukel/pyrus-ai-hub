from celery import Celery
from celery.schedules import crontab

from app.core.config import get_settings
from app.core.logging import configure_logging

settings = get_settings()
configure_logging(settings.log_level)

celery_app = Celery(
    "pyrus_ai_hub",
    broker=settings.redis_url,
    backend=settings.redis_url,
    include=[
        "app.tasks.maintenance_tasks",
        "app.tasks.sync_tasks",
        "app.tasks.analysis_tasks",
        "app.tasks.document_tasks",
        "app.tasks.canonical_tasks",
        "app.tasks.discovery_tasks",
        "app.tasks.incremental_tasks",
        "app.tasks.sweep_tasks",
    ],
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone=settings.app_timezone,
    enable_utc=True,
    task_track_started=True,
    worker_hijack_root_logger=False,
)

# GATE D.2, раздел 1: раньше вся тяжёлая обработка (документы/OCR) делила
# одну очередь ("celery" по умолчанию) с sync/reconciliation/canonical —
# OCR/document-волна конкурировала за тот же worker, что и код, чувствительный
# к задержке. task_routes матчит по ИМЕНИ задачи независимо от того, как она
# запущена (.delay()/.apply_async()/Celery beat).
#
# vision/embeddings/document_ai/document_extract/document_index — очереди
# зарезервированы для стадий, которых пока НЕТ как отдельных задач (Vision
# и embeddings ещё не реализованы; document_extract/OCR/index пока выполняются
# ВНУТРИ process_document_backlog, не отдельными задачами — честный пробел,
# полное разделение стадий требует раскладки _run_pipeline на цепочку
# отдельных Celery-задач, это НЕ сделано в этом проходе). Работающие workers
# на эти очереди подняты заранее — задачи начнут туда попадать по мере
# реализации стадий, без новой миграции инфраструктуры.
celery_app.conf.task_routes = {
    "app.tasks.sync_tasks.run_sync": {"queue": "sync"},
    "app.tasks.sync_tasks.run_tier_incremental_sync": {"queue": "sync"},
    "app.tasks.sync_tasks.run_raw_reconciliation": {"queue": "reconciliation"},
    "app.tasks.document_tasks.process_document_backlog": {"queue": "document_download"},
    "app.tasks.sweep_tasks.document_discovery_sweep": {"queue": "document_download"},
    "app.tasks.sweep_tasks.history_sweep": {"queue": "sync"},
    "app.tasks.document_tasks.sync_knowledge_base_scheduled": {"queue": "document_download"},
    "app.tasks.document_tasks.detect_stalled_documents": {"queue": "document_download"},
    "app.tasks.document_tasks.document_preflight_alert": {"queue": "document_download"},
    "app.tasks.analysis_tasks.run_analysis": {"queue": "document_ai"},
    "app.tasks.canonical_tasks.refresh_canonical_facts": {"queue": "finance"},
    "app.tasks.canonical_tasks.refresh_canonical_facts_for_source": {"queue": "finance"},
    # GATE E.1, раздел 21: пересборка платежей — тоже finance, чтобы не
    # отбирать воркеров у документного конвейера.
    "app.tasks.canonical_tasks.rebuild_payment_facts": {"queue": "finance"},
    # Sprint 1, раздел 4: выборочная пересборка отставших задач. Очередь
    # finance та же, что у полной пересборки, — документный backlog
    # продолжает идти своим чередом.
    "app.tasks.canonical_tasks.rebuild_stale_canonical": {"queue": "finance"},
    "app.tasks.maintenance_tasks.ping": {"queue": "default"},
    "app.tasks.maintenance_tasks.heartbeat": {"queue": "default"},
    "app.tasks.maintenance_tasks.detect_stalled_syncs": {"queue": "default"},
    # GATE E.4C.2, раздел 14: уборка артефактов — default. Она короткая и
    # редкая (раз в 10 минут), отдельная очередь ей не нужна, но маршрут
    # обязан быть ЯВНЫМ: без него задача уходит в очередь по умолчанию
    # молча, и это ловит test_all_registered_tasks_have_explicit_routes.
    "app.tasks.maintenance_tasks.cleanup_artifacts_task": {"queue": "default"},
    "app.tasks.maintenance_tasks.expire_stale_invites_task": {"queue": "default"},
    # GATE E.4D.1C.2. Обнаружение форм и сверка шаблонов идут в очередь
    # sync намеренно: обе упираются в Pyrus API (сверка — это GET
    # /forms/{id} на каждую из 115 форм), а лимит запросов общий на
    # учётную запись. На отдельной очереди они давили бы на Pyrus
    # параллельно с синхронизацией; на общей — встают за ней в очередь.
    "app.tasks.discovery_tasks.scheduled_form_discovery": {"queue": "sync"},
    "app.tasks.discovery_tasks.scheduled_schema_drift_scan": {"queue": "sync"},
    # Переиндексация — чистая работа с БД, для неё есть отдельная очередь
    # индексации с живым потребителем (worker_documents).
    "app.tasks.incremental_tasks.incremental_search_reindex": {"queue": "document_index"},
    # Обнаружение вложений заводит метаданные для документного конвейера —
    # логично в ту же очередь, где этот конвейер и работает.
    "app.tasks.incremental_tasks.incremental_document_discovery": {"queue": "document_download"},
}
celery_app.conf.task_default_queue = "default"

celery_app.conf.beat_schedule = {
    # Sprint 1, раздел 4: страховка на случай, если пересборка после
    # инкремента не отработала. Каждые пять минут дёшево: выборка берёт
    # только задачи, чей canonical реально старше raw, и при пустом
    # результате не делает ничего.
    "rebuild-stale-canonical": {
        "task": "app.tasks.canonical_tasks.rebuild_stale_canonical",
        "schedule": crontab(minute="*/5"),
    },
    # GATE E.4C.2, раздел 14: уборка просроченных выгрузок. TTL ссылки —
    # 15 минут, поэтому раз в 10 минут достаточно, чтобы файлы не лежали
    # заметно дольше срока, и при этом не создаёт лишней нагрузки.
    "artifact-cleanup": {
        "task": "app.tasks.maintenance_tasks.cleanup_artifacts_task",
        "schedule": crontab(minute="*/10"),
    },
    "heartbeat-every-minute": {
        "task": "app.tasks.maintenance_tasks.heartbeat",
        "schedule": 60.0,
    },
    # Раздел G3B-5 Этапа G3: watchdog для sync без прогресса — найдено живым
    # инцидентом (обрыв SSH оставил зависший процесс + неосвобождённую
    # блокировку на 30 минут TTL). 3 минуты — компромисс между быстрым
    # обнаружением и ложными срабатываниями на медленных, но живых страницах
    # (см. heartbeat в execute_run(), обновляется на каждой странице).
    "detect-stalled-syncs": {
        "task": "app.tasks.maintenance_tasks.detect_stalled_syncs",
        "schedule": 180.0,
    },
    # Этап G6.6A, раздел 12: гигиена статуса приглашений (не единственная
    # линия защиты — real-time-гейт уже есть в query_scope.py, см.
    # app/tasks/maintenance_tasks.py::expire_stale_invites_task).
    "expire-stale-invites": {
        "task": "app.tasks.maintenance_tasks.expire_stale_invites_task",
        "schedule": 300.0,
    },
    # Раздел G3B-14 Этапа G3: staggered-расписание incremental sync по
    # tier — минуты подобраны так, чтобы циклы НЕ стартовали одновременно
    # (раздел 14: "не запускай десятки источников в одну минуту"). Per-source
    # Redis-блокировка (SyncSourceLock) и heartbeat/watchdog уже защищают от
    # наложения и зависаний — см. app/services/sync/schedule.py,
    # app/tasks/sync_tasks.py::run_tier_incremental_sync_task.
    "tier-sync-critical": {
        "task": "app.tasks.sync_tasks.run_tier_incremental_sync",
        "schedule": crontab(minute="*/5"),
        "args": ("critical",),
    },
    "tier-sync-leadership": {
        "task": "app.tasks.sync_tasks.run_tier_incremental_sync",
        "schedule": crontab(minute="2,12,22,32,42,52"),
        "args": ("leadership",),
    },
    "tier-sync-wave3": {
        "task": "app.tasks.sync_tasks.run_tier_incremental_sync",
        "schedule": crontab(minute="4,19,34,49"),
        "args": ("wave3",),
    },
    "tier-sync-wave4": {
        "task": "app.tasks.sync_tasks.run_tier_incremental_sync",
        "schedule": crontab(minute="9,24,39,54"),
        "args": ("wave4",),
    },
    "tier-sync-low-activity": {
        "task": "app.tasks.sync_tasks.run_tier_incremental_sync",
        "schedule": crontab(minute="44", hour="*/1"),
        "args": ("low_activity",),
    },
    # Раздел 2 Этапа "Единый Hub 1.0": низкочастотная (раз в час, минута 14
    # — не совпадает ни с одним tier-sync-*/document-backlog-*) проверка
    # raw_sync_enabled-источников вне tier-sync (архив/дубли/пустые/
    # pending_business_review, 56 из 107) — "менее частая проверка, но
    # автоматически обнаруживай появление новых задач".
    "raw-reconciliation-sync": {
        "task": "app.tasks.sync_tasks.run_raw_reconciliation",
        "schedule": crontab(minute="14", hour="*/1"),
    },
    # Продолжение Этапа G4, раздел 17: staggered-расписание документного
    # backlog по тем же принципам, что и tier-sync выше — минуты подобраны,
    # чтобы НЕ совпадать ни друг с другом, ни с tier-sync-* задачами.
    # Новые документы активных задач получают приоритет в очереди.
    # Сквозные проходы с курсором. Инкрементальные обходчики берут
    # «первые N самых свежих» и потому имеют постоянную слепую зону:
    # Старые задачи с уже известными документами тоже должны периодически
    # проходить discovery: новое вложение может появиться позже.
    # Эти проходы идут по id и после конца начинают круг заново, поэтому
    # ни одна задача не остаётся без очереди сколь угодно долго.
    "document-discovery-sweep": {
        "task": "app.tasks.sweep_tasks.document_discovery_sweep",
        "schedule": crontab(minute="*/5"),
        "kwargs": {"limit": 200},
    },
    "history-sweep": {
        "task": "app.tasks.sweep_tasks.history_sweep",
        "schedule": crontab(minute="*/10"),
        "kwargs": {"limit": 300},
    },
    "document-backlog-internal": {
        "task": "app.tasks.document_tasks.process_document_backlog",
        "schedule": crontab(minute="*/6"),
        "args": ("documents-internal",),
    },
    # confidential (Wave 1/2) — раздел 17: "каждые 30 минут".
    "document-backlog-confidential": {
        "task": "app.tasks.document_tasks.process_document_backlog",
        "schedule": crontab(minute="*/10"),
        "args": ("documents-confidential",),
    },
    # restricted (Wave 3) — раздел 17: "каждый час".
    "document-backlog-restricted": {
        "task": "app.tasks.document_tasks.process_document_backlog",
        "schedule": crontab(minute="*/10"),
        "args": ("documents-restricted",),
    },
    # highly_restricted (Wave 4) — раздел 17: "каждый час со смещением".
    "document-backlog-highly-restricted": {
        "task": "app.tasks.document_tasks.process_document_backlog",
        # 2026-09-26: было crontab(minute="47", hour="*/1") — 50 файлов в час.
        # В очереди highly_restricted стояло 10 112 сканов (кадровые формы),
        # то есть 200 часов. Замер живой волны: 100 файлов за 15 минут, пик
        # памяти worker_documents 915 МБ при лимите 1.56 ГБ. Волна короче
        # интервала, пересечений нет; выше не поднимаем — у этой ВМ уже был
        # host-level OOM, а worker_documents самый тяжёлый по памяти.
        "schedule": crontab(minute="*/5"),
        "args": ("documents-highly-restricted",),
    },
    "knowledge-base-sync": {
        "task": "app.tasks.document_tasks.sync_knowledge_base_scheduled",
        "schedule": crontab(minute="22,52"),
    },
    "document-stalled-watchdog": {
        "task": "app.tasks.document_tasks.detect_stalled_documents",
        "schedule": 300.0,
    },
    "document-preflight-alert": {
        "task": "app.tasks.document_tasks.document_preflight_alert",
        "schedule": crontab(minute="*/30"),
    },
    # Этап G5C, раздел 23: раз в час, минута 57 — не совпадает ни с одной
    # существующей задачей (см. комментарии выше про staggered-расписание).
    # Marts/executive_overview НЕ материализованы — читают canonical facts
    # напрямую, поэтому обновлять нужно только сами факты.
    "canonical-facts-refresh": {
        "task": "app.tasks.canonical_tasks.refresh_canonical_facts",
        "schedule": crontab(minute="57"),
    },
    # GATE E.4D.1C.2, раздел 6: обнаружение форм было ручной командой, и
    # last_discovered_at расходился на неделю — форма, заведённая в Pyrus
    # сегодня, попадала в Hub только когда кто-то вспоминал запустить
    # discover-pyrus. Раз в час, минута 27: свободна от остальных задач
    # (см. staggered-расписание выше).
    "form-discovery": {
        "task": "app.tasks.discovery_tasks.scheduled_form_discovery",
        "schedule": crontab(minute="27"),
    },
    # Раздел 5: сверка шаблонов дороже обнаружения — это GET /forms/{id}
    # на каждую форму, поэтому реже и в стороне от пиков синхронизации.
    "schema-drift-scan": {
        "task": "app.tasks.discovery_tasks.scheduled_schema_drift_scan",
        "schedule": crontab(minute="41", hour="*/6"),
    },
    # Разделы 10/11: обе функции существовали, но вызывались только из CLI,
    # поэтому новые задачи не попадали ни в поиск, ни в документный
    # конвейер. Каждый прогон берёт ограниченную порцию — это догоняющая
    # обработка, а не исторический backfill.
    "incremental-search-reindex": {
        "task": "app.tasks.incremental_tasks.incremental_search_reindex",
        "schedule": crontab(minute="*/6"),
    },
    "incremental-document-discovery": {
        "task": "app.tasks.incremental_tasks.incremental_document_discovery",
        "schedule": crontab(minute="3,33"),
    },
}

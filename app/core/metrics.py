from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

HTTP_REQUESTS_TOTAL = Counter(
    "http_requests_total",
    "Общее количество HTTP-запросов к API",
    ["method", "path", "status_code"],
)

HTTP_REQUEST_DURATION_SECONDS = Histogram(
    "http_request_duration_seconds",
    "Время обработки HTTP-запроса",
    ["method", "path"],
)

CELERY_TASKS_TOTAL = Counter(
    "celery_tasks_total",
    "Общее количество выполненных фоновых задач",
    ["task_name", "status"],
)

# --- Pyrus API client ---
# ВАЖНО: task_id никогда не используется как label (см. docs/SECURITY.md).

PYRUS_API_REQUESTS_TOTAL = Counter(
    "pyrus_api_requests_total",
    "Общее количество запросов к Pyrus API",
    ["method", "endpoint", "status_code"],
)

PYRUS_RATE_LIMIT_REMAINING = Gauge(
    "pyrus_rate_limit_remaining",
    "Последнее значение заголовка X-RateLimit-Remaining от Pyrus API",
)

PYRUS_AUTH_REFRESH_TOTAL = Counter(
    "pyrus_auth_refresh_total",
    "Количество повторных авторизаций Pyrus (после 401)",
)

# --- Синхронизация ---

SYNC_RUNS_TOTAL = Counter(
    "sync_runs_total",
    "Общее количество запусков синхронизации",
    ["sync_type", "status"],
)

SYNC_RUN_DURATION_SECONDS = Histogram(
    "sync_run_duration_seconds",
    "Длительность одного запуска синхронизации",
    ["sync_type"],
    buckets=(1, 5, 15, 30, 60, 120, 300, 600, 1800, 3600, 7200),
)

SYNC_TASKS_RECEIVED_TOTAL = Counter(
    "sync_tasks_received_total", "Задач получено из register (включая инклюзивные дубли)"
)
SYNC_TASKS_CREATED_TOTAL = Counter("sync_tasks_created_total", "Новых задач создано в БД")
SYNC_TASKS_UPDATED_TOTAL = Counter("sync_tasks_updated_total", "Существующих задач обновлено")
SYNC_TASKS_SKIPPED_TOTAL = Counter(
    "sync_tasks_skipped_total", "Задач пропущено (не изменились с прошлого sync)"
)
SYNC_ERRORS_TOTAL = Counter(
    "sync_errors_total", "Ошибок при обработке отдельных задач (per-task recoverable)"
)
SYNC_PAGINATION_NO_PROGRESS_TOTAL = Counter(
    "sync_pagination_no_progress_total",
    "Случаев остановки sync из-за отсутствия прогресса пагинации",
)


# --- OpenAI / анализ ---
# ВАЖНО: task_id никогда не используется как label.

OPENAI_REQUESTS_TOTAL = Counter(
    "openai_requests_total", "Запросы к OpenAI API", ["model", "status"]
)
OPENAI_REQUEST_DURATION_SECONDS = Histogram(
    "openai_request_duration_seconds",
    "Длительность запроса к OpenAI API",
    ["model"],
    buckets=(0.5, 1, 2, 5, 10, 20, 30, 60, 120),
)
OPENAI_INPUT_TOKENS_TOTAL = Counter(
    "openai_input_tokens_total", "Суммарно input tokens", ["model"]
)
OPENAI_OUTPUT_TOKENS_TOTAL = Counter(
    "openai_output_tokens_total", "Суммарно output tokens", ["model"]
)

ANALYSIS_JOBS_TOTAL = Counter(
    "analysis_jobs_total", "Запусков анализа задач", ["status"]
)
ANALYSIS_JOBS_FAILED_TOTAL = Counter(
    "analysis_jobs_failed_total", "Анализов, завершившихся ошибкой OpenAI"
)
ANALYSIS_VALIDATION_FAILED_TOTAL = Counter(
    "analysis_validation_failed_total",
    "Structured output прошёл от OpenAI, но не прошёл локальную валидацию",
)
ANALYSIS_REDACTION_BLOCKED_TOTAL = Counter(
    "analysis_redaction_blocked_total",
    "Анализ заблокирован из-за обнаруженной утечки в payload перед отправкой",
)


# --- Документный контур (продолжение Этапа G4, раздел 25) ---
# ВАЖНО: document_id никогда не используется как label — те же причины,
# что и для task_id выше (кардинальность + утечка внутренних идентификаторов).

DOCUMENTS_DISCOVERED_TOTAL = Counter(
    "documents_discovered_total", "Документов обнаружено в metadata-инвентаре"
)
DOCUMENTS_DOWNLOADED_TOTAL = Counter(
    "documents_downloaded_total", "Документов успешно скачано", ["sensitivity"]
)
DOCUMENTS_DUPLICATE_TOTAL = Counter(
    "documents_duplicate_total", "Документов с уже существующим sha256 (дедупликация)"
)
DOCUMENTS_SCAN_CLEAN_TOTAL = Counter("documents_scan_clean_total", "Файлов прошли ClamAV с результатом CLEAN")
DOCUMENTS_SCAN_INFECTED_TOTAL = Counter("documents_scan_infected_total", "Файлов помечены ClamAV как INFECTED")
DOCUMENTS_BLOCKED_TOTAL = Counter(
    "documents_blocked_total", "Файлов заблокировано без скачивания (подозрительное расширение)"
)
DOCUMENTS_EXTRACTED_TOTAL = Counter(
    "documents_extracted_total", "Документов успешно извлечено", ["format"]
)
DOCUMENTS_OCR_TOTAL = Counter("documents_ocr_total", "Страниц/изображений обработано OCR")
DOCUMENTS_FAILED_TOTAL = Counter("documents_failed_total", "Документов завершились статусом FAILED", ["stage"])
DOCUMENT_BYTES_STORED = Gauge("document_bytes_stored", "Текущий объём зашифрованного хранилища документов, байт")
DOCUMENT_STORAGE_QUOTA_REMAINING_BYTES = Gauge(
    "document_storage_quota_remaining_bytes", "Остаток квоты хранилища документов, байт"
)
DOCUMENT_QUEUE_DEPTH = Gauge("document_queue_depth", "Документов в статусе DISCOVERED, ожидают backlog", ["sensitivity"])
DOCUMENT_PROCESSING_DURATION_SECONDS = Histogram(
    "document_processing_duration_seconds", "Время полной обработки одного документа (download..ready)"
)
KNOWLEDGE_ARTICLES_TOTAL = Gauge("knowledge_articles_total", "Текущее количество статей Базы знаний", ["sync_status"])
DOCUMENT_SEARCH_QUERIES_TOTAL = Counter(
    "document_search_queries_total", "Запросов полнотекстового поиска по документам"
)


# --- GATE E.4C.2, раздел 15: выдача файлов владельцу -----------------------
#
# Инцидент ARTIFACT_CONTENT_MISSING обнаружился только тогда, когда
# владелец нажал на ссылку: со стороны Hub всё выглядело успешным —
# артефакт создан, URL возвращён. Счётчик created БЕЗ счётчика
# download_success как раз и означает «ссылки выдаются, но не работают».
ARTIFACT_CREATED_TOTAL = Counter(
    "artifact_created_total", "Создано артефактов выгрузки", ["purpose"]
)
ARTIFACT_READY_TOTAL = Counter(
    "artifact_ready_total", "Артефактов доведено до статуса READY", ["purpose"]
)
ARTIFACT_PERSISTENCE_FAILED_TOTAL = Counter(
    "artifact_persistence_failed_total", "Отказов сохранения артефакта", ["reason"]
)
ARTIFACT_MISSING_TOTAL = Counter(
    "artifact_missing_total", "Обращений к артефакту с пропавшим содержимым", ["reason"]
)
ARTIFACT_DOWNLOAD_SUCCESS_TOTAL = Counter(
    "artifact_download_success_total", "Успешных скачиваний артефакта"
)
ARTIFACT_DOWNLOAD_FAILED_TOTAL = Counter(
    "artifact_download_failed_total", "Неуспешных обращений за артефактом", ["reason"]
)
ARTIFACT_EXPIRED_TOTAL = Counter(
    "artifact_expired_total", "Артефактов удалено уборщиком по истечении TTL"
)
ARTIFACT_REVOKED_TOTAL = Counter("artifact_revoked_total", "Артефактов отозвано")
ARTIFACT_BYTES_STORED = Counter(
    "artifact_bytes_stored", "Суммарно записано байт артефактов"
)
ARTIFACT_STORAGE_USAGE_BYTES = Gauge(
    "artifact_storage_usage_bytes", "Занято байт в хранилище артефактов"
)


# --- GATE E.4D.1C.2, раздел 12: наблюдаемость дрейфа и обнаружения -------
#
# Запись в лог операционной наблюдаемостью не является: строчку в логе
# никто не увидит, пока не пойдёт её искать. Эти показатели снимаются
# /metrics и потому попадают в те же дашборды и алерты, что остальное.
SCHEMA_DRIFT_EVENTS_TOTAL = Counter(
    "schema_drift_events_total",
    "Событий дрейфа шаблонов форм, записано",
    ["drift_class"],
)
SCHEMA_DRIFT_OPEN = Gauge(
    "schema_drift_open",
    "Неразобранных событий дрейфа шаблонов",
)
SOURCES_DISCOVERED_TOTAL = Counter(
    "sources_discovered_total",
    "Новых источников Pyrus обнаружено плановым обходом",
)
SOURCE_ACCESS_LOST = Gauge(
    "source_access_lost",
    "Источников, синхронизация которых падает по отказу доступа Pyrus",
)
UNMAPPED_FIELD_OPEN = Gauge(
    "unmapped_field_open",
    "Новых полей форм без подтверждённого маппинга",
)

TASKS_REINDEXED_TOTAL = Counter(
    "tasks_reindexed_total", "Задач переиндексировано догоняющей обработкой"
)
SEARCH_INDEX_MISSING = Gauge(
    "search_index_missing", "Задач без строки поискового индекса"
)


def render_metrics() -> tuple[bytes, str]:
    return generate_latest(), CONTENT_TYPE_LATEST

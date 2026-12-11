import enum


class SourceType(str, enum.Enum):
    FORM = "form"
    LIST = "list"
    BACKUP = "backup"
    INBOX = "inbox"  # раздел G3B-9 Этапа G3: GET /inbox текущей технической учётной записи


class Sensitivity(str, enum.Enum):
    PUBLIC = "public"
    INTERNAL = "internal"
    CONFIDENTIAL = "confidential"
    RESTRICTED = "restricted"
    HIGHLY_RESTRICTED = "highly_restricted"


class SourceGovernanceStatus(str, enum.Enum):
    """Жизненный цикл источника при переходе от первоначальной настройки к
    корпоративной
    системе (раздел 6 мастер-промпта Этапа G). Отдельно от `enabled`
    (техническое включение синхронизации) — governance-статус про то,
    прошёл ли источник ручной разбор перед подключением."""

    DISCOVERED = "discovered"
    PENDING_REVIEW = "pending_review"  # = pending_owner_decision (раздел G3B-6)
    APPROVED_ACTIVE = "approved_active"  # = approved_local_sync (раздел G3B-6)
    EXCLUDED_DEPRECATED = "excluded_deprecated"
    EXCLUDED_SENSITIVE = "excluded_sensitive"
    # Новые значения — раздел G3B-6 Этапа G3: approved_active/pending_review
    # уже покрывают approved_local_sync/pending_owner_decision по смыслу
    # (переименование колонки не делалось — риск затронуть много
    # существующих потребителей ради только косметики), но "дубликат" и
    # "требует пользовательской роли" — качественно новые состояния, не
    # выразимые существующими значениями.
    EXCLUDED_DUPLICATE = "excluded_duplicate"
    REQUIRES_ROLE_ACCESS = "requires_role_access"
    SYNCING = "syncing"
    READY = "ready"
    ERROR = "error"
    # Этап G6.6, раздел 5: расширенный набор статусов для полного триажа
    # 107 источников. Значения ниже — additive (varchar-backed,
    # native_enum=False), без миграции; ни один существующий источник не
    # переведён в них автоматически — присвоение только по явному решению
    # владельца (см. docs/PYRUS_SOURCE_CATALOG_FINAL.md).
    APPROVED_LOW_ACTIVITY = "approved_low_activity"
    PENDING_BUSINESS_REVIEW = "pending_business_review"
    EXCLUDED_EMPTY = "excluded_empty"
    EXCLUDED_TEST = "excluded_test"
    EXCLUDED_ARCHIVE = "excluded_archive"
    EXCLUDED_NO_ACCESS = "excluded_no_access"
    BLOCKED = "blocked"


class SyncType(str, enum.Enum):
    HISTORICAL = "historical"
    INCREMENTAL = "incremental"


class SyncStatus(str, enum.Enum):
    # QUEUED/STALLED — раздел G3B-5 Этапа G3 (устойчивость длинных sync):
    # QUEUED — SyncRun создан, ждёт Celery worker; STALLED — heartbeat не
    # обновлялся дольше порога watchdog (app/tasks/maintenance_tasks.py).
    QUEUED = "queued"
    RUNNING = "running"
    STALLED = "stalled"
    SUCCESS = "success"
    FAILED = "failed"
    PARTIAL = "partial"


class Completeness(str, enum.Enum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    INCOMPLETE = "incomplete"
    UNKNOWN = "unknown"


class CatalogAccessStatus(str, enum.Enum):
    """GATE D: живым тестом подтверждено, что GET /catalogs/{id} отвечает 403
    для справочников с deleted=True в списке /catalogs — DELETED_INACCESSIBLE
    отличает этот легитимный, ожидаемый исход от реальной ошибки (ERROR)."""

    ACCESSIBLE = "accessible"
    DELETED_INACCESSIBLE = "deleted_inaccessible"
    ERROR = "error"


class WebhookStatus(str, enum.Enum):
    RECEIVED = "received"
    PROCESSED = "processed"
    FAILED = "failed"
    DUPLICATE = "duplicate"


class WritebackStatus(str, enum.Enum):
    DRAFT = "draft"
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    SENT = "sent"
    FAILED = "failed"


class AnalysisJobStatus(str, enum.Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    RETRYABLE = "retryable"
    BLOCKED_BY_REDACTION = "blocked_by_redaction"
    VALIDATION_FAILED = "validation_failed"
    STALE = "stale"


class AnalysisRating(str, enum.Enum):
    CORRECT = "correct"
    PARTIALLY_CORRECT = "partially_correct"
    INCORRECT = "incorrect"


class ChunkType(str, enum.Enum):
    TASK_SUMMARY = "task_summary"
    COMMENT = "comment"
    ANALYSIS_RESULT = "analysis_result"


class DocumentPipelineStatus(str, enum.Enum):
    """Раздел G4/8: жизненный цикл документа от обнаружения metadata до
    готовности. До CLEAN файл не участвует в поиске/Web UI download/ChatGPT/
    extraction (раздел 8)."""

    DISCOVERED = "discovered"
    QUEUED = "queued"
    DOWNLOADING = "downloading"
    DOWNLOADED = "downloaded"
    QUARANTINED = "quarantined"
    SCANNING = "scanning"
    CLEAN = "clean"
    INFECTED = "infected"
    BLOCKED = "blocked"
    EXTRACTING = "extracting"
    READY = "ready"
    FAILED = "failed"


class DocumentScanStatus(str, enum.Enum):
    NOT_SCANNED = "not_scanned"
    SCANNING = "scanning"
    CLEAN = "clean"
    INFECTED = "infected"
    SCAN_UNAVAILABLE = "scan_unavailable"


class DocumentExtractionStatus(str, enum.Enum):
    NOT_STARTED = "not_started"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    FAILED = "failed"
    UNSUPPORTED_FORMAT = "unsupported_format"
    # Продолжение Этапа G4, раздел 11 — легитимные, не-баговые исходы:
    # владелец должен принять решение (пароль) или файл объективно не
    # содержит данных для извлечения (пуст/повреждён).
    PASSWORD_REQUIRED = "password_required"
    CORRUPTED = "corrupted"
    EMPTY = "empty"


class DocumentSourceType(str, enum.Enum):
    """Откуда взят документ — раздел G4/6 (task_id/comment_id/field_id
    относятся к TASK, knowledge_article_id — к статье Базы знаний)."""

    TASK_FIELD = "task_field"
    TASK_COMMENT = "task_comment"
    KNOWLEDGE_ARTICLE = "knowledge_article"


class FragmentType(str, enum.Enum):
    PAGE = "page"
    PARAGRAPH = "paragraph"
    TABLE = "table"
    HEADING = "heading"
    SLIDE = "slide"
    SHEET_TABLE = "sheet_table"
    ROW_RANGE = "row_range"

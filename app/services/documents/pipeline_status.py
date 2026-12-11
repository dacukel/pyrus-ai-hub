"""GATE D, раздел 5/14: состояние документного конвейера с ЧЕСТНОЙ оценкой
скорости и остатка.

ETA считается по фактически наблюдённой скорости за последние окна (1/6/24
часа), а не по номинальной пропускной способности расписания: реальная
скорость зависит от размера файлов, доли OCR и конкуренции за CPU, и
номинал систематически врёт. Если за окном нет ни одного завершённого
документа — возвращаем None, а не делим на ноль и не выдумываем оптимизм.

Стадии vision/embeddings/summarization ещё не реализованы (GATE D разделы
9/10/15/16). Они присутствуют в ответе с нулями и явным флагом
implemented=false, чтобы отличать «стадия не построена» от «стадия
построена, но ничего не обработано» — это разные вещи для планирования.
"""

import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

# Терминальные статусы: документ больше не ждёт обработки. INFECTED/BLOCKED
# — тоже терминальные, это законченный исход, а не сбой конвейера.
#
# В БД значения лежат в ВЕРХНЕМ регистре: колонка объявлена как
# Enum(..., native_enum=False), а SQLAlchemy по умолчанию пишет ИМЯ члена
# перечисления ("READY"), а не его value ("ready"). Сравнение в нижнем
# регистре молча давало 0 совпадений — конвейер выглядел остановившимся,
# хотя работал (найдено живой проверкой: READY обновлялся 5 минут назад,
# а throughput показывал None по всем окнам). Тот же класс ошибки, что уже
# ловился в этой сессии на governance_status и catalog access_status.
TERMINAL_STATUSES = ("READY", "FAILED", "INFECTED", "BLOCKED")

# Пороги чекпойнтов из мастер-промпта (доля документов с терминальным
# статусом от всех обнаруженных).
_CHECKPOINTS = ((100, "D100"), (50, "D50"), (10, "D10"))


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _rate_per_hour(db: Session, hours: int) -> float | None:
    """Документов, дошедших до терминального статуса за окно."""
    row = db.execute(
        text(
            """
            SELECT count(*) AS done
            FROM documents
            WHERE download_status = ANY(:terminal)
              AND updated_at > now() - make_interval(hours => :hours)
            """
        ),
        {"terminal": list(TERMINAL_STATUSES), "hours": hours},
    ).mappings().one()
    done = int(row["done"] or 0)
    return round(done / hours, 1) if done else None



# --- GATE E.4, раздел 15: реальные очереди и воркеры ------------------------
#
# До сих пор в ответе была одна цифра, которую легко принять за глубину
# очереди Celery, хотя считалась она по СТАТУСАМ ДОКУМЕНТОВ в БД. Это
# разные вещи: документ может быть DISCOVERED и не стоять ни в какой
# очереди. Разделяем явно и берём очереди из Redis, а воркеров — из
# Celery inspect.

CELERY_QUEUES = (
    "sync", "reconciliation", "document_download", "document_extract",
    "ocr", "vision", "embeddings", "document_ai", "document_index",
    "finance", "default",
)


def get_celery_queue_depths() -> dict[str, int | None]:
    """Длина каждой очереди в брокере. None — измерить не удалось.

    None и 0 — разные ответы: «очередь пуста» и «не смогли спросить».
    """
    depths: dict[str, int | None] = {}
    try:
        from app.celery_app import celery_app

        with celery_app.connection_or_acquire() as conn:
            client = conn.default_channel.client
            for queue in CELERY_QUEUES:
                try:
                    depths[queue] = int(client.llen(queue))
                except Exception:  # noqa: BLE001
                    depths[queue] = None
    except Exception:  # noqa: BLE001
        depths = dict.fromkeys(CELERY_QUEUES)
    return depths


def get_active_workers() -> list[dict]:
    """Живые воркеры Celery: имя, очереди, активные задачи."""
    try:
        from app.celery_app import celery_app

        inspector = celery_app.control.inspect(timeout=3.0)
        active = inspector.active() or {}
        queues = inspector.active_queues() or {}
        stats = inspector.stats() or {}
    except Exception:  # noqa: BLE001
        return []

    observed_at = datetime.datetime.now(datetime.UTC).isoformat()
    workers = []
    for name in sorted(set(active) | set(queues) | set(stats)):
        tasks = active.get(name) or []
        worker_stats = stats.get(name) or {}
        # GATE E.4B, раздел 10: раньше сюда клали stats["clock"] под именем
        # last_heartbeat, и владелец видел «16844» там, где ожидал время.
        # Это логические часы Celery (счётчик событий), а не отметка
        # времени. Называем вещи своими именами и честно сообщаем, что
        # настоящего heartbeat в inspect нет.
        logical_clock = worker_stats.get("clock")
        heartbeat_at: str | None = None
        heartbeat_reason: str | None = "CELERY_INSPECT_HAS_NO_TIMESTAMP"
        raw_heartbeat = worker_stats.get("heartbeat") or worker_stats.get("utcoffset_heartbeat")
        if isinstance(raw_heartbeat, int | float):
            try:
                heartbeat_at = datetime.datetime.fromtimestamp(
                    float(raw_heartbeat), tz=datetime.UTC
                ).isoformat()
                heartbeat_reason = None
            except (OverflowError, OSError, ValueError):
                heartbeat_at = None

        workers.append({
            "worker_name": name,
            "queues": sorted({q.get("name") for q in (queues.get(name) or []) if q.get("name")}),
            "active_task_count": len(tasks),
            "current_task_types": sorted({t.get("name") for t in tasks if t.get("name")}),
            "celery_logical_clock": logical_clock,
            "inspection_observed_at": observed_at,
            "last_heartbeat_at": heartbeat_at,
            "heartbeat_reason": heartbeat_reason,
        })
    return workers



def _document_state_counts(db: Session) -> dict[str, int]:
    """Счётчики по фактическим статусам документов, как они есть в БД."""
    rows = db.execute(
        text("SELECT download_status, count(*) FROM documents GROUP BY 1")
    ).all()
    return {str(status): int(n) for status, n in rows}


def get_pipeline_status(db: Session) -> dict[str, Any]:
    from app.services.documents.metrics import get_document_metrics

    metrics = get_document_metrics(db)
    by_status = {
        r["download_status"]: int(r["n"])
        for r in db.execute(
            text("SELECT download_status, count(*) AS n FROM documents GROUP BY download_status")
        ).mappings()
    }
    # Ключи приходят как значения enum в верхнем регистре — нормализуем.
    by_status = {str(k).lower(): v for k, v in by_status.items()}
    total = sum(by_status.values())
    terminal = sum(by_status.get(s.lower(), 0) for s in TERMINAL_STATUSES)
    # ``remaining`` is the actionable queue, not "all rows that are not
    # terminal". Failed/unsupported/quarantined outcomes must not inflate ETA.
    remaining = int(metrics["pending"])

    rates = {
        "documents_per_hour_1h": metrics["throughput_per_hour_1h"],
        "documents_per_hour_6h": metrics["throughput_per_hour_6h"],
        "documents_per_hour_24h": metrics["throughput_per_hour_24h"],
    }
    eta_hours = metrics["backlog_eta_hours"]
    eta_at = (
        (_now() + datetime.timedelta(hours=eta_hours)).isoformat()
        if eta_hours is not None else None
    )

    processed_share = metrics["coverage_percent"]
    checkpoint = next((name for pct, name in _CHECKPOINTS if processed_share >= pct), "D0")

    failed_total = metrics["failed"]
    failure_rate = round(failed_total / terminal * 100, 2) if terminal else None

    return {
        "calculated_at": _now().isoformat(),
        "documents_total": total,
        "terminal_status_count": terminal,
        "remaining": remaining,
        "processed_share_pct": round(processed_share, 2),
        "coverage_basis": metrics["coverage_basis"],
        "ready_count": metrics["ready"],
        "ready_share_pct": metrics["ready_percent"],
        "checkpoint": checkpoint,
        "by_status": by_status,
        "stages": {
            "downloaded": metrics["downloaded"],
            "av_passed": metrics["av_passed"],
            "extracted": metrics["processed"],
            "ocr_completed": metrics["ocr_documents"],
            "ocr_pages": metrics["ocr_pages"],
            "indexed": metrics["indexed_documents"],
            "indexed_fragments": metrics["indexed_fragments"],
            "vision_completed": 0,
            "embedded": 0,
            "summarized": 0,
        },
        # Состояния ДОКУМЕНТОВ в БД — это не глубина очередей Celery.
        # Раньше одно число можно было принять за другое.
        "document_state_counts": _document_state_counts(db),
        "celery_queue_depth": get_celery_queue_depths(),
        "active_workers": get_active_workers(),
        "counts_note": (
            "document_state_counts — статусы документов в БД. "
            "celery_queue_depth — реальная длина очередей в брокере. "
            "Это РАЗНЫЕ величины: документ может быть DISCOVERED и не стоять "
            "ни в одной очереди. None в очереди означает «не удалось спросить», "
            "а не «пусто»."
        ),
        "stages_implemented": {
            "download": True, "extract": True, "ocr": True, "index": True,
            # Раздел 9/10/16: ещё не построены. Ноль здесь означает «стадии
            # нет», а не «стадия отработала вхолостую».
            "vision": False, "embeddings": False, "summarization": False,
        },
        "failed": failed_total,
        "unsupported": metrics["unsupported"],
        "encrypted": metrics["encrypted"],
        "quarantined": metrics["quarantined"],
        "infected": metrics["infected"],
        "failed_download": metrics["failed_download"],
        "failed_extract": metrics["failed_extract"],
        "pending": metrics["pending"],
        "oldest_pending_at": metrics["oldest_pending_at"],
        "failure_rate_pct": failure_rate,
        "throughput": rates,
        "estimated_remaining_hours": eta_hours,
        "estimated_completion_at": eta_at,
        "note": (
            "downloaded — это наличие сохранённого SHA-256, а processed — "
            "успешный extraction. coverage_percent считается от discovered, "
            "потому что Pyrus не отдаёт надёжный общий declared attachments. "
            "ETA рассчитан по фактической скорости успешного extraction за "
            "последнее непустое окно (1/6/24 ч), а не по номиналу расписания. "
            "None означает, что за окнами не завершился ни один документ — "
            "конвейер стоит, и это показывается честно. "
            "vision/embeddings/summarization: stages_implemented=false — "
            "стадии не построены, нули не означают простой."
        ),
    }

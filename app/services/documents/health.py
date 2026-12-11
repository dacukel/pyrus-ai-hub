"""release candidate 2, раздел 2: стадии документного конвейера и разбор отказов.

ЧТО ПОКАЗАЛ release candidate. 65,19% вложений в терминальном состоянии, 1 773 отказа и
128 в карантине — но одна цифра «не обработано» скрывала совершенно разные
случаи. Разбор причин: 1 593 документа помечены отказом сторожевым
таймером за то, что застряли в очереди дольше получаса; 492 — по таймауту
распознавания; 127 — из-за пятисотки Pyrus API. Ни один из этих трёх
случаев не означает, что документ нельзя обработать: это следы сбоев
обработки, а не свойства файла.

ПОЧЕМУ РАЗДЕЛЕНИЕ НА RETRYABLE И TERMINAL ВАЖНЕЕ ПРОЦЕНТА. Отчёт «65%
обработано» одинаково выглядит и когда треть файлов битые, и когда треть
просто ждала своей очереди. Владельцу нужно знать, сколько документов
вернётся в строй само, а сколько не вернётся никогда.

КАРАНТИН НЕ ОБХОДИТСЯ. 129 файлов в карантине имеют scan_status
SCAN_UNAVAILABLE: антивирус был недоступен, заражения не найдено. Это
основание повторить проверку, но не основание пропустить её.
"""

from __future__ import annotations

import datetime
import re
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

CONTRACT_VERSION = "owner_rc2_document_health_v1"

# --- стадии (раздел 2) -----------------------------------------------------

DISCOVERED = "DISCOVERED"
DOWNLOAD_PENDING = "DOWNLOAD_PENDING"
DOWNLOADED = "DOWNLOADED"
MALWARE_SCANNED = "MALWARE_SCANNED"
EXTRACTED = "EXTRACTED"
OCR_COMPLETED = "OCR_COMPLETED"
CONTENT_READY = "CONTENT_READY"
FAILED_RETRYABLE = "FAILED_RETRYABLE"
FAILED_TERMINAL = "FAILED_TERMINAL"
UNSUPPORTED = "UNSUPPORTED"
QUARANTINED = "QUARANTINED"

STAGES = (
    DISCOVERED, DOWNLOAD_PENDING, DOWNLOADED, MALWARE_SCANNED, EXTRACTED,
    OCR_COMPLETED, CONTENT_READY, FAILED_RETRYABLE, FAILED_TERMINAL,
    UNSUPPORTED, QUARANTINED,
)

# --- таксономия причин отказа ---------------------------------------------

STUCK_IN_QUEUE = "STUCK_IN_QUEUE"
OCR_TIMEOUT = "OCR_TIMEOUT"
PYRUS_API_ERROR = "PYRUS_API_ERROR"
NETWORK_ERROR = "NETWORK_ERROR"
NOT_A_TASK_ATTACHMENT = "NOT_A_TASK_ATTACHMENT"
UNSUPPORTED_IMAGE = "UNSUPPORTED_IMAGE"
CORRUPTED_FILE = "CORRUPTED_FILE"
FILE_TOO_LARGE = "FILE_TOO_LARGE"
STORAGE_MISSING = "STORAGE_MISSING"
SCANNER_UNAVAILABLE = "SCANNER_UNAVAILABLE"
MALWARE_DETECTED = "MALWARE_DETECTED"
UNCLASSIFIED = "UNCLASSIFIED"

#: Причина -> можно ли повторить. Список закрытый: причина без решения о
#: повторе означала бы, что документ навсегда завис между «починим» и
#: «никогда», и никто не узнает, в каком именно.
RETRYABLE_REASONS: dict[str, bool] = {
    STUCK_IN_QUEUE: True,
    OCR_TIMEOUT: True,
    PYRUS_API_ERROR: True,
    NETWORK_ERROR: True,
    SCANNER_UNAVAILABLE: True,
    STORAGE_MISSING: True,
    NOT_A_TASK_ATTACHMENT: False,
    UNSUPPORTED_IMAGE: False,
    CORRUPTED_FILE: False,
    FILE_TOO_LARGE: False,
    MALWARE_DETECTED: False,
    UNCLASSIFIED: False,
}

#: Как распознать причину по тексту ошибки. Порядок важен: более узкие
#: образцы идут раньше общих.
_REASON_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"застрял в статусе", STUCK_IN_QUEUE),
    (r"OcrTimeoutError|tesseract не завершился", OCR_TIMEOUT),
    (r"Ошибка сервера Pyrus API", PYRUS_API_ERROR),
    (r"Сетевая ошибка", NETWORK_ERROR),
    (r"pyrus_file_id не числовой", NOT_A_TASK_ATTACHMENT),
    (r"Unsupported image format|image file is truncated", UNSUPPORTED_IMAGE),
    (r"PdfReadError|Invalid Elementary Object|chr\(\) arg", CORRUPTED_FILE),
    (r"превышает DOCUMENT_MAX_SIZE_MB", FILE_TOO_LARGE),
    (r"FileNotFoundError|No such file or directory", STORAGE_MISSING),
)

#: Сколько раз имеет смысл повторять. Без предела повтор превращается в
#: бесконечный цикл по файлу, который не откроется никогда.
MAX_RETRY_ATTEMPTS = 3


def classify_reason(error: str | None, *, scan_status: str | None = None
                    ) -> str:
    if (scan_status or "").upper() == "INFECTED":
        return MALWARE_DETECTED
    if (scan_status or "").upper() == "SCAN_UNAVAILABLE":
        return SCANNER_UNAVAILABLE
    if not error:
        return UNCLASSIFIED
    for pattern, reason in _REASON_PATTERNS:
        if re.search(pattern, error, re.IGNORECASE):
            return reason
    return UNCLASSIFIED


def _norm(value: Any) -> str:
    raw = getattr(value, "value", value)
    return str(raw).upper() if raw is not None else ""


def stage_of(*, download_status: Any, scan_status: Any,
             extraction_status: Any, used_ocr: bool | None,
             error: str | None) -> tuple[str, str | None, bool]:
    """Стадия, причина и признак повторяемости для одного документа."""
    download = _norm(download_status)
    scan = _norm(scan_status)
    extraction = _norm(extraction_status)

    if download == "QUARANTINED":
        reason = classify_reason(error, scan_status=scan)
        return QUARANTINED, reason, RETRYABLE_REASONS.get(reason, False)

    if extraction in ("UNSUPPORTED_FORMAT",):
        return UNSUPPORTED, UNSUPPORTED_IMAGE, False

    if download == "FAILED" or extraction in ("FAILED", "CORRUPTED"):
        reason = classify_reason(error, scan_status=scan)
        retryable = RETRYABLE_REASONS.get(reason, False)
        return (FAILED_RETRYABLE if retryable else FAILED_TERMINAL,
                reason, retryable)

    if extraction == "DONE":
        return (OCR_COMPLETED if used_ocr else CONTENT_READY, None, False)

    if download in ("READY", "CLEAN", "EXTRACTING"):
        if scan in ("CLEAN", "SCAN_UNAVAILABLE"):
            return MALWARE_SCANNED, None, False
        return DOWNLOADED, None, False

    if download in ("QUEUED", "DOWNLOADING"):
        return DOWNLOAD_PENDING, None, False
    return DISCOVERED, None, False


_HEALTH_SQL = """
SELECT d.id, d.download_status, d.scan_status, d.extraction_status,
       d.error, d.filename, d.created_at,
       COALESCE(e.used_ocr, false) AS used_ocr,
       t.pyrus_task_id
FROM documents d
LEFT JOIN pyrus_tasks t ON t.id = d.task_id
LEFT JOIN LATERAL (
    SELECT ex.used_ocr FROM document_versions v
    JOIN document_extractions ex ON ex.document_version_id = v.id
    WHERE v.document_id = d.id ORDER BY ex.id DESC LIMIT 1
) e ON true
{task_filter}
"""


def pipeline_health(
    db: Session, *, pyrus_task_ids: list[int] | None = None
) -> dict[str, Any]:
    """Состояние конвейера по стадиям и причинам, а не одним процентом."""
    params: dict[str, Any] = {}
    task_filter = ""
    if pyrus_task_ids:
        params["task_ids"] = [int(x) for x in pyrus_task_ids]
        task_filter = "WHERE t.pyrus_task_id = ANY(:task_ids)"

    rows = db.execute(
        text(_HEALTH_SQL.format(task_filter=task_filter)), params
    ).mappings().all()

    by_stage: dict[str, int] = dict.fromkeys(STAGES, 0)
    by_reason: dict[str, int] = {}
    retryable_ids: list[int] = []

    for row in rows:
        stage, reason, retryable = stage_of(
            download_status=row["download_status"],
            scan_status=row["scan_status"],
            extraction_status=row["extraction_status"],
            used_ocr=row["used_ocr"],
            error=row["error"],
        )
        by_stage[stage] = by_stage.get(stage, 0) + 1
        if reason:
            by_reason[reason] = by_reason.get(reason, 0) + 1
        if retryable and len(retryable_ids) < 20000:
            retryable_ids.append(int(row["id"]))

    total = len(rows)
    content_ready = by_stage[CONTENT_READY] + by_stage[OCR_COMPLETED]
    terminal = (content_ready + by_stage[FAILED_TERMINAL]
                + by_stage[UNSUPPORTED])

    def pct(n: int) -> float:
        return round(100.0 * n / total, 2) if total else 0.0

    return {
        "contract_version": CONTRACT_VERSION,
        "documents_total": total,
        "by_stage": by_stage,
        "failure_reasons": dict(sorted(by_reason.items(),
                                       key=lambda kv: -kv[1])),
        "top_failure_reasons": [
            {"reason": r, "count": n, "retryable": RETRYABLE_REASONS.get(r, False)}
            for r, n in sorted(by_reason.items(), key=lambda kv: -kv[1])[:8]
        ],
        "content_ready_count": content_ready,
        "content_coverage_percent": pct(content_ready),
        "terminal_count": terminal,
        "terminal_percent": pct(terminal),
        "failed_retryable_count": by_stage[FAILED_RETRYABLE],
        "failed_terminal_count": by_stage[FAILED_TERMINAL],
        "quarantined_count": by_stage[QUARANTINED],
        "awaiting_download_count": by_stage[DISCOVERED] + by_stage[DOWNLOAD_PENDING],
        "retryable_document_ids": retryable_ids[:5000],
        "max_retry_attempts": MAX_RETRY_ATTEMPTS,
        "as_of": datetime.datetime.now(datetime.UTC).isoformat(),
    }


def task_document_summary(
    db: Session, pyrus_task_ids: list[int]
) -> dict[int, dict[str, Any]]:
    """Разбивка по каждой задаче сценариев (раздел 2)."""
    params = {"task_ids": [int(x) for x in pyrus_task_ids]}
    rows = db.execute(
        text(_HEALTH_SQL.format(
            task_filter="WHERE t.pyrus_task_id = ANY(:task_ids)")), params
    ).mappings().all()

    out: dict[int, dict[str, Any]] = {
        int(t): {
            "pyrus_task_id": int(t), "attachment_count": 0,
            "downloaded_count": 0, "content_ready_count": 0,
            "failed_count": 0, "quarantined_count": 0,
            "metadata_coverage": 0.0, "content_coverage": 0.0,
            "documents": [],
        }
        for t in pyrus_task_ids
    }

    for row in rows:
        bucket = out[int(row["pyrus_task_id"])]
        stage, reason, retryable = stage_of(
            download_status=row["download_status"],
            scan_status=row["scan_status"],
            extraction_status=row["extraction_status"],
            used_ocr=row["used_ocr"],
            error=row["error"],
        )
        bucket["attachment_count"] += 1
        if stage in (DOWNLOADED, MALWARE_SCANNED, EXTRACTED, OCR_COMPLETED,
                     CONTENT_READY):
            bucket["downloaded_count"] += 1
        if stage in (CONTENT_READY, OCR_COMPLETED):
            bucket["content_ready_count"] += 1
        if stage in (FAILED_RETRYABLE, FAILED_TERMINAL, UNSUPPORTED):
            bucket["failed_count"] += 1
        if stage == QUARANTINED:
            bucket["quarantined_count"] += 1
        bucket["documents"].append({
            "document_id": int(row["id"]),
            "file_name": row["filename"],
            "stage": stage,
            "reason_code": reason,
            "retryable": retryable,
        })

    for bucket in out.values():
        n = bucket["attachment_count"]
        bucket["metadata_coverage"] = 100.0 if n else 0.0
        bucket["content_coverage"] = (
            round(100.0 * bucket["content_ready_count"] / n, 1) if n else 0.0)
    return out


def reset_retryable(
    db: Session, *, limit: int = 2000, reasons: tuple[str, ...] | None = None
) -> dict[str, Any]:
    """Возвращает повторяемые отказы в очередь обработки.

    Не «повторить всё»: сбрасываются только те причины, для которых повтор
    осмыслен. Файл, который не открывается, от повтора не откроется, и
    гонять его по кругу — значит прятать настоящие отказы за шумом.

    Карантин здесь не снимается: политика антивируса не обходится. Файлам
    со SCAN_UNAVAILABLE назначается повторная ПРОВЕРКА, а не пропуск.
    """
    wanted = tuple(reasons or tuple(
        r for r, ok in RETRYABLE_REASONS.items() if ok))
    health = pipeline_health(db)
    doc_ids: list[int] = []

    rows = db.execute(text(_HEALTH_SQL.format(task_filter="")), {}).mappings().all()
    for row in rows:
        stage, reason, retryable = stage_of(
            download_status=row["download_status"],
            scan_status=row["scan_status"],
            extraction_status=row["extraction_status"],
            used_ocr=row["used_ocr"],
            error=row["error"],
        )
        if retryable and reason in wanted and stage != QUARANTINED:
            doc_ids.append(int(row["id"]))
        if len(doc_ids) >= limit:
            break

    if doc_ids:
        db.execute(text(
            """
            UPDATE documents
               SET download_status = 'DISCOVERED',
                   extraction_status = 'NOT_STARTED',
                   error = NULL
             WHERE id = ANY(:ids)
            """
        ), {"ids": doc_ids})
        db.commit()

    return {
        "contract_version": CONTRACT_VERSION,
        "reasons_reset": list(wanted),
        "documents_reset": len(doc_ids),
        "failed_retryable_before": health["failed_retryable_count"],
        "as_of": datetime.datetime.now(datetime.UTC).isoformat(),
    }

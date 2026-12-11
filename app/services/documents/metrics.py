"""Единые счётчики документного конвейера.

MCP ``get_sync_coverage`` и ``get_pipeline_status`` обязаны показывать одну
и ту же картину. Раньше один отчёт считал downloaded по ``READY/CLEAN``, а
другой выводил арифметическую разницу статусов. Это давало разные числа и
могло создать ложное впечатление, что конвейер теряет документы.

Здесь downloaded определяется по факту сохранённого SHA-256, processed — по
завершённому extraction, а очередь — по активным состояниям pipeline. Это
не смешивает наличие бинарника, прохождение AV и успешное извлечение текста.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session


def get_document_metrics(db: Session) -> dict[str, Any]:
    """Return canonical, cross-tool document pipeline counters."""

    row = db.execute(
        text(
            """
            SELECT
              count(*) AS discovered,
              count(*) FILTER (WHERE sha256 IS NOT NULL) AS downloaded,
              count(*) FILTER (WHERE scan_status = 'CLEAN') AS av_passed,
              count(*) FILTER (WHERE extraction_status = 'DONE') AS processed,
              count(*) FILTER (WHERE download_status IN
                ('DISCOVERED','QUEUED','DOWNLOADING','DOWNLOADED',
                 'QUARANTINED','SCANNING','EXTRACTING')) AS pending,
              count(*) FILTER (WHERE download_status = 'FAILED'
                               AND sha256 IS NULL) AS failed_download,
              count(*) FILTER (WHERE extraction_status = 'FAILED') AS failed_extract,
              count(*) FILTER (WHERE extraction_status = 'UNSUPPORTED_FORMAT') AS unsupported,
              count(*) FILTER (WHERE download_status = 'FAILED') AS failed,
              count(*) FILTER (WHERE download_status = 'QUARANTINED') AS quarantined,
              count(*) FILTER (WHERE download_status = 'INFECTED') AS infected,
              count(*) FILTER (WHERE download_status = 'BLOCKED') AS blocked,
              count(*) FILTER (WHERE download_status = 'READY') AS ready,
              count(*) FILTER (WHERE download_status IN
                ('DISCOVERED','QUEUED','DOWNLOADING','DOWNLOADED',
                 'QUARANTINED','SCANNING','EXTRACTING')) AS awaiting_work,
              min(created_at) FILTER (WHERE download_status IN
                ('DISCOVERED','QUEUED','DOWNLOADING','DOWNLOADED',
                 'QUARANTINED','SCANNING','EXTRACTING')) AS oldest_pending_at,
              count(DISTINCT root_file_id) FILTER (WHERE root_file_id IS NOT NULL)
                AS version_chains,
              count(*) FILTER (WHERE root_file_id IS NOT NULL)
                AS superseding_versions
            FROM documents
            """
        )
    ).mappings().one()

    extraction = db.execute(
        text(
            """
            SELECT
              count(*) FILTER (WHERE status = 'DONE') AS processed,
              count(*) FILTER (WHERE used_ocr) AS ocr_documents,
              coalesce(sum(page_count) FILTER (WHERE used_ocr), 0) AS ocr_pages,
              count(*) FILTER (WHERE status = 'FAILED') AS failed_extract,
              count(*) FILTER (WHERE status = 'UNSUPPORTED_FORMAT') AS unsupported,
              count(*) FILTER (WHERE status = 'PASSWORD_REQUIRED') AS encrypted
            FROM document_extractions
            """
        )
    ).mappings().one()

    indexed_documents = db.execute(
        text("SELECT count(DISTINCT document_version_id) FROM document_fragments")
    ).scalar() or 0
    indexed_fragments = db.execute(
        text("SELECT count(*) FROM document_fragments")
    ).scalar() or 0

    rates: dict[str, int | None] = {}
    for hours in (1, 6, 24):
        count = db.execute(
            text(
                "SELECT count(*) FROM documents "
                "WHERE extraction_status = 'DONE' "
                "AND updated_at > now() - make_interval(hours => :hours)"
            ),
            {"hours": hours},
        ).scalar() or 0
        rates[f"{hours}h"] = int(count / hours) if count else None

    effective_rate = next((rates[key] for key in ("1h", "6h", "24h") if rates[key]), None)
    pending = int(row["awaiting_work"] or 0)
    eta_hours = round(pending / effective_rate, 1) if effective_rate else None

    def iso(value: Any) -> str | None:
        return value.isoformat() if value is not None else None

    total = int(row["discovered"] or 0)
    processed = int(extraction["processed"] or 0)
    return {
        "discovered": total,
        "declared": None,
        "declared_available": False,
        "downloaded": int(row["downloaded"] or 0),
        "av_passed": int(row["av_passed"] or 0),
        "processed": processed,
        "ocr_documents": int(extraction["ocr_documents"] or 0),
        "ocr_pages": int(extraction["ocr_pages"] or 0),
        "indexed_documents": int(indexed_documents),
        "indexed_fragments": int(indexed_fragments),
        "pending": pending,
        "remaining": pending,
        "failed": int(row["failed"] or 0),
        "failed_download": int(row["failed_download"] or 0),
        "failed_extract": int(extraction["failed_extract"] or 0),
        "unsupported": int(extraction["unsupported"] or 0),
        "encrypted": int(extraction["encrypted"] or 0),
        "quarantined": int(row["quarantined"] or 0),
        "infected": int(row["infected"] or 0),
        "blocked": int(row["blocked"] or 0),
        "ready": int(row["ready"] or 0),
        "coverage_percent": round(100.0 * processed / total, 2) if total else 0.0,
        "ready_percent": round(100.0 * int(row["ready"] or 0) / total, 2) if total else 0.0,
        "oldest_pending_at": iso(row["oldest_pending_at"]),
        "throughput_per_hour": rates["1h"],
        "throughput_per_hour_1h": rates["1h"],
        "throughput_per_hour_6h": rates["6h"],
        "throughput_per_hour_24h": rates["24h"],
        "backlog_eta_hours": eta_hours,
        "version_chains": int(row["version_chains"] or 0),
        "superseding_versions": int(row["superseding_versions"] or 0),
        "coverage_basis": "discovered_attachments",
        "counts_note": (
            "downloaded — есть сохранённый SHA-256 бинарного файла; "
            "av_passed — ClamAV CLEAN; processed — extraction DONE; "
            "indexed_documents — версии с хотя бы одним фрагментом. "
            "declared неизвестен: Pyrus не отдаёт надёжный общий счётчик "
            "вложений для всей разрешённой области. coverage_percent — "
            "покрытие обнаруженных вложений, не доказательство полноты Pyrus."
        ),
    }


def pending_by_sensitivity(db: Session) -> list[dict[str, Any]]:
    rows = db.execute(
        text(
            """
            SELECT sensitivity, count(*) AS pending
            FROM documents
            WHERE download_status IN
              ('DISCOVERED','QUEUED','DOWNLOADING','DOWNLOADED',
               'QUARANTINED','SCANNING','EXTRACTING')
            GROUP BY sensitivity
            ORDER BY count(*) DESC
            """
        )
    ).mappings()
    return [
        {"sensitivity": row["sensitivity"], "pending": int(row["pending"])}
        for row in rows
    ]

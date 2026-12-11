"""Reusable document contract for task and MCP responses.

This module contains no tenant fixtures. It reports the documents actually
stored for the requested Pyrus task IDs and keeps an empty default scope for a
new installation.
"""

from __future__ import annotations

import asyncio
import datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.db.models.document import Document
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask

CONTRACT_VERSION = "document_contract_v1"

# --- статусы жизненного цикла (раздел 5) ----------------------------------

ATTACHMENT_DECLARED = "ATTACHMENT_DECLARED"
ATTACHMENT_DISCOVERED = "ATTACHMENT_DISCOVERED"
DOCUMENT_CREATED = "DOCUMENT_CREATED"
DOCUMENT_DOWNLOADED = "DOCUMENT_DOWNLOADED"
MALWARE_CHECKED = "MALWARE_CHECKED"
TEXT_EXTRACTED = "TEXT_EXTRACTED"
OCR_COMPLETED = "OCR_COMPLETED"
DOCUMENT_INDEXED = "DOCUMENT_INDEXED"
DOCUMENT_FAILED = "FAILED"
UNSUPPORTED_FORMAT = "UNSUPPORTED"
DOCUMENT_PROCESSING_PENDING = "DOCUMENT_PROCESSING_PENDING"

LIFECYCLE_STAGES = (
    ATTACHMENT_DECLARED, ATTACHMENT_DISCOVERED, DOCUMENT_CREATED,
    DOCUMENT_DOWNLOADED, MALWARE_CHECKED, TEXT_EXTRACTED, OCR_COMPLETED,
    DOCUMENT_INDEXED, DOCUMENT_FAILED, UNSUPPORTED_FORMAT,
)

# New installations pass task IDs explicitly. An empty default prevents
# accidental reads of tenant-specific data from a packaged fixture list.
FIXTURE_TASK_IDS: tuple[int, ...] = ()


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


#: Значения перечислений хранятся в нижнем регистре ("done", "clean",
#: "ready"). Сравнение с "DONE" молча давало нулевое покрытие при полностью
#: обработанных документах — счётчик врал в безопасную сторону, что хуже
#: явной ошибки: он выглядел как «ещё не готово».
_DONE = "done"
_READY_DOWNLOAD = ("ready", "downloaded", "clean", "extracting")
_SCANNED = ("clean", "scan_unavailable")
_TERMINAL_BAD = ("failed", "unsupported_format", "corrupted", "infected")


def _norm(value: Any) -> str:
    raw = getattr(value, "value", value)
    return str(raw).lower() if raw is not None else ""


def _stage_of(doc: Document) -> str:
    """Самая дальняя достигнутая стадия. Одно значение, не список галочек."""
    download = _norm(doc.download_status)
    extraction = _norm(doc.extraction_status)
    malware = _norm(doc.scan_status)

    if download == "failed" or extraction == "failed":
        return DOCUMENT_FAILED
    if extraction in ("unsupported_format", "corrupted"):
        return UNSUPPORTED_FORMAT
    if extraction == _DONE:
        return TEXT_EXTRACTED
    if malware in _SCANNED:
        return MALWARE_CHECKED
    if download in _READY_DOWNLOAD:
        return DOCUMENT_DOWNLOADED
    return DOCUMENT_CREATED


def document_contract(db: Session, pyrus_task_ids: list[int]) -> dict[int, dict[str, Any]]:
    """Единый документный контракт (раздел 6): один ответ для всех tools.

    Ключевой запрет: если metadata существует, отвечать «документов нет»
    нельзя. Поэтому здесь всегда возвращается список — пустой ровно тогда,
    когда вложений действительно не обнаружено, и с явной причиной.
    """
    if not pyrus_task_ids:
        return {}
    rows = db.execute(
        select(Document, PyrusTask.pyrus_task_id)
        .join(PyrusTask, PyrusTask.id == Document.task_id)
        .where(PyrusTask.pyrus_task_id.in_([int(x) for x in pyrus_task_ids]))
    ).all()

    out: dict[int, dict[str, Any]] = {
        int(t): {
            "pyrus_task_id": int(t),
            "documents": [],
            "attachment_count": 0,
            "text_available_count": 0,
            "pending_count": 0,
            "failed_count": 0,
            "contract_version": CONTRACT_VERSION,
        }
        for t in pyrus_task_ids
    }

    for doc, pyrus_task_id in rows:
        bucket = out[int(pyrus_task_id)]
        stage = _stage_of(doc)
        extraction = _norm(doc.extraction_status)
        text_available = extraction == _DONE
        entry = {
            "document_id": doc.id,
            "attachment_id": doc.pyrus_file_id,
            "task_id": int(pyrus_task_id),
            "comment_id": doc.comment_id,
            "field_id": doc.field_id,
            "source_type": getattr(doc.source_type, "value", doc.source_type),
            "file_name": doc.filename,
            "declared_mime": doc.mime_type_declared,
            "detected_mime": doc.mime_type_detected,
            "size_bytes": doc.size_bytes,
            "created_at": doc.created_at.isoformat() if doc.created_at else None,
            "first_seen_at": doc.created_at.isoformat() if doc.created_at else None,
            "download_status": _norm(doc.download_status),
            "malware_status": _norm(doc.scan_status),
            "extraction_status": extraction,
            "page_count": getattr(doc, "page_count", None),
            "text_available": text_available,
            "lifecycle_stage": stage,
            "provenance": ("комментарий" if doc.comment_id else "поле формы"),
            "reason_code": (
                None if text_available
                else DOCUMENT_PROCESSING_PENDING if stage not in (
                    DOCUMENT_FAILED, UNSUPPORTED_FORMAT)
                else stage
            ),
            "retryable": (not text_available and stage not in (
                DOCUMENT_FAILED, UNSUPPORTED_FORMAT)),
        }
        bucket["documents"].append(entry)
        bucket["attachment_count"] += 1
        if text_available:
            bucket["text_available_count"] += 1
        elif stage in (DOCUMENT_FAILED, UNSUPPORTED_FORMAT):
            bucket["failed_count"] += 1
        else:
            bucket["pending_count"] += 1

    for bucket in out.values():
        if bucket["attachment_count"] == 0:
            bucket["reason_code"] = "NO_ATTACHMENT_DISCOVERED"
            bucket["note"] = (
                "вложений не обнаружено ни в полях, ни в комментариях; это "
                "не то же самое, что «документов нет» — обход выполняется по "
                "разобранному payload задачи"
            )
        elif bucket["pending_count"]:
            bucket["reason_code"] = DOCUMENT_PROCESSING_PENDING
            bucket["retryable"] = True
    return out


def rediscover(db: Session, pyrus_task_ids: list[int]) -> dict[str, Any]:
    """Повторный обход вложений задачи: поля, комментарии, группы, таблицы."""
    from app.services.documents.discovery_sync import sync_documents_for_task

    created_total = 0
    per_task: dict[int, int] = {}
    for tid in pyrus_task_ids:
        row = db.execute(
            select(PyrusTask, PyrusSource)
            .join(PyrusSource, PyrusSource.id == text("(SELECT source_id FROM "
                  "pyrus_task_sources WHERE task_id = pyrus_tasks.id LIMIT 1)"))
            .where(PyrusTask.pyrus_task_id == int(tid))
        ).first()
        if row is None:
            per_task[int(tid)] = 0
            continue
        task, source = row
        created = sync_documents_for_task(db, task, source)
        per_task[int(tid)] = created
        created_total += created
    db.commit()
    return {
        "contract_version": CONTRACT_VERSION,
        "tasks": len(pyrus_task_ids),
        "documents_created": created_total,
        "per_task": per_task,
        "as_of": _now().isoformat(),
    }


def process_pending(
    db: Session, pyrus_task_ids: list[int], *, limit: int = 100
) -> dict[str, Any]:
    """Доводит документы задач до извлечённого текста.

    Синхронный вызов, а не постановка в общую очередь: приёмка обязана
    увидеть результат сейчас, а не «когда дойдёт очередь».
    """
    from app.clients.pyrus import PyrusClient
    from app.services.documents.pipeline import process_discovered_document

    docs = db.execute(
        select(Document)
        .join(PyrusTask, PyrusTask.id == Document.task_id)
        .where(PyrusTask.pyrus_task_id.in_([int(x) for x in pyrus_task_ids]))
        .limit(limit)
    ).scalars().all()

    pending = [d for d in docs if _norm(d.extraction_status) != _DONE]

    processed: list[dict[str, Any]] = []

    async def _run() -> None:
        async with PyrusClient() as client:
            for doc in pending:
                await process_discovered_document(db, document=doc, client=client)
                db.commit()
                processed.append({
                    "document_id": doc.id,
                    "file_name": doc.filename,
                    "download_status": _norm(doc.download_status),
                    "malware_status": _norm(doc.scan_status),
                    "extraction_status": _norm(doc.extraction_status),
                })

    if pending:
        asyncio.run(_run())

    return {
        "contract_version": CONTRACT_VERSION,
        "documents_total": len(docs),
        "documents_pending_before": len(pending),
        "processed": processed,
        "as_of": _now().isoformat(),
    }


def coverage(db: Session, pyrus_task_ids: list[int] | None = None) -> dict[str, Any]:
    """Покрытие документов задач приёмки: метаданные, загрузка, текст, OCR."""
    ids = list(pyrus_task_ids or FIXTURE_TASK_IDS)
    contract = document_contract(db, ids)
    docs = [d for b in contract.values() for d in b["documents"]]
    total = len(docs)

    def pct(n: int) -> float:
        return round(100.0 * n / total, 1) if total else 0.0

    downloaded = sum(1 for d in docs
                     if d["download_status"] in _READY_DOWNLOAD)
    extracted = sum(1 for d in docs if d["text_available"])
    scanned = sum(1 for d in docs if d["malware_status"] in _SCANNED)
    return {
        "contract_version": CONTRACT_VERSION,
        "fixture_tasks": len(ids),
        "tasks_without_attachments": [
            t for t, b in contract.items() if b["attachment_count"] == 0],
        "document_fixture_count": total,
        "metadata_coverage_percent": pct(total),
        "download_coverage_percent": pct(downloaded),
        "malware_coverage_percent": pct(scanned),
        "text_extraction_coverage_percent": pct(extracted),
        "pending_count": sum(1 for d in docs if d["retryable"]),
        "failed_count": sum(1 for d in docs
                            if d["lifecycle_stage"] in (DOCUMENT_FAILED,
                                                        UNSUPPORTED_FORMAT)),
        "as_of": _now().isoformat(),
    }

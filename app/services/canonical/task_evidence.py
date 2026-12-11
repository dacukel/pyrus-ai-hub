"""Build a complete evidence bundle for a task before making a claim.

The bundle combines raw fields, canonical facts, route events, comments and
attachments. It also reports missing or still-processing evidence so an
unprocessed document is not mistaken for an absent document.
"""

from __future__ import annotations

import datetime
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

BUNDLE_VERSION = "gate_e4d_task_evidence_v1"

# Коды нехватки доказательств. Отсутствие и необработанность — разные
# утверждения, и путать их нельзя: первое означает «нет», второе — «пока
# не знаем».
MISSING_RAW_PAYLOAD = "RAW_PAYLOAD_NOT_STORED"
MISSING_COMMENT_TEXT = "COMMENT_TEXT_NOT_STORED_FOR_SENSITIVITY"
DOCUMENT_NOT_PROCESSED_YET = "DOCUMENT_NOT_PROCESSED_YET"
DOCUMENT_NOT_INGESTED = "DOCUMENT_REFERENCED_BUT_NOT_INGESTED"

#: Терминальные состояния извлечения — документ дальше не изменится.
_EXTRACTION_TERMINAL = frozenset({"DONE", "UNSUPPORTED_FORMAT", "CORRUPTED", "EMPTY"})


@dataclass
class TaskEvidenceBundle:
    task_id: int
    identity: dict[str, Any] = field(default_factory=dict)
    raw_fields: list[dict[str, Any]] = field(default_factory=list)
    canonical: dict[str, Any] = field(default_factory=dict)
    workflow: dict[str, Any] = field(default_factory=dict)
    comments: list[dict[str, Any]] = field(default_factory=list)
    attachments: list[dict[str, Any]] = field(default_factory=list)
    relationships: dict[str, Any] = field(default_factory=dict)
    missing_evidence: list[str] = field(default_factory=list)
    built_at: datetime.datetime | None = None
    as_of: datetime.datetime | None = None
    bundle_version: str = BUNDLE_VERSION

    @property
    def evidence_completeness(self) -> dict[str, Any]:
        """Чего собрано, а чего нет — числами, а не оценкой."""
        docs_total = len(self.attachments)
        docs_ingested = sum(1 for a in self.attachments if a.get("document_id"))
        docs_processed = sum(
            1 for a in self.attachments
            if (a.get("extraction_status") or "") in _EXTRACTION_TERMINAL
        )
        comments_with_text = sum(1 for c in self.comments if c.get("text"))
        return {
            "raw_fields": len(self.raw_fields),
            "has_raw_payload": bool(self.raw_fields),
            "comments_available": len(self.comments),
            "comments_with_text": comments_with_text,
            "attachments_declared": docs_total,
            "attachments_ingested": docs_ingested,
            "attachments_processed": docs_processed,
            "attachments_unprocessed": max(docs_total - docs_processed, 0),
            "missing_evidence": list(self.missing_evidence),
            "complete_for_high_claim": (
                bool(self.raw_fields)
                and docs_total == docs_processed
                and not self.missing_evidence
            ),
        }

    def content_hash(self) -> str:
        payload = {
            "task_id": self.task_id,
            "raw_fields": self.raw_fields,
            "canonical": self.canonical,
            "comments": [
                {k: c.get(k) for k in ("comment_id", "event_type", "text")}
                for c in self.comments
            ],
            "attachments": [a.get("pyrus_file_id") for a in self.attachments],
        }
        blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]

    def field_by_name(self, *names: str) -> Any:
        """Значение поля по человеческому имени. Регистр и пробелы не важны."""
        wanted = {n.strip().lower() for n in names}
        for item in self.raw_fields:
            label = str(item.get("name") or "").strip().lower()
            if label in wanted:
                return item.get("value")
        return None

    def as_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "bundle_version": self.bundle_version,
            "built_at": self.built_at,
            "as_of": self.as_of,
            "content_hash": self.content_hash(),
            "identity": self.identity,
            "raw_fields": self.raw_fields,
            "canonical": self.canonical,
            "workflow": self.workflow,
            "comments": self.comments,
            "attachments": self.attachments,
            "relationships": self.relationships,
            "evidence_completeness": self.evidence_completeness,
        }


def _flatten_fields(fields: list[dict] | None, out: list[dict], depth: int = 0) -> None:
    """Разворачивает поля Pyrus типизированным нормализатором.

    GATE E.4D.1C: разбор больше не живёт здесь. Прежняя локальная версия
    обнуляла всё, что не скаляр, и вложения становились невидимы —
    системная починка вынесена в pyrus_fields, где типы взяты из
    фактических данных, а не из предположений.
    """
    from app.services.canonical.pyrus_fields import flatten_task_fields

    for parsed in flatten_task_fields(fields, depth=depth):
        out.append(parsed.as_dict())


def build_task_evidence_bundle(
    db: Session, pyrus_task_id: int, *, as_of: datetime.datetime | None = None
) -> TaskEvidenceBundle | None:
    """Полный контекст одной задачи. None — задачи нет в Hub."""
    now = datetime.datetime.now(datetime.UTC)
    row = db.execute(
        text(
            """
            SELECT t.id, t.pyrus_task_id, t.form_id, t.create_date,
                   t.last_modified_date, t.close_date, t.is_archived,
                   t.current_step, t.encrypted_raw_payload,
                   s.id AS source_id, s.name AS source_name, s.sensitivity
            FROM pyrus_tasks t
            LEFT JOIN pyrus_sources s ON s.pyrus_source_id = t.form_id::text
            WHERE t.pyrus_task_id = :tid
            """
        ),
        {"tid": pyrus_task_id},
    ).mappings().first()
    if row is None:
        return None

    from app.core.config import get_settings

    settings = get_settings()
    bundle = TaskEvidenceBundle(task_id=pyrus_task_id, built_at=now, as_of=as_of or now)
    bundle.identity = {
        "task_id": pyrus_task_id,
        "internal_task_id": row["id"],
        "form_id": row["form_id"],
        "source_id": row["source_id"],
        "source_name": row["source_name"],
        "pyrus_url": settings.pyrus_task_url(pyrus_task_id),
        "created_at": row["create_date"],
        "modified_at": row["last_modified_date"],
        "closed_at": row["close_date"],
        "archived": row["is_archived"],
        "current_step": row["current_step"],
    }

    # --- сырые поля -------------------------------------------------------
    if row["encrypted_raw_payload"] is None:
        bundle.missing_evidence.append(MISSING_RAW_PAYLOAD)
    else:
        from app.services.crypto import decrypt_payload

        payload = decrypt_payload(row["encrypted_raw_payload"])
        task = payload.get("task", payload) if isinstance(payload, dict) else {}
        flat: list[dict[str, Any]] = []
        _flatten_fields(task.get("fields"), flat)
        # Группы — контейнеры, а не данные: в bundle попадают только поля
        # со значениями, но сами группы уже развёрнуты нормализатором.
        bundle.raw_fields = [f for f in flat if not f.get("is_group")]
        bundle.workflow = {
            "current_step": task.get("current_step"),
            "approvals": task.get("approvals"),
            "subscribers": task.get("subscribers"),
            "responsible": task.get("responsible"),
        }

    # --- канонический слой ------------------------------------------------
    payment = db.execute(
        text(
            """
            SELECT pf.amount_total, pf.currency, pf.vat_amount,
                   pf.payment_date, pf.planned_payment_date, pf.due_date,
                   pf.payment_order_date, pf.payment_order_number,
                   pf.counterparty_id, pf.counterparty_name, pf.counterparty_inn,
                   pf.payer_legal_entity_id, pf.payer_legal_entity_name,
                   pf.payment_purpose, pf.site_object, pf.expense_category,
                   pf.cost_center, pf.contract_number, pf.payment_status,
                   pf.amount_resolution_status, pf.amount_resolution_rule,
                   pf.provenance
            FROM payment_facts pf WHERE pf.task_id = :pk
            """
        ),
        {"pk": row["id"]},
    ).mappings().first()
    task_fact = db.execute(
        text(
            """
            SELECT business_status, business_domain_id, requester_raw,
                   responsible_raw, is_open, is_overdue, due_date
            FROM task_facts WHERE task_id = :pk
            """
        ),
        {"pk": row["id"]},
    ).mappings().first()
    bundle.canonical = {
        "payment": dict(payment) if payment else None,
        "task_fact": dict(task_fact) if task_fact else None,
    }

    # --- комментарии ------------------------------------------------------
    comments = db.execute(
        text(
            """
            SELECT pyrus_comment_id, create_date, author_ref, event_type,
                   text_redacted, (encrypted_text IS NOT NULL) AS has_encrypted,
                   event_detail
            FROM pyrus_comments WHERE task_id = :pk ORDER BY create_date
            """
        ),
        {"pk": row["id"]},
    ).mappings().all()
    for c in comments:
        entry = {
            "comment_id": c["pyrus_comment_id"],
            "timestamp": c["create_date"],
            "author": c["author_ref"],
            "event_type": c["event_type"],
            "text": c["text_redacted"],
            "text_encrypted_only": bool(c["has_encrypted"] and not c["text_redacted"]),
            "event_detail": c["event_detail"],
        }
        bundle.comments.append(entry)
    if comments and not any(c["text_redacted"] for c in comments):
        # Текст мог не сохраняться по правилу чувствительности источника —
        # это не «комментариев нет», а «текст недоступен».
        bundle.missing_evidence.append(MISSING_COMMENT_TEXT)

    # --- вложения ---------------------------------------------------------
    docs = db.execute(
        text(
            """
            SELECT id, pyrus_file_id, filename, mime_type_declared,
                   mime_type_detected, size_bytes, download_status,
                   scan_status, extraction_status, field_id, comment_id,
                   sensitivity, access_policy
            FROM documents WHERE task_id = :pk ORDER BY id
            """
        ),
        {"pk": row["id"]},
    ).mappings().all()
    ingested_by_file_id: dict[Any, dict[str, Any]] = {
        d["pyrus_file_id"]: dict(d) for d in docs
    }

    # Вложения, объявленные в форме, но ещё не втянутые в документный
    # контур, обязаны быть видны: иначе «файла нет» и «файл не скачан»
    # неразличимы, а решение по HIGH-утверждению зависит от разницы.
    declared: list[dict[str, Any]] = []
    for item in bundle.raw_fields:
        if item.get("type") != "file":
            continue
        raw = item.get("raw_value")
        files = raw if isinstance(raw, list) else []
        for f in files:
            if not isinstance(f, dict):
                continue
            file_id = f.get("id")
            doc: dict[str, Any] | None = ingested_by_file_id.get(file_id)
            declared.append(
                {
                    "pyrus_file_id": file_id,
                    "file_name": f.get("name"),
                    "size": f.get("size"),
                    "field_id": item.get("field_id"),
                    "field_name": item.get("name"),
                    "document_id": doc["id"] if doc else None,
                    "download_status": doc["download_status"] if doc else None,
                    "scan_status": doc["scan_status"] if doc else None,
                    "extraction_status": doc["extraction_status"] if doc else None,
                    "reason": None if doc else DOCUMENT_NOT_INGESTED,
                }
            )
    # Документы, втянутые в контур, но не объявленные полем формы (например,
    # вложение из комментария) — тоже доказательства и теряться не должны.
    declared_ids = {d["pyrus_file_id"] for d in declared}
    for ingested in docs:
        if ingested["pyrus_file_id"] in declared_ids:
            continue
        entry = dict(ingested)
        entry["document_id"] = ingested["id"]
        entry["file_name"] = ingested["filename"]
        declared.append(entry)
    bundle.attachments = declared

    for att in bundle.attachments:
        status = att.get("extraction_status")
        unprocessed = att.get("document_id") and status not in _EXTRACTION_TERMINAL
        if unprocessed and DOCUMENT_NOT_PROCESSED_YET not in bundle.missing_evidence:
            bundle.missing_evidence.append(DOCUMENT_NOT_PROCESSED_YET)
        not_ingested = att.get("reason") == DOCUMENT_NOT_INGESTED
        if not_ingested and DOCUMENT_NOT_INGESTED not in bundle.missing_evidence:
            bundle.missing_evidence.append(DOCUMENT_NOT_INGESTED)

    return bundle


def build_bundles(
    db: Session, task_ids: list[int], *, as_of: datetime.datetime | None = None
) -> dict[int, TaskEvidenceBundle]:
    """Пачка bundle'ов. Отсутствующие задачи просто не попадают в ответ."""
    result: dict[int, TaskEvidenceBundle] = {}
    for tid in task_ids:
        bundle = build_task_evidence_bundle(db, int(tid), as_of=as_of)
        if bundle is not None:
            result[int(tid)] = bundle
    return result

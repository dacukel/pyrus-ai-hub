"""Этап G5, раздел 26 / G5C/16: lineage — metric/mart row → canonical fact
→ task/document → source → field/page/sheet/cell. Раздел 26: "факт без
provenance не включать в подтверждённый показатель".

Реализовано в этой волне: lineage на уровне ОТДЕЛЬНОГО факта
(financial_fact/legal_entity/department/counterparty) через реально
заполненную таблицу provenance_links (раздел G5A, ключ —
canonical_entity_type + canonical_entity_id, НЕ FinancialFact.
provenance_link_id — та колонка существует в схеме, но осталась
незаполненной; provenance_links.canonical_entity_id — рабочий, проверенный
путь, 173 513 связей на financial_facts подтверждено живым запросом).

Честный пробел: lineage для АГРЕГИРОВАННОГО показателя витрины (например,
"executive_overview.overdue_count") — то есть "какие именно факты вошли в
эту сумму" — не построен в этой волне: потребовал бы отдельного
query-introspection на каждую витрину. Реализовано только для
одного факта (раздел 16, "покажи lineage конкретной суммы")."""

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.canonical import (
    Counterparty,
    Department,
    FinancialFact,
    LegalEntity,
    ProvenanceLink,
)
from app.db.models.document import Document
from app.db.models.source import PyrusSource
from app.db.models.task import PyrusTask, PyrusTaskSource

_SUPPORTED_ENTITY_TYPES = ("financial_fact", "legal_entity", "department", "counterparty")


class LineageError(Exception):
    pass


def _source_for_task(db: Session, task_id: int) -> PyrusSource | None:
    task_source = db.execute(
        select(PyrusTaskSource).where(PyrusTaskSource.task_id == task_id).limit(1)
    ).scalar_one_or_none()
    if task_source is None:
        return None
    return db.get(PyrusSource, task_source.source_id)


def _link_entry(db: Session, link: ProvenanceLink) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "source_type": link.source_type,
        "pyrus_field_id": link.pyrus_field_id,
        "page": link.page,
        "sheet": link.sheet,
        "cell_address": link.cell_address,
    }
    if link.task_id is not None:
        task = db.get(PyrusTask, link.task_id)
        source = _source_for_task(db, link.task_id)
        entry["task_id"] = task.pyrus_task_id if task else None
        entry["source_id"] = source.id if source else None
        entry["source_name"] = source.name if source else None
    if link.document_id is not None:
        document = db.get(Document, link.document_id)
        entry["document_id"] = link.document_id
        entry["document_filename"] = document.filename if document else None
    return entry


def get_fact_lineage(db: Session, *, entity_type: str, entity_id: int) -> dict[str, Any]:
    if entity_type not in _SUPPORTED_ENTITY_TYPES:
        raise LineageError(
            f"неподдерживаемый entity_type: {entity_type} (доступно: {', '.join(_SUPPORTED_ENTITY_TYPES)})"
        )

    links = db.execute(
        select(ProvenanceLink).where(
            ProvenanceLink.canonical_entity_type == entity_type,
            ProvenanceLink.canonical_entity_id == entity_id,
        )
    ).scalars().all()

    fact_summary: dict[str, Any] | None = None
    if entity_type == "financial_fact":
        fact = db.get(FinancialFact, entity_id)
        if fact is None:
            raise LineageError(f"financial_fact {entity_id} не найден")
        fact_summary = {
            "task_id": fact.task_id, "amount": fact.amount_numeric, "currency": fact.currency,
            "validation_status": fact.validation_status, "reconciliation_status": fact.reconciliation_status,
        }
    elif entity_type == "legal_entity":
        entity = db.get(LegalEntity, entity_id)
        if entity is None:
            raise LineageError(f"legal_entity {entity_id} не найден")
        fact_summary = {"canonical_name": entity.canonical_name, "match_status": entity.match_status}
    elif entity_type == "department":
        dept = db.get(Department, entity_id)
        if dept is None:
            raise LineageError(f"department {entity_id} не найден")
        fact_summary = {"canonical_name": dept.canonical_name}
    elif entity_type == "counterparty":
        cp = db.get(Counterparty, entity_id)
        if cp is None:
            raise LineageError(f"counterparty {entity_id} не найден")
        fact_summary = {"canonical_name": cp.canonical_name, "match_status": cp.match_status}

    chain = [_link_entry(db, link) for link in links]
    if not chain:
        provenance_status = "missing"
    elif len(chain) >= 1 and all(c.get("source_id") is not None or c.get("document_id") is not None for c in chain):
        provenance_status = "full"
    else:
        provenance_status = "partial"

    return {
        "entity_type": entity_type,
        "entity_id": entity_id,
        "fact": fact_summary,
        "provenance_status": provenance_status,
        "chain": chain,
    }

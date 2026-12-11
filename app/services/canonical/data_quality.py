"""Этап G5B, раздел 12: data quality score — на основе РЕАЛЬНО извлечённых
canonical-фактов. Доменность реализована органически: финансовые проверки
(has_valid_amount/has_currency) применяются только когда у задачи реально
есть financial_facts (IT-заявка без сумм не штрафуется за отсутствие
валюты) — это и есть "разные правила для разных доменов" на данных, которые
у нас реально есть; полноценный per-domain ruleset (явные профили под
каждый business_domain) — честный пробел для будущей итерации, см.
финальный отчёт G5. ruleset_version=1 фиксирует эту версию правил."""

import datetime
import decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.canonical import (
    Counterparty,
    DataQualityFact,
    FinancialFact,
    LegalEntity,
    TaskFact,
)

RULESET_VERSION = 1
_FRESHNESS_WARNING_DAYS = 30


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def compute_data_quality(db: Session, task_fact: TaskFact) -> DataQualityFact:
    missing: list[str] = []
    invalid: list[str] = []
    conflicts: list[str] = []

    has_business_status = task_fact.business_status is not None
    if not has_business_status:
        missing.append("business_status")

    has_due_date = task_fact.due_date is not None
    if not has_due_date:
        missing.append("due_date")

    has_responsible = bool(task_fact.responsible_raw)
    if not has_responsible:
        missing.append("responsible")

    financial_facts = db.execute(
        select(FinancialFact).where(FinancialFact.task_id == task_fact.task_id)
    ).scalars().all()
    has_valid_amount = any(f.amount_numeric is not None for f in financial_facts)
    has_currency = any(f.currency is not None for f in financial_facts)
    has_counterparty = any(f.counterparty_id is not None for f in financial_facts)
    if financial_facts and not has_valid_amount:
        missing.append("valid_amount")
    if any(f.validation_status == "invalid_amount" for f in financial_facts):
        invalid.append("amount")
    if financial_facts and not has_currency:
        missing.append("currency")

    reconciliation_warning = any(
        f.reconciliation_status not in ("reconciled", "reconciled_with_warnings", "not_applicable")
        for f in financial_facts
    )

    if task_fact.legal_entity_id is not None:
        legal_entity = db.get(LegalEntity, task_fact.legal_entity_id)
        if legal_entity is not None and legal_entity.match_status == "conflict":
            conflicts.append("legal_entity")
    counterparty_ids = {f.counterparty_id for f in financial_facts if f.counterparty_id is not None}
    for cp_id in counterparty_ids:
        counterparty = db.get(Counterparty, cp_id)
        if counterparty is not None and counterparty.match_status == "conflict":
            conflicts.append("counterparty")
            break

    freshness_days = None
    if task_fact.last_modified_date is not None:
        freshness_days = (_now() - task_fact.last_modified_date).days
    freshness_warning = freshness_days is not None and freshness_days > _FRESHNESS_WARNING_DAYS

    total_checks = 5 if financial_facts else 3
    passed = sum(
        [
            has_business_status,
            has_due_date,
            has_responsible,
            *( [has_valid_amount, has_currency] if financial_facts else [] ),
        ]
    )
    score = (
        decimal.Decimal(100 * passed / total_checks).quantize(decimal.Decimal("0.01"))
        if total_checks
        else decimal.Decimal("0.00")
    )
    if score >= 80:
        quality_level = "high"
    elif score >= 50:
        quality_level = "medium"
    else:
        quality_level = "low"

    existing = db.execute(
        select(DataQualityFact).where(DataQualityFact.task_id == task_fact.task_id)
    ).scalar_one_or_none()
    if existing is None:
        existing = DataQualityFact(task_id=task_fact.task_id, score=score)
        db.add(existing)
    else:
        existing.score = score

    existing.quality_level = quality_level
    existing.missing_fields = missing
    existing.invalid_fields = invalid
    existing.conflicts = conflicts
    existing.has_business_status = has_business_status
    existing.has_due_date = has_due_date
    existing.has_responsible = has_responsible
    existing.has_valid_amount = has_valid_amount
    existing.has_currency = has_currency
    existing.has_counterparty = has_counterparty
    existing.freshness_days = freshness_days
    existing.freshness_warning = freshness_warning
    existing.reconciliation_warning = reconciliation_warning
    existing.ruleset_version = RULESET_VERSION
    existing.computed_at = _now()
    db.flush()

    task_fact.data_quality_score = score
    task_fact.completeness = (score / decimal.Decimal(100)).quantize(decimal.Decimal("0.001"))
    return existing

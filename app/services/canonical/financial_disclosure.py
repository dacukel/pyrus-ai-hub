"""Этап G6.1, раздел 9: обязательное раскрытие охвата в каждом финансовом
ответе — 'не создавай впечатление полной финансовой отчётности'. Реальные
цифры из уже посчитанного canonical-слоя (Этап G5), ничего не
предполагается/не выдумывается: пустой раздел (например 0 ambiguous)
означает реально 0, а не что проверка не выполнена."""

from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

_RECONCILED_STATUSES = ("reconciled", "reconciled_with_warnings")


def get_financial_disclosure(db: Session) -> dict[str, Any]:
    facts_row = db.execute(
        text(
            """
            SELECT
                count(*) AS total_fact_count,
                count(*) FILTER (
                    WHERE validation_status = 'valid' AND currency IS NOT NULL
                          AND reconciliation_status = ANY(:reconciled_statuses)
                ) AS confirmed_fact_count,
                count(*) FILTER (WHERE currency IS NULL) AS unknown_currency_count,
                count(*) FILTER (WHERE validation_status != 'valid') AS invalid_fact_count,
                count(*) FILTER (
                    WHERE reconciliation_status IS NULL
                          OR NOT (reconciliation_status = ANY(:reconciled_statuses))
                ) AS not_reconciled_fact_count,
                max(computed_at) AS freshness
            FROM financial_facts
            """
        ),
        {"reconciled_statuses": list(_RECONCILED_STATUSES)},
    ).mappings().first()
    facts: dict = dict(facts_row or {})

    ambiguous_legal_entities = db.execute(
        text("SELECT count(*) FROM legal_entities WHERE match_status = 'ambiguous'")
    ).scalar() or 0

    mapping_rows = db.execute(
        text("SELECT review_status, count(*) FROM financial_table_mappings GROUP BY review_status")
    ).all()
    mappings_by_status: dict[str, int] = {}
    for status, count in mapping_rows:
        mappings_by_status[status] = count
    pending_mappings = mappings_by_status.get("pending_review", 0)

    total = facts.get("total_fact_count") or 0
    confirmed = facts.get("confirmed_fact_count") or 0
    coverage = (confirmed / total) if total else 0.0

    return {
        "confirmed_fact_count": confirmed,
        "total_fact_count": total,
        "confirmed_coverage": round(coverage, 4),
        "excluded_fact_count": total - confirmed,
        "unknown_currency_count": facts.get("unknown_currency_count") or 0,
        "invalid_fact_count": facts.get("invalid_fact_count") or 0,
        "not_reconciled_fact_count": facts.get("not_reconciled_fact_count") or 0,
        "ambiguous_legal_entities": ambiguous_legal_entities,
        "pending_financial_table_mappings": pending_mappings,
        "financial_table_mappings_by_status": mappings_by_status,
        "freshness": facts.get("freshness"),
        "provenance_note": (
            "Для происхождения конкретной суммы используйте get_metric_lineage "
            "(type=financial_sum) или get_fact_lineage — раздел G5."
        ),
        "note": (
            "confirmed_coverage — доля financial_facts с подтверждённой валютой и "
            "reconciled/reconciled_with_warnings статусом от общего количества. "
            "Остальное явно исключено из confirmed-сумм, не округлено втихую."
        ),
    }

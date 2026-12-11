"""Этап G5-финал, раздел 7/11: ручная проверка financial_table_mappings.
Только verified разрешает confirmed financial facts (раздел 10);
probable — preview-only; ambiguous/pending_review/rejected/not_applicable
исключены из подтверждённых итогов."""

import datetime

from sqlalchemy.orm import Session

from app.db.models.canonical import FinancialTableMapping

_VALID_STATUSES = ("verified", "probable", "ambiguous", "not_applicable", "rejected", "pending_review")


class FinancialTableMappingError(Exception):
    pass


def review_financial_table_mapping(
    db: Session,
    *,
    mapping_id: int,
    status: str,
    reviewed_by: str,
    comment: str | None = None,
    amount_column: int | None = None,
    currency_column: int | None = None,
    counterparty_column: int | None = None,
    legal_entity_column: int | None = None,
    document_number_column: int | None = None,
    document_date_column: int | None = None,
) -> FinancialTableMapping:
    if status not in _VALID_STATUSES:
        raise FinancialTableMappingError(f"недопустимый статус: {status}")
    mapping = db.get(FinancialTableMapping, mapping_id)
    if mapping is None:
        raise FinancialTableMappingError(f"financial_table_mapping {mapping_id} не найден")

    if status == "verified" and amount_column is None:
        raise FinancialTableMappingError(
            "verified требует хотя бы amount_column — раздел 7: "
            "'только verified mapping может создавать confirmed financial facts'"
        )

    mapping.review_status = status
    mapping.review_comment = comment
    mapping.reviewed_by = reviewed_by
    mapping.reviewed_at = datetime.datetime.now(datetime.UTC)
    mapping.mapping_version += 1
    if amount_column is not None:
        mapping.amount_column = amount_column
    if currency_column is not None:
        mapping.currency_column = currency_column
    if counterparty_column is not None:
        mapping.counterparty_column = counterparty_column
    if legal_entity_column is not None:
        mapping.legal_entity_column = legal_entity_column
    if document_number_column is not None:
        mapping.document_number_column = document_number_column
    if document_date_column is not None:
        mapping.document_date_column = document_date_column
    db.flush()
    return mapping


def list_financial_table_mappings(db: Session, *, status: str | None = None) -> list[FinancialTableMapping]:
    from sqlalchemy import select

    stmt = select(FinancialTableMapping)
    if status:
        stmt = stmt.where(FinancialTableMapping.review_status == status)
    return list(db.execute(stmt.order_by(FinancialTableMapping.id)).scalars().all())

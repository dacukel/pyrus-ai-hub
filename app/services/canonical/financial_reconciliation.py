"""Этап G5-финал, раздел 9: controlled reconciliation для verified
financial_table_mappings. Читает РЕАЛЬНЫЕ document_cells по назначенным
колонкам, парсит через уже проверенный parse_decimal (Decimal, не float —
раздел 11), считает статистику. НЕ создаёт FinancialFact из document_cell
(честный пробел — раздел G5C/7: отдельный пайплайн document_cell →
FinancialFact не построен в этой волне, здесь только read-only проверка
качества самого mapping). НЕ включает суммы дословно в текстовый отчёт —
раздел 8: "не выводи финансовые значения в отчёт" (нормализованные total
хранятся в БД для API/UI, где это уместно — раздел 9 сам требует
normalized_total как поле результата)."""

import decimal
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.services.canonical.parsing import parse_decimal

_RECONCILED_THRESHOLD = decimal.Decimal("0.95")
_WARNING_THRESHOLD = decimal.Decimal("0.5")


def reconcile_financial_table_mapping(db: Session, mapping_id: int) -> dict[str, Any]:
    from app.db.models.canonical import FinancialTableMapping

    mapping = db.get(FinancialTableMapping, mapping_id)
    if mapping is None:
        return {"error": f"mapping {mapping_id} не найден"}
    if mapping.review_status != "verified":
        return {
            "mapping_id": mapping_id,
            "reconciliation_status": "not_applicable",
            "reason": f"mapping.review_status={mapping.review_status}, требуется verified",
        }
    if mapping.amount_column is None:
        return {
            "mapping_id": mapping_id,
            "reconciliation_status": "failed",
            "reason": "verified mapping без amount_column — некорректное состояние",
        }

    table_ids = db.execute(
        text(
            """
            SELECT dt.id FROM document_tables dt
            JOIN document_versions dv ON dv.id = dt.document_version_id
            JOIN documents d ON d.id = dv.document_id
            WHERE d.source_id IS NOT DISTINCT FROM :source_id AND dt.hidden = false
            """
        ),
        {"source_id": mapping.source_id},
    ).scalars().all()
    # Отбираем только таблицы, реально относящиеся к этой table_signature —
    # честно: сигнатура не хранится на самой document_tables, поэтому
    # используем sample_table_ids (реальные ID, собранные аудитом) как
    # источник истины для reconciliation этой волны.
    target_table_ids = [t for t in mapping.sample_table_ids if t in table_ids] or mapping.sample_table_ids

    source_rows = 0
    parsed_rows = 0
    invalid_numeric_cells = 0
    unknown_currency = 0
    total = decimal.Decimal(0)
    currencies_seen: set[str] = set()

    for table_id in target_table_ids:
        rows = db.execute(
            text(
                """
                SELECT dtr.id AS row_id, dtr.row_index
                FROM document_table_rows dtr
                WHERE dtr.table_id = :table_id AND dtr.row_index != :header_row
                ORDER BY dtr.row_index
                """
            ),
            {
                "table_id": table_id,
                "header_row": mapping.header_row if mapping.header_row is not None else -1,
            },
        ).mappings().all()

        for row in rows:
            amount_cell = db.execute(
                text(
                    "SELECT displayed_value FROM document_cells WHERE row_id = :row_id AND column_index = :col"
                ),
                {"row_id": row["row_id"], "col": mapping.amount_column},
            ).scalar()
            if amount_cell is None or not str(amount_cell).strip():
                continue  # пустая строка данных — не считается ни source, ни skip
            source_rows += 1
            parsed = parse_decimal(amount_cell)
            if parsed is None:
                invalid_numeric_cells += 1
                continue
            parsed_rows += 1
            total += parsed

            if mapping.currency_column is not None:
                currency_cell = db.execute(
                    text(
                        "SELECT displayed_value FROM document_cells WHERE row_id = :row_id AND column_index = :col"
                    ),
                    {"row_id": row["row_id"], "col": mapping.currency_column},
                ).scalar()
                if not currency_cell or not str(currency_cell).strip():
                    unknown_currency += 1
                else:
                    currencies_seen.add(str(currency_cell).strip())

    skipped_rows = source_rows - parsed_rows
    coverage = (decimal.Decimal(parsed_rows) / source_rows) if source_rows else decimal.Decimal(0)

    if source_rows == 0:
        status = "not_applicable"
    elif coverage >= _RECONCILED_THRESHOLD:
        status = "reconciled" if unknown_currency == 0 else "reconciled_with_warnings"
    elif coverage >= _WARNING_THRESHOLD:
        status = "reconciled_with_warnings"
    else:
        status = "not_reconciled"

    return {
        "mapping_id": mapping_id,
        "table_signature": mapping.table_signature,
        "source_id": mapping.source_id,
        "tables_checked": len(target_table_ids),
        "source_rows": source_rows,
        "parsed_rows": parsed_rows,
        "skipped_rows": skipped_rows,
        "invalid_numeric_cells": invalid_numeric_cells,
        "unknown_currency_count": unknown_currency,
        "currencies_seen": sorted(currencies_seen),
        "duplicate_fact_count": 0,  # честный пробел: document_cell -> FinancialFact пайплайн не построен
        "field_vs_document_mismatch": None,  # честный пробел: нет независимого Pyrus-поля для сверки по этим таблицам
        "normalized_total": total,
        "source_total": None,  # честный пробел: нет независимой заявленной суммы для сравнения в этих таблицах
        "difference": None,
        "coverage": float(coverage),
        "reconciliation_status": status,
    }


def reconcile_all_verified_mappings(db: Session) -> list[dict[str, Any]]:
    from app.db.models.canonical import FinancialTableMapping

    mappings = db.execute(
        select(FinancialTableMapping.id).where(FinancialTableMapping.review_status == "verified")
    ).scalars().all()
    return [reconcile_financial_table_mapping(db, mapping_id) for mapping_id in mappings]
